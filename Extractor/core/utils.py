import logging
from typing import Optional, Union

from config import PREMIUM_LOGS

logger = logging.getLogger("Extractor.utils")


def is_log_enabled() -> bool:
    return bool(PREMIUM_LOGS) and str(PREMIUM_LOGS) not in ("0", "-100")


def format_channel_display(
    channel_id: Optional[Union[int, str]], title: str = ""
) -> str:
    if not channel_id:
        return "🔴 Off (Sirf Current Chat)"
    if title:
        return f"🟢 {title} ({channel_id})"
    return f"🟢 {channel_id}"


async def forward_to_log(message, title: str = ""):
    """Safely forward a message to PREMIUM_LOGS channel if configured."""
    if not is_log_enabled():
        return
    try:
        await message.forward(PREMIUM_LOGS)
    except Exception as exc:
        logger.warning("Log forward error (%s): %s", title, exc)
