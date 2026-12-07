import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from config import AUTO_ZIP_MIN_CHARS, AUTO_ZIP_MIN_LINES

# Matches both closed fences (```lang\n...```) and unclosed trailing fences (```lang\n...EOF)
_FENCE_CLOSED_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_FENCE_UNCLOSED_TAIL_RE = re.compile(r"```([^\n`]*)\n(.*)$", re.DOTALL)

_LANG_TO_EXT = {
    "python": "py", "py": "py",
    "javascript": "js", "js": "js",
    "typescript": "ts", "ts": "ts",
    "jsx": "jsx", "tsx": "tsx",
    "bash": "sh", "sh": "sh", "shell": "sh", "zsh": "sh",
    "powershell": "ps1", "ps1": "ps1", "bat": "bat", "cmd": "bat",
    "html": "html", "htm": "html", "css": "css", "scss": "scss",
    "json": "json", "yaml": "yaml", "yml": "yml", "toml": "toml",
    "ini": "ini", "cfg": "cfg", "conf": "conf", "env": "env", "dotenv": "env",
    "sql": "sql", "xml": "xml", "svg": "svg",
    "markdown": "md", "md": "md", "txt": "txt", "text": "txt",
    "go": "go", "golang": "go", "rust": "rs", "rs": "rs",
    "java": "java", "kotlin": "kt", "kt": "kt",
    "c": "c", "cpp": "cpp", "c++": "cpp", "csharp": "cs", "cs": "cs",
    "php": "php", "ruby": "rb", "rb": "rb", "lua": "lua",
    "swift": "swift", "dart": "dart", "dockerfile": "Dockerfile",
}

_KNOWN_EXTENSIONLESS = {
    "dockerfile", "makefile", "procfile", "gemfile", "rakefile",
    ".env", ".env.example", ".gitignore", ".dockerignore",
}

_SHELL_LANGS = {"bash", "sh", "shell", "zsh", "console", "terminal", "cmd", "powershell"}

_FILENAME_TOKEN_RE = re.compile(
    r"(?<![\w/.-])("
    r"(?:[a-zA-Z0-9_.-]+/)*"
    r"(?:\.(?:env(?:\.[a-zA-Z0-9_-]+)?|gitignore|dockerignore|htaccess)"
    r"|[a-zA-Z0-9_.-]+\.[a-zA-Z0-9]{1,8}"
    r"|Dockerfile|Makefile|Procfile)"
    r")(?![\w/.-])"
)


@dataclass
class ExtractedFile:
    filename: str
    lang: str
    content: str
    line_count: int
    explicit_name: bool
    span: tuple[int, int]
    truncated: bool = False


@dataclass
class PackageResult:
    should_zip: bool
    cleaned_markdown: str
    zip_filename: str = "output_files.zip"
    zip_bytes: bytes = b""
    packed_files: list[ExtractedFile] = field(default_factory=list)
    has_truncated: bool = False


def _sanitize_relpath(raw: str) -> str | None:
    cleaned = raw.strip().strip("`\"'*:()[]<>")
    cleaned = cleaned.replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned or len(cleaned) > 120:
        return None
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts:
        return None
    base = parts[-1]
    lower = base.lower()
    if lower in _KNOWN_EXTENSIONLESS:
        return "/".join(parts)
    if "." in base and not base.endswith("."):
        ext = base.rsplit(".", 1)[1].lower()
        if ext.isdigit() or len(ext) > 8:
            return None
        return "/".join(parts)
    return None


def _detect_filename(info_str: str, preceding_text: str, code: str) -> tuple[str | None, bool]:
    info = info_str.strip()
    if ":" in info:
        candidate = _sanitize_relpath(info.split(":", 1)[1])
        if candidate:
            return candidate, True
    title_match = re.search(r'(?:title|file|filename)=["\']?([^"\'\s]+)', info, re.IGNORECASE)
    if title_match:
        candidate = _sanitize_relpath(title_match.group(1))
        if candidate:
            return candidate, True
    for tok in info.split()[1:]:
        candidate = _sanitize_relpath(tok)
        if candidate:
            return candidate, True

    prev_lines = [ln.strip() for ln in preceding_text.splitlines() if ln.strip()][-2:]
    for line in reversed(prev_lines):
        bt_matches = re.findall(r"`([^`\n]+)`", line)
        for bt in reversed(bt_matches):
            candidate = _sanitize_relpath(bt)
            if candidate:
                return candidate, True

        if len(line) <= 140:
            no_urls = re.sub(r"https?://\S+", "", line)
            matches = _FILENAME_TOKEN_RE.findall(no_urls)
            for m in reversed(matches):
                candidate = _sanitize_relpath(m)
                if candidate:
                    return candidate, True

    first_lines = [ln.strip() for ln in code.splitlines()[:2] if ln.strip()]
    for fl in first_lines:
        cm = re.match(r"^(?:#|//|--|<!--)\s*(?:file\s*:\s*)?([^\s*]+)", fl, re.IGNORECASE)
        if cm:
            candidate = _sanitize_relpath(cm.group(1))
            if candidate:
                return candidate, True

    return None, False


