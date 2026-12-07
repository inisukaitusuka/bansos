import html
import re
from config import SAFE_CHUNK_LENGTH

_CODE_BLOCK_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:]*-{3,}[\s:]*(?:\|[\s:]*-{3,}[\s:]*)+\|?\s*$")


def _format_table_block(lines: list[str]) -> str:
    parsed_rows: list[list[str]] = []
    for idx, line in enumerate(lines):
        if idx == 1 and _TABLE_SEP_RE.match(line):
            continue
        stripped = line.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|"):
            stripped = stripped[:-1]
        cells = [c.strip() for c in stripped.split("|")]
        parsed_rows.append(cells)

    if not parsed_rows:
        return "\n".join(lines)

    col_count = max(len(r) for r in parsed_rows)
    col_widths = [0] * col_count
    for row in parsed_rows:
        while len(row) < col_count:
            row.append("")
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(cell))

    formatted: list[str] = []
    for row_idx, row in enumerate(parsed_rows):
        padded = " | ".join(cell.ljust(col_widths[i]) for i, cell in enumerate(row))
        formatted.append(padded)
        if row_idx == 0 and len(parsed_rows) > 1:
            sep = "-+-".join("-" * col_widths[i] for i in range(col_count))
            formatted.append(sep)

    return "<pre>" + html.escape("\n".join(formatted)) + "</pre>"


def _extract_tables(text: str, placeholders: list[str]) -> str:
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if i + 1 < n and "|" in lines[i] and _TABLE_SEP_RE.match(lines[i + 1]):
            table_lines = [lines[i], lines[i + 1]]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                table_lines.append(lines[i])
                i += 1
            token = f"\x00PH{len(placeholders)}\x00"
            placeholders.append(_format_table_block(table_lines))
            out.append(token)
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _clean_lang_label(info: str) -> str:
    token = info.strip().split()[0] if info.strip() else ""
    if ":" in token:
        token = token.split(":", 1)[0]
    token = re.sub(r"[^a-zA-Z0-9_+\-#.]", "", token)
    return token


def markdown_to_telegram_html(text: str) -> str:
    if not text:
        return ""

    text = text.replace("\r\n", "\n")
    placeholders: list[str] = []

    def _replace_code_block(match: re.Match) -> str:
        lang = _clean_lang_label(match.group(1))
        code = match.group(2)
        if code.endswith("\n"):
            code = code[:-1]
        escaped = html.escape(code)
        if lang:
            safe_lang = html.escape(lang, quote=True)
            rendered = f'<pre><code class="language-{safe_lang}">{escaped}</code></pre>'
        else:
            rendered = f"<pre><code>{escaped}</code></pre>"
        token = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(rendered)
        return token

    text = _CODE_BLOCK_RE.sub(_replace_code_block, text)

    if text.count("```") % 2 == 1:
        idx = text.rfind("```")
        tail = text[idx + 3 :]
        first_nl = tail.find("\n")
        if first_nl != -1:
            lang = _clean_lang_label(tail[:first_nl])
            code = tail[first_nl + 1 :]
        else:
            lang = ""
            code = tail
        escaped = html.escape(code)
        if lang:
            safe_lang = html.escape(lang, quote=True)
            rendered = f'<pre><code class="language-{safe_lang}">{escaped}</code></pre>'
        else:
            rendered = f"<pre><code>{escaped}</code></pre>"
        token = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(rendered)
        text = text[:idx] + token

    text = _extract_tables(text, placeholders)

    def _replace_inline_code(match: re.Match) -> str:
        escaped = html.escape(match.group(1))
        token = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(f"<code>{escaped}</code>")
        return token

    text = _INLINE_CODE_RE.sub(_replace_inline_code, text)

    def _replace_link(match: re.Match) -> str:
        label = html.escape(match.group(1))
        url = html.escape(match.group(2), quote=True)
        token = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(f'<a href="{url}">{label}</a>')
        return token

    text = _LINK_RE.sub(_replace_link, text)

    text = html.escape(text)

    lines = text.split("\n")
    processed_lines: list[str] = []
    quote_buf: list[str] = []

    def _flush_quote() -> None:
        if quote_buf:
            processed_lines.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
            quote_buf.clear()

    for line in lines:
        q_match = re.match(r"^\s*&gt;\s?(.*)$", line)
        if q_match:
            quote_buf.append(q_match.group(1))
            continue
        _flush_quote()

        if re.match(r"^\s*([-*_])\1{2,}\s*$", line):
            processed_lines.append("──────────")
            continue

        h_match = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*$", line)
        if h_match:
            processed_lines.append(f"<b>{h_match.group(1)}</b>")
            continue

        ul_match = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if ul_match:
            indent = "  " * (len(ul_match.group(1)) // 2)
            processed_lines.append(f"{indent}• {ul_match.group(2)}")
            continue

        processed_lines.append(line)

    _flush_quote()
    text = "\n".join(processed_lines)

    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", text, flags=re.DOTALL)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<i>\1</i>", text)

    for idx, value in enumerate(placeholders):
        text = text.replace(f"\x00PH{idx}\x00", value)

    return text.strip()


