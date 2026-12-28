import os
from typing import Optional, Tuple, Union


def _parse_int(value: str, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def parse_channel_value(value: Optional[str]) -> Optional[Union[int, str]]:
    """Parse Telegram channel ID (-100...) or @username; ignore placeholders."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    low = raw.lower()
    if low in ("0", "-100", "off", "none", "null", "disable", "disabled", "skip"):
        return None
    if "xxx" in low:
        return None
    if raw.startswith("@") and len(raw) > 3:
        return raw
    try:
        num = int(raw)
        return num if num not in (0, -100) else None
    except ValueError:
        return None


AVAILABLE_QUALITIES: Tuple[int, ...] = (360, 480, 720, 1080, 1280)


def parse_quality_value(value, default: Optional[int] = 720) -> Optional[int]:
    """Return int from AVAILABLE_QUALITIES, None for Auto/Best, or default."""
    if value is None:
        return default
    raw = str(value).strip().lower().rstrip("p")
    if raw in ("auto", "best", "max", "high", ""):
        return None
    try:
        num = int(raw)
        if num in AVAILABLE_QUALITIES:
            return num
    except ValueError:
        pass
    return default


# ============ TELEGRAM CORE CREDENTIALS (Render Env Variables) ============
API_ID: int = _parse_int(os.getenv("API_ID", "0"), 0)
API_HASH: str = os.getenv("API_HASH", "").strip()
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

# ============ LOGS & DEFAULTS ============
PREMIUM_LOGS: Optional[Union[int, str]] = parse_channel_value(
    os.getenv("PREMIUM_LOGS", "")
)
DEFAULT_CHANNEL_ID: Optional[Union[int, str]] = parse_channel_value(
    os.getenv("DEFAULT_CHANNEL_ID", "")
)

BOT_TEXT: str = os.getenv("BOT_TEXT", "Classplus Pro+ Bot").strip()
DEFAULT_COURSE_NAME: str = os.getenv("DEFAULT_COURSE_NAME", "Course Batch").strip()
DEFAULT_EXTRACTED_BY: str = os.getenv("DEFAULT_EXTRACTED_BY", "🇮🇳 Legend Team").strip()
DEVELOPER_URL: str = os.getenv("DEVELOPER_URL", "https://t.me/piyushh_rm").strip()
WELCOME_BANNER: str = os.getenv("WELCOME_BANNER", "https://envs.sh/PQ_.jpg").strip()

# ============ QUALITY & PIPELINE TUNING ============
DEFAULT_QUALITY: Optional[int] = parse_quality_value(
    os.getenv("DEFAULT_QUALITY", "720"), 720
)
ALLOW_TRANSCODE: bool = _parse_bool(os.getenv("ALLOW_TRANSCODE", "false"), False)
PREFLIGHT_TIMEOUT: int = max(
    30, min(_parse_int(os.getenv("PREFLIGHT_TIMEOUT", "180"), 180), 600)
)

_raw_mode = os.getenv("UPLOAD_MODE", "parallel").strip().lower()
UPLOAD_MODE: str = _raw_mode if _raw_mode in ("parallel", "album") else "parallel"

# Render Free (~512MB RAM) safe balanced defaults
DOWNLOAD_WORKERS: int = max(1, min(_parse_int(os.getenv("DOWNLOAD_WORKERS", "2"), 2), 4))
UPLOAD_WORKERS: int = max(1, min(_parse_int(os.getenv("UPLOAD_WORKERS", "3"), 3), 6))
PREFETCH_SIZE: int = max(1, min(_parse_int(os.getenv("PREFETCH_SIZE", "3"), 3), 6))
ALBUM_SIZE: int = max(2, min(_parse_int(os.getenv("ALBUM_SIZE", "4"), 4), 10))
SEG_CONCURRENCY: int = max(4, min(_parse_int(os.getenv("SEG_CONCURRENCY", "16"), 16), 32))
MAX_CONCURRENT_TRANSMISSIONS: int = max(
    1, min(_parse_int(os.getenv("MAX_CONCURRENT_TRANSMISSIONS", "8"), 8), 12)
)
