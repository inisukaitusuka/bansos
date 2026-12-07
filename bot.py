import asyncio
import html
import io
import logging
import time
from typing import Any

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ai_client import AIClient
from config import (
    ALLOWED_USERS,
    AUTO_CONTINUE_MAX,
    BOT_TOKEN,
    DEFAULT_SYSTEM_PROMPT,
    MAX_HISTORY,
    MODELS,
    SAFE_CHUNK_LENGTH,
)
from database import Database
from file_handler import (
    ProcessedAttachment,
    process_document_bytes,
    process_image_bytes,
)
from formatter import (
    find_open_fence,
    markdown_to_telegram_html,
    split_plain_text,
    split_telegram_html,
    stitch_continuation,
)
from packager import package_response

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("ai_bot")

db = Database()
ai = AIClient()

active_tasks: dict[int, asyncio.Task] = {}
media_group_buffer: dict[str, dict[str, Any]] = {}

CONTINUE_PROMPT = (
    "Lanjutkan output sebelumnya persis dari karakter terakhir yang terpotong "
    "hingga selesai tuntas. Jangan mengulang baris yang sudah ditulis dan jangan "
    "membuka ulang blok kode ``` yang sudah terbuka."
)


def _is_authorized(update: Update) -> bool:
    if not ALLOWED_USERS:
        return True
    user = update.effective_user
    return bool(user and user.id in ALLOWED_USERS)


