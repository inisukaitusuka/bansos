import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(_env_path):
        with open(_env_path, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_BASE_URL = os.getenv("API_BASE_URL", "https://bansos.gratis/v1").strip()
API_KEY = os.getenv("API_KEY", "").strip()

MODELS = [
    "claude-fable-5.2",
    "gpt-6.2-astra",
    "glm-5.4",
    "kimi-k3.1-pro",
    "qwen4-max",
    "deepseek-v4.1-flash-1017",
]

DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", MODELS[0]).strip()
if DEFAULT_MODEL not in MODELS:
    DEFAULT_MODEL = MODELS[0]

_raw_allowed = os.getenv("ALLOWED_USERS", "").strip()
ALLOWED_USERS: set[int] = set()
if _raw_allowed:
    for item in _raw_allowed.split(","):
        item = item.strip()
        if item.isdigit():
            ALLOWED_USERS.add(int(item))

MAX_HISTORY = int(os.getenv("MAX_HISTORY", "20"))
MAX_FILE_CHARS = int(os.getenv("MAX_FILE_CHARS", "60000"))
MAX_ZIP_FILES = int(os.getenv("MAX_ZIP_FILES", "40"))
MAX_ZIP_UNCOMPRESSED_BYTES = 25 * 1024 * 1024  # 25 MB safety limit
STREAM_ENABLED_DEFAULT = os.getenv("STREAM_ENABLED", "true").lower() in ("1", "true", "yes")
AUTO_ZIP_ENABLED_DEFAULT = os.getenv("AUTO_ZIP_ENABLED", "true").lower() in ("1", "true", "yes")
AUTO_ZIP_MIN_CHARS = int(os.getenv("AUTO_ZIP_MIN_CHARS", "700"))
AUTO_ZIP_MIN_LINES = int(os.getenv("AUTO_ZIP_MIN_LINES", "20"))
API_MAX_RETRIES = int(os.getenv("API_MAX_RETRIES", "3"))
AUTO_CONTINUE_MAX = int(os.getenv("AUTO_CONTINUE_MAX", "3"))

TELEGRAM_MAX_LENGTH = 4096
SAFE_CHUNK_LENGTH = 3850

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful, concise, and accurate AI assistant. "
    "Answer in the same language as the user unless requested otherwise. "
    "Use clean standard Markdown formatting. "
    "Whenever providing a complete source code file or config file, write its filename "
    "explicitly right before the fenced code block in the format `File: nama_file.ext`."
)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_data.db")