def _dedupe_filename(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    idx = 2
    while True:
        cand = f"{stem}_{idx}{ext}"
        if cand not in used:
            used.add(cand)
            return cand
        idx += 1


def _build_zip_bytes(
    files: list[ExtractedFile], include_full_md: str | None = None
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.writestr(f.filename, f.content)
        if include_full_md is not None:
            zf.writestr("full_response.md", include_full_md)
    return buf.getvalue()


def _iter_fenced_blocks(markdown_text: str) -> list[tuple[int, int, str, str, bool]]:
    """
    Returns list of (start, end, info_str, code_body, is_truncated_unclosed).
    Properly captures BOTH closed ```...``` blocks AND an unclosed trailing ```... block.
    """
    blocks: list[tuple[int, int, str, str, bool]] = []
    last_end = 0
    for m in _FENCE_CLOSED_RE.finditer(markdown_text):
        blocks.append((m.start(), m.end(), m.group(1), m.group(2), False))
        last_end = m.end()

    tail = markdown_text[last_end:]
    if "```" in tail:
        um = _FENCE_UNCLOSED_TAIL_RE.search(tail)
        if um:
            abs_start = last_end + um.start()
            abs_end = len(markdown_text)
            blocks.append((abs_start, abs_end, um.group(1), um.group(2), True))

    return blocks


def package_response(
    markdown_text: str,
    force_zip: bool = False,
    min_chars: int = AUTO_ZIP_MIN_CHARS,
    min_lines: int = AUTO_ZIP_MIN_LINES,
) -> PackageResult:
    if not markdown_text:
        return PackageResult(should_zip=False, cleaned_markdown="")

    candidates: list[ExtractedFile] = []
    used_names: set[str] = set()
    unnamed_counter = 1

    for start, end, info_raw, code, is_truncated in _iter_fenced_blocks(markdown_text):
        info = info_raw.strip()
        lang_raw = info.split()[0].lower() if info else ""
        if ":" in lang_raw:
            lang_raw = lang_raw.split(":", 1)[0]

        preceding = markdown_text[max(0, start - 320) : start]
        detected_name, is_explicit = _detect_filename(info, preceding, code)
        line_count = len(code.splitlines())

        is_short_shell = (
            lang_raw in _SHELL_LANGS
            and not is_explicit
            and line_count < 15
            and len(code) < 600
        )
        if is_short_shell and not force_zip:
            continue

        is_substantial = len(code) >= min_chars or line_count >= min_lines
        if not (is_explicit or is_substantial or force_zip):
            continue

        if detected_name:
            final_name = _dedupe_filename(detected_name, used_names)
        else:
            ext = _LANG_TO_EXT.get(lang_raw, "txt")
            if ext == "Dockerfile":
                raw_name = "Dockerfile"
            else:
                raw_name = f"script_{unnamed_counter}.{ext}"
                unnamed_counter += 1
            final_name = _dedupe_filename(raw_name, used_names)

        candidates.append(
            ExtractedFile(
                filename=final_name,
                lang=lang_raw or "text",
                content=code,
                line_count=line_count,
                explicit_name=is_explicit,
                span=(start, end),
                truncated=is_truncated,
            )
        )

    if not candidates:
        return PackageResult(should_zip=False, cleaned_markdown=markdown_text)

    has_substantial = any(
        len(f.content) >= min_chars or f.line_count >= min_lines for f in candidates
    )
    named_count = sum(1 for f in candidates if f.explicit_name)
    should_zip = force_zip or has_substantial or named_count >= 2

    if not should_zip:
        return PackageResult(should_zip=False, cleaned_markdown=markdown_text)

    out_parts: list[str] = []
    cursor = 0
    for f in candidates:
        start, end = f.span
        out_parts.append(markdown_text[cursor:start])
        status_note = " — terpotong dari API, kirim /lanjut untuk menyambung" if f.truncated else ""
        out_parts.append(f"`[File di .zip: {f.filename} — {f.line_count} baris{status_note}]`")
        cursor = end
    out_parts.append(markdown_text[cursor:])
    cleaned = "".join(out_parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if len(candidates) == 1:
        stem = os.path.splitext(os.path.basename(candidates[0].filename))[0]
        stem = re.sub(r"[^a-zA-Z0-9_-]", "_", stem) or "code"
        zip_name = f"{stem}.zip"
    else:
        zip_name = "project_files.zip"

    zip_bytes = _build_zip_bytes(
        candidates, include_full_md=markdown_text if force_zip else None
    )

    return PackageResult(
        should_zip=True,
        cleaned_markdown=cleaned,
        zip_filename=zip_name,
        zip_bytes=zip_bytes,
        packed_files=candidates,
        has_truncated=any(f.truncated for f in candidates),
    )