async def _keep_typing(bot, chat_id: int, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


async def _send_html_chunks(
    target_message: Message,
    raw_markdown: str,
    existing_message: Message | None = None,
) -> Message | None:
    html_text = markdown_to_telegram_html(raw_markdown)
    chunks = split_telegram_html(html_text, SAFE_CHUNK_LENGTH)
    if not chunks:
        chunks = ["(Respon kosong)"]

    last_sent: Message | None = None

    for idx, chunk in enumerate(chunks):
        try:
            if idx == 0 and existing_message is not None:
                try:
                    last_sent = await existing_message.edit_text(
                        chunk,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except BadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        last_sent = existing_message
                    else:
                        raise
            else:
                reply_target = last_sent if last_sent is not None else target_message
                last_sent = await reply_target.reply_text(
                    chunk,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.5)
            reply_target = last_sent if last_sent is not None else target_message
            last_sent = await reply_target.reply_text(
                chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            logger.warning("HTML parse fallback triggered: %s", exc)
            plain_chunks = split_plain_text(raw_markdown, SAFE_CHUNK_LENGTH)
            for p_idx, p_chunk in enumerate(plain_chunks):
                if idx == 0 and p_idx == 0 and existing_message is not None:
                    last_sent = await existing_message.edit_text(
                        p_chunk, disable_web_page_preview=True
                    )
                else:
                    reply_target = last_sent if last_sent is not None else target_message
                    last_sent = await reply_target.reply_text(
                        p_chunk, disable_web_page_preview=True
                    )
            return last_sent

    return last_sent


async def _deliver_final_response(
    target_message: Message,
    full_response: str,
    auto_zip: bool,
    existing_message: Message | None = None,
    was_interrupted: bool = False,
) -> None:
    if auto_zip:
        pkg = package_response(full_response, force_zip=False)
        if pkg.should_zip:
            chat_text = pkg.cleaned_markdown or "File hasil telah dikemas dalam arsip .zip."
            if was_interrupted or pkg.has_truncated:
                chat_text += (
                    "\n\n> Catatan: Output sempat terpotong dari server API. "
                    "Kirim /lanjut untuk menyambung dan mengemas ulang .zip secara utuh."
                )
            anchor = await _send_html_chunks(
                target_message,
                chat_text,
                existing_message=existing_message,
            )
            file_list = "\n".join(
                f"• {f.filename} ({f.line_count} baris{' - parsial' if f.truncated else ''})"
                for f in pkg.packed_files[:15]
            )
            if len(pkg.packed_files) > 15:
                file_list += f"\n• ... +{len(pkg.packed_files) - 15} file lainnya"
            caption = f"Isi arsip ({len(pkg.packed_files)} file):\n{file_list}"
            if len(caption) > 1000:
                caption = f"Arsip berisi {len(pkg.packed_files)} file."

            buf = io.BytesIO(pkg.zip_bytes)
            buf.seek(0)
            reply_anchor = anchor or target_message
            await reply_anchor.reply_document(
                document=buf,
                filename=pkg.zip_filename,
                caption=caption,
            )
            return

    text_to_send = full_response
    if was_interrupted:
        text_to_send += "\n\n> Stream terputus oleh server API. Kirim /lanjut untuk meneruskan."
    await _send_html_chunks(
        target_message, text_to_send, existing_message=existing_message
    )


async def _extract_message_media(msg: Message) -> ProcessedAttachment | None:
    if msg.photo:
        photo = msg.photo[-1]
        tg_file = await photo.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        return process_image_bytes(raw, "photo.jpg", "image/jpeg")

    if msg.document:
        doc = msg.document
        if doc.file_size and doc.file_size > 20 * 1024 * 1024:
            return ProcessedAttachment(
                summary=f"{doc.file_name} terlalu besar (>20MB)",
                text_context="[File melebihi batas unduh Telegram Bot API 20 MB.]",
            )
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        return process_document_bytes(
            doc.file_name or "document", raw, doc.mime_type
        )

    if msg.audio:
        a = msg.audio
        return ProcessedAttachment(
            summary=f"Audio {a.file_name or 'audio'}",
            text_context=f"[Lampiran Audio: {a.file_name or 'audio'} | Durasi: {a.duration}s | MIME: {a.mime_type}]",
        )

    if msg.voice:
        v = msg.voice
        return ProcessedAttachment(
            summary=f"Voice note ({v.duration}s)",
            text_context=f"[Lampiran Voice Note | Durasi: {v.duration}s | MIME: {v.mime_type}]",
        )

    if msg.video:
        vid = msg.video
        return ProcessedAttachment(
            summary=f"Video {vid.file_name or 'video'}",
            text_context=f"[Lampiran Video: {vid.file_name or 'video'} | Durasi: {vid.duration}s | Ukuran: {vid.file_size} bytes]",
        )

    if msg.sticker:
        st = msg.sticker
        return ProcessedAttachment(
            summary=f"Sticker {st.emoji or ''}",
            text_context=f"[Sticker Telegram: emoji={st.emoji or '-'}, set={st.set_name or '-'}]",
        )

    return None


def _build_model_keyboard(current_model: str) -> InlineKeyboardMarkup:
    rows = []
    for model in MODELS:
        prefix = "[Aktif] " if model == current_model else ""
        rows.append(
            [InlineKeyboardButton(f"{prefix}{model}", callback_data=f"set_model:{model}")]
        )
    return InlineKeyboardMarkup(rows)


# ================= COMMAND HANDLERS =================


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    mem = db.count_history(chat_id)
    stream_label = "Aktif" if s["stream_enabled"] else "Nonaktif"
    zip_label = "Aktif" if s["auto_zip"] else "Nonaktif"

    text = (
        "<b>AI Assistant Bot</b>\n"
        "──────────\n"
        f"Model aktif : <code>{html.escape(s['model'])}</code>\n"
        f"Streaming   : <code>{stream_label}</code>\n"
        f"Auto-ZIP    : <code>{zip_label}</code>\n"
        f"Memori chat : <code>{mem} pesan</code>\n\n"
        "Kirim teks, foto, file (PDF, DOCX, XLSX, kode), atau arsip <code>.zip</code> langsung di chat ini. "
        "Output kode panjang otomatis disambung jika terpotong API dan dikemas ke <code>.zip</code>.\n\n"
        "Gunakan /model untuk ganti model atau /help untuk daftar perintah."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    text = (
        "<b>Daftar Perintah</b>\n"
        "──────────\n"
        "/model - Pilih model AI\n"
        "/autozip - Aktif/matikan bungkus kode panjang ke .zip otomatis\n"
        "/lanjut - Sambung output terakhir yang terpotong & kemas ulang .zip\n"
        "/new atau /reset - Hapus riwayat percakapan\n"
        "/system [prompt] - Lihat atau ubah system prompt (/system reset untuk default)\n"
        "/temp [0.0-2.0] - Atur temperature respon\n"
        "/stream - Aktifkan/matikan live streaming\n"
        "/export - Export manual respon terakhir ke .zip atau .md\n"
        "/stats - Statistik pemakaian token\n"
        "/stop - Hentikan respon yang sedang berjalan\n\n"
        "<b>Format Input Didukung</b>\n"
        "• Teks & reply pesan\n"
        "• Foto / album foto (Vision)\n"
        "• Arsip .zip & .tar.gz\n"
        "• Dokumen .pdf, .docx, .xlsx, .pptx, kode sumber, log, JSON, CSV"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    await update.message.reply_text(
        f"Model saat ini: <code>{html.escape(s['model'])}</code>\nPilih model:",
        parse_mode=ParseMode.HTML,
        reply_markup=_build_model_keyboard(s["model"]),
    )


async def cb_model_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_authorized(update):
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("set_model:"):
        return
    model = data.split(":", 1)[1]
    if model not in MODELS:
        return
    chat_id = update.effective_chat.id
    db.update_setting(chat_id, "model", model)
    await query.edit_message_text(
        f"Model diganti ke: <code>{html.escape(model)}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_build_model_keyboard(model),
    )


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    db.clear_history(update.effective_chat.id)
    await update.message.reply_text("Riwayat percakapan telah dibersihkan.")


async def cmd_system(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    if not args:
        s = db.get_settings(chat_id)
        await update.message.reply_text(
            f"<b>System Prompt Aktif</b>\n<pre>{html.escape(s['system_prompt'])}</pre>",
            parse_mode=ParseMode.HTML,
        )
        return
    new_prompt = " ".join(args).strip()
    if new_prompt.lower() == "reset":
        db.update_setting(chat_id, "system_prompt", DEFAULT_SYSTEM_PROMPT)
        await update.message.reply_text("System prompt dikembalikan ke default.")
        return
    db.update_setting(chat_id, "system_prompt", new_prompt)
    await update.message.reply_text("System prompt berhasil diperbarui.")


async def cmd_temp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    if not context.args:
        s = db.get_settings(chat_id)
        await update.message.reply_text(
            f"Temperature saat ini: <code>{s['temperature']}</code>\nContoh: <code>/temp 0.3</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        val = float(context.args[0])
        if not (0.0 <= val <= 2.0):
            raise ValueError
    except ValueError:
        await update.message.reply_text("Masukkan angka antara 0.0 sampai 2.0.")
        return
    db.update_setting(chat_id, "temperature", val)
    await update.message.reply_text(
        f"Temperature diatur ke: <code>{val}</code>", parse_mode=ParseMode.HTML
    )


async def cmd_stream(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    new_val = 0 if s["stream_enabled"] else 1
    db.update_setting(chat_id, "stream_enabled", new_val)
    label = "Aktif" if new_val else "Nonaktif"
    await update.message.reply_text(
        f"Mode streaming: <code>{label}</code>", parse_mode=ParseMode.HTML
    )


async def cmd_autozip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    new_val = 0 if s["auto_zip"] else 1
    db.update_setting(chat_id, "auto_zip", new_val)
    label = "Aktif" if new_val else "Nonaktif"
    desc = (
        "Output kode panjang & multi-file akan otomatis dibungkus ke .zip."
        if new_val
        else "Semua kode akan dikirim langsung sebagai teks di chat."
    )
    await update.message.reply_text(
        f"Mode Auto-ZIP: <code>{label}</code>\n{desc}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    usage = db.get_usage(chat_id)
    mem = db.count_history(chat_id)
    zip_label = "Aktif" if s["auto_zip"] else "Nonaktif"

    lines = [
        "<b>Statistik Sesi</b>",
        "──────────",
        f"Model aktif : <code>{html.escape(s['model'])}</code>",
        f"Temperature : <code>{s['temperature']}</code>",
        f"Auto-ZIP    : <code>{zip_label}</code>",
        f"Memori      : <code>{mem} pesan</code>",
        "",
    ]
    if usage:
        lines.append("<b>Pemakaian Token</b>")
        for u in usage:
            lines.append(
                f"• <code>{html.escape(u['model'])}</code>: "
                f"{u['requests']} req | in: {u['prompt_tokens']:,} | out: {u['completion_tokens']:,}"
            )
    else:
        lines.append("Belum ada data pemakaian token.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    task = active_tasks.get(chat_id)
    if task and not task.done():
        task.cancel()
        await update.message.reply_text("Proses respon dihentikan.")
    else:
        await update.message.reply_text("Tidak ada proses yang sedang berjalan.")


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    last_resp = s.get("last_response") or ""
    if not last_resp:
        await update.message.reply_text("Belum ada respon terakhir untuk diexport.")
        return

    mode = context.args[0].lower() if context.args else "auto"
    pkg = package_response(last_resp, force_zip=True)

    if mode == "zip" or (mode == "auto" and pkg.packed_files):
        buf = io.BytesIO(pkg.zip_bytes)
        buf.seek(0)
        await update.message.reply_document(
            document=buf,
            filename=pkg.zip_filename,
            caption=f"Export selesai ({len(pkg.packed_files)} file + full_response.md).",
        )
    else:
        buf = io.BytesIO(last_resp.encode("utf-8"))
        buf.seek(0)
        await update.message.reply_document(
            document=buf,
            filename="response.md",
            caption="Respon terakhir dalam format Markdown.",
        )


async def cmd_continue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manually continue the last truncated response and repack the combined result."""
    if not _is_authorized(update) or not update.message:
        return
    chat_id = update.effective_chat.id
    s = db.get_settings(chat_id)
    last_resp = s.get("last_response") or ""
    if not last_resp:
        await update.message.reply_text("Belum ada respon sebelumnya untuk dilanjutkan.")
        return

    await _schedule_pipeline(
        update.message,
        chat_id,
        CONTINUE_PROMPT,
        [],
        context.bot,
        stitch_onto=last_resp,
    )


# ================= MESSAGE PROCESSING =================


async def _generate_with_auto_continue(
    model: str,
    base_messages: list[dict[str, Any]],
    temperature: float,
    stream_enabled: bool,
    auto_zip: bool,
    target_message: Message,
    status_msg: Message,
    initial_text: str = "",
) -> tuple[str, int, int, bool, Message, int, str | None, bool]:
    """
    Runs AI generation (streaming or non-streaming) and automatically sends
    continuation requests when the API cuts off output (finish_reason='length',
    mid-stream interruption, or unclosed code block).
    """
    full_response = initial_text
    total_p_tok = 0
    total_c_tok = 0
    was_interrupted = False

    current_stream_msg = status_msg
    chunk_offset = 0
    carried_fence_lang: str | None = None
    buffering_for_zip = bool(auto_zip and initial_text and "```" in initial_text)
    last_edit = time.monotonic()

    async def _on_retry(attempt: int, total: int, delay: float, exc: Exception) -> None:
        try:
            await current_stream_msg.edit_text(
                f"Server API sedang sibuk, mencoba ulang ({attempt}/{total}) dalam {int(delay)} dtk..."
            )
        except TelegramError:
            pass

    for pass_idx in range(AUTO_CONTINUE_MAX + 1):
        if pass_idx == 0:
            req_messages = list(base_messages)
        else:
            # Build continuation messages with tail context so model resumes seamlessly
            tail_context = full_response[-12000:] if len(full_response) > 12000 else full_response
            req_messages = list(base_messages) + [
                {"role": "assistant", "content": tail_context},
                {"role": "user", "content": CONTINUE_PROMPT},
            ]
            if buffering_for_zip or not stream_enabled:
                kb = len(full_response.encode("utf-8")) / 1024.0
                lines_cnt = full_response.count("\n") + 1
                try:
                    await current_stream_msg.edit_text(
                        f"Memproses dengan {model}...\n"
                        f"Menyambung bagian terpotong ({pass_idx}/{AUTO_CONTINUE_MAX}) — {kb:.1f} KB, {lines_cnt} baris..."
                    )
                except TelegramError:
                    pass

        pass_text = ""
        finish_reason = "stop"

        if stream_enabled:
            async for delta, p_tok, c_tok, f_reason in ai.stream_complete(
                model=model,
                messages=req_messages,
                temperature=temperature,
                on_retry=_on_retry,
            ):
                if delta:
                    pass_text += delta
                if p_tok:
                    total_p_tok += p_tok
                if c_tok:
                    total_c_tok += c_tok
                if f_reason:
                    finish_reason = f_reason

                combined_live = (
                    stitch_continuation(full_response, pass_text)
                    if full_response
                    else pass_text
                )
                now = time.monotonic()

                # Switch to clean progress mode as soon as a substantial code block is detected
                if auto_zip and not buffering_for_zip and chunk_offset == 0:
                    fence_pos = combined_live.find("```")
                    if fence_pos != -1 and (len(combined_live) - fence_pos) >= 350:
                        buffering_for_zip = True

                if buffering_for_zip:
                    if now - last_edit >= 1.5:
                        kb = len(combined_live.encode("utf-8")) / 1024.0
                        lines_cnt = combined_live.count("\n") + 1
                        pass_note = (
                            f" (sambungan {pass_idx}/{AUTO_CONTINUE_MAX})"
                            if pass_idx > 0
                            else ""
                        )
                        progress_txt = (
                            f"Memproses dengan {model}{pass_note}...\n"
                            f"Menulis kode/file ({kb:.1f} KB, {lines_cnt} baris)...\n"
                            "Arsip .zip akan dikirim otomatis setelah selesai."
                        )
                        try:
                            await current_stream_msg.edit_text(progress_txt)
                        except (BadRequest, RetryAfter):
                            pass
                        last_edit = now
                    continue

                raw_segment = combined_live[chunk_offset:]
                current_segment = (
                    f"```{carried_fence_lang}\n{raw_segment}"
                    if carried_fence_lang is not None
                    else raw_segment
                )

                if len(current_segment) >= SAFE_CHUNK_LENGTH:
                    split_pos = max(
                        raw_segment.rfind("\n\n", 0, SAFE_CHUNK_LENGTH - 50),
                        raw_segment.rfind("\n", 0, SAFE_CHUNK_LENGTH - 50),
                    )
                    if split_pos < SAFE_CHUNK_LENGTH // 2:
                        split_pos = SAFE_CHUNK_LENGTH - 50

                    raw_part = raw_segment[:split_pos]
                    finalized_part = (
                        f"```{carried_fence_lang}\n{raw_part}"
                        if carried_fence_lang is not None
                        else raw_part
                    )
                    open_lang = find_open_fence(finalized_part)
                    if open_lang is not None:
                        finalized_part = finalized_part.rstrip("\n") + "\n```"
                    carried_fence_lang = open_lang

                    chunk_offset += split_pos
                    last_msg = await _send_html_chunks(
                        target_message, finalized_part, existing_message=current_stream_msg
                    )
                    anchor = last_msg or current_stream_msg
                    current_stream_msg = await anchor.reply_text("Melanjutkan...")
                    last_edit = now
                    continue

                if now - last_edit >= 1.3 and current_segment.strip():
                    preview = current_segment[:3900] + " ▍"
                    try:
                        await current_stream_msg.edit_text(
                            preview, disable_web_page_preview=True
                        )
                    except (BadRequest, RetryAfter):
                        pass
                    last_edit = now
        else:
            pass_text, p_tok, c_tok, finish_reason = await ai.complete(
                model=model,
                messages=req_messages,
                temperature=temperature,
                on_retry=_on_retry,
            )
            total_p_tok += p_tok
            total_c_tok += c_tok

        if pass_text:
            full_response = (
                stitch_continuation(full_response, pass_text)
                if full_response
                else pass_text
            )

        # Determine if output was cut off and needs automatic continuation
        unclosed_fence = find_open_fence(full_response) is not None
        cut_off = finish_reason in ("length", "interrupted") or unclosed_fence

        if not cut_off:
            was_interrupted = False
            break

        if pass_idx >= AUTO_CONTINUE_MAX:
            was_interrupted = True
            break

        if not pass_text.strip() and finish_reason != "interrupted":
            was_interrupted = unclosed_fence
            break

        # Brief pause before auto-continuing if server interrupted the stream
        if finish_reason == "interrupted":
            await asyncio.sleep(2.5)

    return (
        full_response,
        total_p_tok,
        total_c_tok,
        was_interrupted,
        current_stream_msg,
        chunk_offset,
        carried_fence_lang,
        buffering_for_zip,
    )


async def _run_ai_pipeline(
    target_message: Message,
    chat_id: int,
    user_prompt: str,
    attachments: list[ProcessedAttachment],
    bot,
    stitch_onto: str = "",
) -> None:
    settings = db.get_settings(chat_id)
    model = settings["model"]
    temperature = float(settings["temperature"])
    stream_enabled = bool(settings["stream_enabled"])
    auto_zip = bool(settings["auto_zip"])
    system_prompt = settings["system_prompt"]

    extra_contexts: list[str] = []
    image_uris: list[str] = []
    summaries: list[str] = []

    for att in attachments:
        summaries.append(att.summary)
        if att.text_context:
            extra_contexts.append(att.text_context)
        if att.image_data_uris:
            image_uris.extend(att.image_data_uris)

    combined_prompt_parts: list[str] = []
    if extra_contexts:
        combined_prompt_parts.append("\n\n".join(extra_contexts))
    if user_prompt:
        combined_prompt_parts.append(user_prompt)
    elif image_uris:
        combined_prompt_parts.append("Jelaskan atau analisis gambar ini secara detail.")
    elif extra_contexts:
        combined_prompt_parts.append("Analisis isi file/arsip di atas dan rangkum poin utamanya.")

    final_user_text = "\n\n".join(combined_prompt_parts).strip()
    if not final_user_text and not image_uris:
        return

    history = db.get_history(chat_id, limit=MAX_HISTORY)
    messages = ai.build_messages(
        system_prompt=system_prompt,
        history=history,
        user_text=final_user_text,
        image_data_uris=image_uris,
    )

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_keep_typing(bot, chat_id, stop_typing))

    header = (
        f"Menyambung output dengan {model}..."
        if stitch_onto
        else f"Memproses dengan {model}..."
    )
    if summaries:
        header += "\nLampiran: " + ", ".join(summaries)
    status_msg = await target_message.reply_text(header)

    try:
        (
            full_response,
            prompt_tokens,
            completion_tokens,
            was_interrupted,
            current_stream_msg,
            chunk_offset,
            carried_fence_lang,
            buffering_for_zip,
        ) = await _generate_with_auto_continue(
            model=model,
            base_messages=messages,
            temperature=temperature,
            stream_enabled=stream_enabled,
            auto_zip=auto_zip,
            target_message=target_message,
            status_msg=status_msg,
            initial_text=stitch_onto,
        )

        if not full_response.strip():
            await current_stream_msg.edit_text("Model tidak mengembalikan respon.")
        elif buffering_for_zip or not stream_enabled or chunk_offset == 0:
            await _deliver_final_response(
                target_message,
                full_response,
                auto_zip=auto_zip,
                existing_message=current_stream_msg,
                was_interrupted=was_interrupted,
            )
        else:
            raw_remaining = full_response[chunk_offset:]
            if raw_remaining.strip():
                remaining_part = (
                    f"```{carried_fence_lang}\n{raw_remaining}"
                    if carried_fence_lang is not None
                    else raw_remaining
                )
                if was_interrupted:
                    remaining_part += (
                        "\n\n> Output terpotong oleh server API. Kirim /lanjut untuk meneruskan."
                    )
                await _send_html_chunks(
                    target_message,
                    remaining_part,
                    existing_message=current_stream_msg,
                )

        if stitch_onto:
            if full_response:
                db.update_last_assistant_message(chat_id, full_response)
                db.update_setting(chat_id, "last_response", full_response)
        else:
            stored_user = user_prompt or "[Lampiran]"
            if summaries:
                stored_user = f"[Lampiran: {', '.join(summaries)}]\n{stored_user}"
            if extra_contexts and len(extra_contexts[0]) <= 8000:
                stored_user = f"{stored_user}\n\n{extra_contexts[0]}"
            db.add_message(chat_id, "user", stored_user)
            if full_response:
                db.add_message(chat_id, "assistant", full_response)
                db.update_setting(chat_id, "last_response", full_response)

        db.record_usage(chat_id, model, prompt_tokens, completion_tokens)

    except asyncio.CancelledError:
        try:
            await status_msg.edit_text("Generasi respon dibatalkan.")
        except TelegramError:
            pass
        raise
    except Exception as exc:
        logger.exception("Error while generating AI response")
        err_text = (
            "Terjadi kesalahan saat menghubungi endpoint:\n"
            f"<code>{html.escape(str(exc)[:600])}</code>"
        )
        try:
            await status_msg.edit_text(err_text, parse_mode=ParseMode.HTML)
        except TelegramError:
            await target_message.reply_text(err_text, parse_mode=ParseMode.HTML)
    finally:
        stop_typing.set()
        typing_task.cancel()


async def _schedule_pipeline(
    target_message: Message,
    chat_id: int,
    user_prompt: str,
    attachments: list[ProcessedAttachment],
    bot,
    stitch_onto: str = "",
) -> None:
    prev = active_tasks.get(chat_id)
    if prev and not prev.done():
        await target_message.reply_text(
            "Masih memproses pesan sebelumnya. Tunggu selesai atau kirim /stop."
        )
        return

    task = asyncio.create_task(
        _run_ai_pipeline(
            target_message,
            chat_id,
            user_prompt,
            attachments,
            bot,
            stitch_onto=stitch_onto,
        )
    )
    active_tasks[chat_id] = task
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        if active_tasks.get(chat_id) is task:
            active_tasks.pop(chat_id, None)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update) or not update.message:
        return
    msg = update.message
    chat_id = update.effective_chat.id

    if msg.media_group_id:
        mg_id = msg.media_group_id
        if mg_id not in media_group_buffer:
            media_group_buffer[mg_id] = {
                "messages": [msg],
                "caption": msg.caption or "",
            }
            await asyncio.sleep(2.0)
            bundle = media_group_buffer.pop(mg_id, None)
            if not bundle:
                return
            attachments: list[ProcessedAttachment] = []
            for m in bundle["messages"]:
                att = await _extract_message_media(m)
                if att:
                    attachments.append(att)
            await _schedule_pipeline(
                bundle["messages"][0], chat_id, bundle["caption"], attachments, context.bot
            )
        else:
            media_group_buffer[mg_id]["messages"].append(msg)
            if msg.caption:
                media_group_buffer[mg_id]["caption"] = msg.caption
        return

    prompt_parts: list[str] = []
    attachments: list[ProcessedAttachment] = []

    if msg.reply_to_message:
        replied = msg.reply_to_message
        replied_text = replied.text or replied.caption
        if replied_text:
            prompt_parts.append(f"[Pesan yang dibalas]:\n{replied_text}")
        replied_att = await _extract_message_media(replied)
        if replied_att:
            attachments.append(replied_att)

    current_att = await _extract_message_media(msg)
    if current_att:
        attachments.append(current_att)

    current_text = (msg.text or msg.caption or "").strip()
    if current_text:
        prompt_parts.append(current_text)

    user_prompt = "\n\n".join(prompt_parts).strip()
    if not user_prompt and not attachments:
        return

    await _schedule_pipeline(msg, chat_id, user_prompt, attachments, context.bot)


async def post_init(application: Application) -> None:
    commands = [
        BotCommand("start", "Status dan mulai"),
        BotCommand("model", "Pilih model AI"),
        BotCommand("autozip", "Toggle auto-zip output file/kode"),
        BotCommand("lanjut", "Sambung output terpotong & repack .zip"),
        BotCommand("new", "Reset riwayat chat"),
        BotCommand("system", "Atur system prompt"),
        BotCommand("temp", "Atur temperature"),
        BotCommand("stream", "Toggle live streaming"),
        BotCommand("export", "Export respon ke .zip / .md"),
        BotCommand("stats", "Statistik pemakaian"),
        BotCommand("stop", "Hentikan proses"),
        BotCommand("help", "Daftar perintah"),
    ]
    await application.bot.set_my_commands(commands)


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise SystemExit(
            "BOT_TOKEN belum diisi. Edit file .env dan masukkan token dari @BotFather."
        )

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("autozip", cmd_autozip))
    app.add_handler(CommandHandler(["lanjut", "continue"], cmd_continue))
    app.add_handler(CommandHandler(["new", "reset"], cmd_reset))
    app.add_handler(CommandHandler("system", cmd_system))
    app.add_handler(CommandHandler("temp", cmd_temp))
    app.add_handler(CommandHandler("stream", cmd_stream))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CallbackQueryHandler(cb_model_select, pattern=r"^set_model:"))

    app.add_handler(
        MessageHandler(
            (
                filters.TEXT
                | filters.PHOTO
                | filters.Document.ALL
                | filters.AUDIO
                | filters.VOICE
                | filters.VIDEO
                | filters.Sticker.ALL
            )
            & ~filters.COMMAND,
            handle_message,
        )
    )

    logger.info("Bot berjalan...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
