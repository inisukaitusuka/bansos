import base64
import io
import mimetypes
import os
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from config import MAX_FILE_CHARS, MAX_ZIP_FILES, MAX_ZIP_UNCOMPRESSED_BYTES

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs",
    ".html", ".htm", ".css", ".scss", ".less", ".vue", ".svelte",
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".sh", ".bash", ".zsh", ".fish", ".bat", ".ps1",
    ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".java", ".kt", ".kts",
    ".go", ".rs", ".rb", ".php", ".pl", ".lua", ".swift", ".dart", ".r",
    ".sql", ".graphql", ".gql", ".proto", ".xml", ".svg",
    ".dockerfile", ".makefile", ".gitignore", ".dockerignore",
}

TEXT_FILENAMES = {
    "dockerfile", "makefile", "procfile", "gemfile", "rakefile",
    "cmakelists.txt", "readme", "license", "changelog", ".env", ".gitignore",
}

IGNORED_DIRS = {
    "__macosx", ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".idea", ".vscode", "dist", "build", ".next", ".cache", "target",
}


@dataclass
class ProcessedAttachment:
    summary: str
    text_context: str = ""
    image_data_uris: list[str] = field(default_factory=list)


def _is_ignored_path(path: str) -> bool:
    parts = [p.lower() for p in path.replace("\\", "/").split("/") if p]
    return any(p in IGNORED_DIRS for p in parts)


def _is_text_filename(filename: str) -> bool:
    base = os.path.basename(filename).lower()
    if base in TEXT_FILENAMES:
        return True
    _, ext = os.path.splitext(base)
    return ext in TEXT_EXTENSIONS


def _looks_like_text(data: bytes) -> bool:
    if not data:
        return True
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        non_printable = sum(1 for b in sample if b < 9 or (13 < b < 32))
        return (non_printable / len(sample)) < 0.05


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_pdf_bytes(data: bytes) -> str:
    if PdfReader is None:
        return "[PDF terdeteksi, tetapi library 'pypdf' belum terpasang. Jalankan: pip install pypdf]"
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for idx, page in enumerate(reader.pages, start=1):
            content = (page.extract_text() or "").strip()
            if content:
                pages.append(f"--- Halaman {idx} ---\n{content}")
        if not pages:
            return "[PDF tidak memiliki teks yang dapat diekstrak (kemungkinan scan gambar).]"
        return "\n\n".join(pages)
    except Exception as exc:
        return f"[Gagal membaca PDF: {exc}]"