def find_open_fence(markdown_text: str) -> str | None:
    """
    Return the fence language string ('' if unlabeled) if markdown_text ends
    inside an unclosed triple-backtick code fence, or None if balanced.
    """
    in_fence = False
    current_lang = ""
    for line in markdown_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                current_lang = _clean_lang_label(stripped[3:])
            else:
                in_fence = False
                current_lang = ""
    return current_lang if in_fence else None


def stitch_continuation(existing: str, addition: str) -> str:
    """
    Seamlessly join a continuation chunk onto truncated markdown/code without
    duplicating code fences or repeated overlapping tail lines.
    """
    if not existing:
        return addition
    if not addition:
        return existing

    clean_add = addition
    open_lang = find_open_fence(existing)
    if open_lang is not None:
        # If the model restarted with ```python\n while we're still inside the fence, strip it
        m = re.match(r"^\s*```[^\n`]*\n", clean_add)
        if m:
            clean_add = clean_add[m.end() :]

    # Remove exact character overlap at boundary (up to 400 chars)
    max_overlap = min(len(existing), len(clean_add), 400)
    overlap_len = 0
    for k in range(max_overlap, 15, -1):
        if existing.endswith(clean_add[:k]):
            overlap_len = k
            break
    if overlap_len > 0:
        clean_add = clean_add[overlap_len:]

    # Ensure newline separation if needed when both look like separate lines
    if (
        existing
        and clean_add
        and not existing.endswith("\n")
        and not clean_add.startswith("\n")
        and clean_add.lstrip().startswith(("def ", "async def ", "class ", "except ", "finally:", "elif ", "else:", "```"))
    ):
        return existing + "\n" + clean_add

    return existing + clean_add


_TAG_TOKEN_RE = re.compile(r"(</?(?:b|i|u|s|code|pre|blockquote|a)(?:\s+[^>]*)?>)")


def _update_tag_stack(chunk: str, stack: list[tuple[str, str]]) -> list[tuple[str, str]]:
    current = list(stack)
    for match in _TAG_TOKEN_RE.finditer(chunk):
        token = match.group(1)
        if token.startswith("</"):
            tag_name = token[2:-1].strip().lower()
            for i in range(len(current) - 1, -1, -1):
                if current[i][0] == tag_name:
                    current.pop(i)
                    break
        else:
            tag_name = token[1:-1].split()[0].lower()
            current.append((tag_name, token))
    return current


def split_telegram_html(html_text: str, max_len: int = SAFE_CHUNK_LENGTH) -> list[str]:
    if not html_text:
        return []
    if len(html_text) <= max_len:
        return [html_text]

    chunks: list[str] = []
    remaining = html_text
    open_stack: list[tuple[str, str]] = []

    while remaining:
        prefix = "".join(open_tag for _, open_tag in open_stack)
        budget = max_len - len(prefix) - 100
        if budget < 500:
            budget = max_len - 100

        if len(remaining) <= budget:
            final_piece = prefix + remaining
            end_stack = _update_tag_stack(remaining, open_stack)
            suffix = "".join(f"</{tag}>" for tag, _ in reversed(end_stack))
            chunks.append(final_piece + suffix)
            break

        slice_part = remaining[:budget]
        split_at = -1

        for sep in ("\n\n", "\n", " "):
            pos = slice_part.rfind(sep)
            if pos > budget // 3:
                split_at = pos + len(sep)
                break

        if split_at == -1:
            split_at = budget

        last_lt = remaining.rfind("<", 0, split_at)
        last_gt = remaining.rfind(">", 0, split_at)
        if last_lt > last_gt:
            split_at = last_lt

        last_amp = remaining.rfind("&", max(0, split_at - 10), split_at)
        last_semi = remaining.rfind(";", max(0, split_at - 10), split_at)
        if last_amp > last_semi:
            split_at = last_amp

        if split_at <= 0:
            split_at = budget

        raw_piece = remaining[:split_at]
        remaining = remaining[split_at:].lstrip("\n")

        next_stack = _update_tag_stack(raw_piece, open_stack)
        suffix = "".join(f"</{tag}>" for tag, _ in reversed(next_stack))
        chunks.append((prefix + raw_piece).rstrip() + suffix)
        open_stack = next_stack

    return [c for c in chunks if c.strip()]


def split_plain_text(text: str, max_len: int = SAFE_CHUNK_LENGTH) -> list[str]:
    if not text:
        return []
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        part = remaining[:max_len]
        pos = max(part.rfind("\n\n"), part.rfind("\n"), part.rfind(" "))
        if pos < max_len // 3:
            pos = max_len
        chunks.append(remaining[:pos].rstrip())
        remaining = remaining[pos:].lstrip()
    return chunks
