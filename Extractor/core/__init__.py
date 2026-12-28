import asyncio
import logging

try:
    import uvloop

    if not isinstance(asyncio.get_event_loop_policy(), uvloop.EventLoopPolicy):
        uvloop.install()
    UVLOOP_ENABLED = True
except ImportError:
    UVLOOP_ENABLED = False

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client
from pyrogram.enums import ParseMode

from config import (
    API_HASH,
    API_ID,
    BOT_TOKEN,
    MAX_CONCURRENT_TRANSMISSIONS,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%d-%m-%Y %H:%M:%S",
)
logger = logging.getLogger("Extractor")

if not API_ID or not API_HASH or not BOT_TOKEN:
    raise RuntimeError(
        "Missing Telegram credentials! Render Environment tab mein API_ID, API_HASH aur BOT_TOKEN set karein."
    )

app = Client(
    "classplus_pro_plus",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    workers=16,
    sleep_threshold=60,
    max_concurrent_transmissions=MAX_CONCURRENT_TRANSMISSIONS,
    parse_mode=ParseMode.HTML,
)

logger.info(
    "Pyrogram Client ready (uvloop=%s, max_tx=%s)",
    UVLOOP_ENABLED,
    MAX_CONCURRENT_TRANSMISSIONS,
)