def _extract_docx_bytes(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if "word/document.xml" not in zf.namelist():
                return "[File DOCX tidak valid.]"
            xml_data = zf.read("word/document.xml")
        root = ET.fromstring(xml_data)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs: list[str] = []
        for p in root.findall(".//w:p", ns):
            texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
            if texts:
                paragraphs.append("".join(texts))
        return "\n".join(paragraphs) if paragraphs else "[Dokumen DOCX kosong.]"
    except Exception as exc:
        return f"[Gagal membaca DOCX: {exc}]"


def _extract_xlsx_bytes(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        parts = [
                            t.text
                            for t in si.iter()
                            if (t.tag.endswith("}t") or t.tag == "t") and t.text
                        ]
                        shared_strings.append("".join(parts))

            sheet_names = sorted(
                n
                for n in zf.namelist()
                if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            output: list[str] = []
            for s_idx, s_name in enumerate(sheet_names, start=1):
                s_root = ET.fromstring(zf.read(s_name))
                rows_text: list[str] = []
                for row in s_root.iter():
                    if not (row.tag.endswith("}row") or row.tag == "row"):
                        continue
                    cells: list[str] = []
                    for c in row:
                        if not (c.tag.endswith("}c") or c.tag == "c"):
                            continue
                        cell_type = c.attrib.get("t", "")
                        val = ""
                        for child in c:
                            if child.tag.endswith("}v") or child.tag == "v":
                                raw = child.text or ""
                                if (
                                    cell_type == "s"
                                    and raw.isdigit()
                                    and int(raw) < len(shared_strings)
                                ):
                                    val = shared_strings[int(raw)]
                                else:
                                    val = raw
                            elif child.tag.endswith("}is") or child.tag == "is":
                                val = "".join(
                                    t.text or ""
                                    for t in child.iter()
                                    if t.tag.endswith("}t")
                                )
                        cells.append(val)
                    if any(cells):
                        rows_text.append(" | ".join(cells))
                if rows_text:
                    output.append(f"--- Sheet {s_idx} ---\n" + "\n".join(rows_text[:200]))
            return "\n\n".join(output) if output else "[File XLSX kosong.]"
    except Exception as exc:
        return f"[Gagal membaca XLSX: {exc}]"


def _extract_pptx_bytes(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            slides = sorted(
                n
                for n in zf.namelist()
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            )
            parts: list[str] = []
            for idx, slide_name in enumerate(slides, start=1):
                root = ET.fromstring(zf.read(slide_name))
                texts = [
                    t.text
                    for t in root.iter()
                    if (t.tag.endswith("}t") or t.tag == "t") and t.text
                ]
                if texts:
                    parts.append(f"--- Slide {idx} ---\n" + " ".join(texts))
            return "\n\n".join(parts) if parts else "[Presentasi PPTX kosong.]"
    except Exception as exc:
        return f"[Gagal membaca PPTX: {exc}]"


def _truncate(text: str, max_chars: int = MAX_FILE_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return (
        text[:max_chars]
        + f"\n\n[... Konten dipotong pada {max_chars:,} karakter dari total {len(text):,} karakter ...]"
    )


def _process_zip(filename: str, data: bytes) -> ProcessedAttachment:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ProcessedAttachment(
            summary=f"File ZIP rusak: {filename}",
            text_context=f"[File {filename} bukan arsip ZIP yang valid.]",
        )

    with zf:
        entries = [
            info
            for info in zf.infolist()
            if not info.is_dir() and not _is_ignored_path(info.filename)
        ]
        tree_lines = [f"- {info.filename} ({info.file_size:,} bytes)" for info in entries[:150]]
        if len(entries) > 150:
            tree_lines.append(f"... dan {len(entries) - 150} file lainnya.")

        extracted_sections: list[str] = []
        skipped_binary: list[str] = []
        total_uncompressed = 0
        files_read = 0
        chars_used = 0

        for info in entries:
            if files_read >= MAX_ZIP_FILES or chars_used >= MAX_FILE_CHARS:
                break
            if info.file_size > 5 * 1024 * 1024:
                skipped_binary.append(f"{info.filename} (terlalu besar: {info.file_size:,} bytes)")
                continue
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                skipped_binary.append(f"{info.filename} (melewati batas total ekstraksi)")
                break

            try:
                raw = zf.read(info.filename)
            except Exception as exc:
                skipped_binary.append(f"{info.filename} (error baca: {exc})")
                continue

            ext = os.path.splitext(info.filename)[1].lower()
            if ext == ".pdf":
                content = _extract_pdf_bytes(raw)
            elif ext == ".docx":
                content = _extract_docx_bytes(raw)
            elif ext == ".xlsx":
                content = _extract_xlsx_bytes(raw)
            elif ext == ".pptx":
                content = _extract_pptx_bytes(raw)
            elif _is_text_filename(info.filename) or _looks_like_text(raw):
                content = _decode_text(raw)
            else:
                skipped_binary.append(info.filename)
                continue

            remaining_budget = MAX_FILE_CHARS - chars_used
            if len(content) > remaining_budget:
                content = content[:remaining_budget] + "\n[... dipotong ...]"
            extracted_sections.append(f"=== FILE: {info.filename} ===\n{content}")
            chars_used += len(content)
            files_read += 1

    parts = [
        f"[ARSIP ZIP: {filename} | Total file: {len(entries)} | Dibaca: {files_read}]",
        "Struktur isi arsip:\n" + "\n".join(tree_lines),
    ]
    if skipped_binary:
        parts.append("File biner/dilewati: " + ", ".join(skipped_binary[:30]))
    if extracted_sections:
        parts.append("\n\n".join(extracted_sections))

    return ProcessedAttachment(
        summary=f"ZIP {filename} ({files_read}/{len(entries)} file dibaca)",
        text_context=_truncate("\n\n".join(parts)),
    )


def _process_tar(filename: str, data: bytes) -> ProcessedAttachment:
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except Exception as exc:
        return ProcessedAttachment(
            summary=f"Arsip TAR rusak: {filename}",
            text_context=f"[Gagal membuka arsip {filename}: {exc}]",
        )

    with tf:
        members = [m for m in tf.getmembers() if m.isfile() and not _is_ignored_path(m.name)]
        tree_lines = [f"- {m.name} ({m.size:,} bytes)" for m in members[:150]]
        extracted: list[str] = []
        files_read = 0
        chars_used = 0

        for m in members:
            if files_read >= MAX_ZIP_FILES or chars_used >= MAX_FILE_CHARS:
                break
            if m.size > 5 * 1024 * 1024:
                continue
            fobj = tf.extractfile(m)
            if not fobj:
                continue
            raw = fobj.read()
            if _is_text_filename(m.name) or _looks_like_text(raw):
                text = _decode_text(raw)
                rem = MAX_FILE_CHARS - chars_used
                if len(text) > rem:
                    text = text[:rem] + "\n[... dipotong ...]"
                extracted.append(f"=== FILE: {m.name} ===\n{text}")
                chars_used += len(text)
                files_read += 1

    body = (
        f"[ARSIP TAR: {filename} | Total file: {len(members)} | Dibaca: {files_read}]\n"
        + "Struktur:\n"
        + "\n".join(tree_lines)
        + "\n\n"
        + "\n\n".join(extracted)
    )
    return ProcessedAttachment(
        summary=f"TAR {filename} ({files_read}/{len(members)} file dibaca)",
        text_context=_truncate(body),
    )


def process_image_bytes(
    data: bytes, filename: str = "photo.jpg", mime_type: str | None = None
) -> ProcessedAttachment:
    if not mime_type:
        guessed, _ = mimetypes.guess_type(filename)
        mime_type = guessed or "image/jpeg"
    b64 = base64.b64encode(data).decode("ascii")
    return ProcessedAttachment(
        summary=f"Gambar {filename} ({len(data):,} bytes)",
        image_data_uris=[f"data:{mime_type};base64,{b64}"],
    )


def process_document_bytes(
    filename: str, data: bytes, mime_type: str | None = None
) -> ProcessedAttachment:
    safe_name = filename or "attachment"
    lower_name = safe_name.lower()
    _, ext = os.path.splitext(lower_name)

    if ext in IMAGE_EXTENSIONS or (mime_type and mime_type.startswith("image/")):
        return process_image_bytes(data, safe_name, mime_type)

    if ext == ".zip":
        return _process_zip(safe_name, data)

    if lower_name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        return _process_tar(safe_name, data)

    if ext == ".pdf":
        extracted = _extract_pdf_bytes(data)
        return ProcessedAttachment(
            summary=f"PDF {safe_name}",
            text_context=_truncate(f"[FILE PDF: {safe_name}]\n\n{extracted}"),
        )

    if ext == ".docx":
        extracted = _extract_docx_bytes(data)
        return ProcessedAttachment(
            summary=f"DOCX {safe_name}",
            text_context=_truncate(f"[FILE DOCX: {safe_name}]\n\n{extracted}"),
        )

    if ext == ".xlsx":
        extracted = _extract_xlsx_bytes(data)
        return ProcessedAttachment(
            summary=f"XLSX {safe_name}",
            text_context=_truncate(f"[FILE XLSX: {safe_name}]\n\n{extracted}"),
        )

    if ext == ".pptx":
        extracted = _extract_pptx_bytes(data)
        return ProcessedAttachment(
            summary=f"PPTX {safe_name}",
            text_context=_truncate(f"[FILE PPTX: {safe_name}]\n\n{extracted}"),
        )

    if _is_text_filename(safe_name) or _looks_like_text(data):
        text = _decode_text(data)
        return ProcessedAttachment(
            summary=f"File teks {safe_name} ({len(data):,} bytes)",
            text_context=_truncate(f"[FILE: {safe_name}]\n\n{text}"),
        )

    hex_preview = data[:32].hex(" ")
    return ProcessedAttachment(
        summary=f"File biner {safe_name} ({len(data):,} bytes)",
        text_context=(
            f"[FILE BINER: {safe_name} | MIME: {mime_type or 'unknown'} | "
            f"Ukuran: {len(data):,} bytes | Header Hex: {hex_preview}]\n"
            "File ini berformat biner sehingga isinya tidak bisa dibaca langsung sebagai teks."
        ),
    )
