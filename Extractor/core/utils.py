from config import PREMIUM_LOGS


def is_log_enabled() -> bool:
    return bool(PREMIUM_LOGS) and str(PREMIUM_LOGS) != "-100"


async def forward_to_log(message, title: str = ""):
    """Forward message safely to logs channel."""
    if not is_log_enabled():
        return
    try:
        await message.forward(PREMIUM_LOGS)
    except Exception as e:
        print(f"Log forward error ({title}): {e}")
