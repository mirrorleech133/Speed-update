import os


def _parse_int(value: str, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


# Telegram Bot Configuration (Render Environment Variables se load hota hai)
API_ID = _parse_int(os.getenv("API_ID", "0"), 0)
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Premium Logs Channel (optional - blank ya -100 hone par disabled)
_raw_logs = _parse_int(os.getenv("PREMIUM_LOGS", "-100"), -100)
PREMIUM_LOGS = _raw_logs if _raw_logs not in (0, -100) else None

# Bot Text
BOT_TEXT = os.getenv("BOT_TEXT", "Classplus Downloader Bot").strip()

# Multi-video upload mode: "parallel" (multiple videos ek saath alag-alag upload)
# ya "album" (2-10 videos ek hi Telegram Media Group message mein)
_raw_mode = os.getenv("UPLOAD_MODE", "parallel").strip().lower()
UPLOAD_MODE = _raw_mode if _raw_mode in ("parallel", "album") else "parallel"

# Speed / RAM Tuning (Render Free ~512MB RAM ke liye balanced defaults)
DOWNLOAD_WORKERS = max(1, min(_parse_int(os.getenv("DOWNLOAD_WORKERS", "2"), 2), 4))
UPLOAD_WORKERS = max(1, min(_parse_int(os.getenv("UPLOAD_WORKERS", "3"), 3), 6))
PREFETCH_SIZE = max(1, min(_parse_int(os.getenv("PREFETCH_SIZE", "3"), 3), 6))
ALBUM_SIZE = max(2, min(_parse_int(os.getenv("ALBUM_SIZE", "4"), 4), 10))
SEG_CONCURRENCY = max(4, min(_parse_int(os.getenv("SEG_CONCURRENCY", "16"), 16), 32))
MAX_CONCURRENT_TRANSMISSIONS = max(
    1, min(_parse_int(os.getenv("MAX_CONCURRENT_TRANSMISSIONS", "8"), 8), 12)
)
