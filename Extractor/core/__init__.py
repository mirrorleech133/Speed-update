import asyncio

try:
    import uvloop
    if not isinstance(asyncio.get_event_loop_policy(), uvloop.EventLoopPolicy):
        uvloop.install()
except ImportError:
    pass

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client
from pyrogram.enums import ParseMode
from config import (
    API_ID,
    API_HASH,
    BOT_TOKEN,
    MAX_CONCURRENT_TRANSMISSIONS,
)

if not API_ID or not API_HASH or not BOT_TOKEN:
    raise RuntimeError(
        "Missing credentials! Render Environment tab mein API_ID, API_HASH aur BOT_TOKEN set karein."
    )

app = Client(
    "classplus_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    workers=16,
    sleep_threshold=60,
    max_concurrent_transmissions=MAX_CONCURRENT_TRANSMISSIONS,
    parse_mode=ParseMode.HTML,
)
