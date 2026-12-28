import asyncio

try:
    import uvloop

    if not isinstance(asyncio.get_event_loop_policy(), uvloop.EventLoopPolicy):
        uvloop.install()
    UVLOOP_ACTIVE = True
except ImportError:
    UVLOOP_ACTIVE = False

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import html
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Union
from urllib.parse import urljoin, urlparse

import aiohttp
import cloudscraper
import pyromod.listen  # noqa: F401
import pytz
import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from flask import Flask
from pyrogram import filters, idle
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaVideo,
    Message,
)

from config import (
    ALBUM_SIZE,
    ALLOW_TRANSCODE,
    AVAILABLE_QUALITIES,
    BOT_TEXT,
    DEFAULT_CHANNEL_ID,
    DEFAULT_COURSE_NAME,
    DEFAULT_EXTRACTED_BY,
    DEFAULT_QUALITY,
    DEVELOPER_URL,
    DOWNLOAD_WORKERS,
    PREFETCH_SIZE,
    PREFLIGHT_TIMEOUT,
    PREMIUM_LOGS,
    SEG_CONCURRENCY,
    UPLOAD_MODE,
    UPLOAD_WORKERS,
    WELCOME_BANNER,
    parse_channel_value,
)
from Extractor import app
from Extractor.core.utils import (
    format_channel_display,
    forward_to_log,
    is_log_enabled,
)

logger = logging.getLogger("ProPlusBot")

# ============ PATHS & CONSTANTS ============
API_URL = "https://api.classplusapp.com"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WASM_PATH = os.path.join(BASE_DIR, "obfuscator_bg.wasm")
NODE_SCRIPT = os.path.join(BASE_DIR, "wasm_run.js")
WASM_URL = "https://web.classplusapp.com/obfuscator_bg.wasm"
TEMP_DIR = os.path.join(BASE_DIR, "_temp_dl")
DATA_DIR = os.path.join(BASE_DIR, "_data")
SETTINGS_FILE = os.path.join(DATA_DIR, "chat_settings.json")

shutil.rmtree(TEMP_DIR, ignore_errors=True)
os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

IST_TZ = pytz.timezone("Asia/Kolkata")
scraper = cloudscraper.create_scraper()
s = scraper
s.session_data = {}

USER_TOKENS: Dict[int, str] = {}
WASM_KEY_CACHE: Dict[str, Tuple[bytes, bytes]] = {}
PREFLIGHT_SESSIONS: Dict[int, dict] = {}
EDITING_LOCKS: set = set()


# ============ PRO+ STATE MODELS ============
@dataclass
class ChatConfig:
    quality: Optional[int] = DEFAULT_QUALITY
    upload_mode: str = UPLOAD_MODE
    channel_id: Optional[Union[int, str]] = DEFAULT_CHANNEL_ID
    channel_title: str = ""
    course_name: str = DEFAULT_COURSE_NAME
    extracted_by: str = DEFAULT_EXTRACTED_BY


@dataclass
class JobState:
    active: bool = False
    stop: bool = False
    skip: bool = False
    chat_id: int = 0
    total: int = 0
    done: int = 0
    ok: int = 0
    fail: int = 0
    forwarded: int = 0
    downloading: int = 0
    uploading: int = 0
    mode: str = UPLOAD_MODE
    quality_label: str = "720p"
    course_name: str = DEFAULT_COURSE_NAME
    extracted_by: str = DEFAULT_EXTRACTED_BY
    channel_id: Optional[Union[int, str]] = None
    channel_title: str = ""
    latest_name: str = ""
    started_at: float = 0.0
    last_edit_ts: float = 0.0

    def reset(self):
        self.active = False
        self.stop = False
        self.skip = False
        self.chat_id = 0
        self.total = 0
        self.done = 0
        self.ok = 0
        self.fail = 0
        self.forwarded = 0
        self.downloading = 0
        self.uploading = 0
        self.latest_name = ""
        self.started_at = 0.0
        self.last_edit_ts = 0.0


JOB = JobState()
CHAT_CONFIGS: Dict[int, ChatConfig] = {}


# ============ SETTINGS PERSISTENCE ============
def load_chat_configs():
    if not os.path.exists(SETTINGS_FILE):
        return
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for cid_str, data in raw.items():
            cid = int(cid_str)
            mode = data.get("upload_mode", UPLOAD_MODE)
            if mode not in ("parallel", "album"):
                mode = UPLOAD_MODE
            CHAT_CONFIGS[cid] = ChatConfig(
                quality=data.get("quality", DEFAULT_QUALITY),
                upload_mode=mode,
                channel_id=data.get("channel_id", DEFAULT_CHANNEL_ID),
                channel_title=str(data.get("channel_title", ""))[:60],
                course_name=str(data.get("course_name", DEFAULT_COURSE_NAME))[:80]
                or DEFAULT_COURSE_NAME,
                extracted_by=str(data.get("extracted_by", DEFAULT_EXTRACTED_BY))[:50]
                or DEFAULT_EXTRACTED_BY,
            )
        logger.info("Loaded settings for %d chats.", len(CHAT_CONFIGS))
    except Exception as exc:
        logger.warning("Settings load skipped: %s", exc)


def save_chat_configs():
    try:
        payload = {str(cid): asdict(cfg) for cid, cfg in CHAT_CONFIGS.items()}
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("Settings save skipped: %s", exc)


def get_cfg(chat_id: int) -> ChatConfig:
    if chat_id not in CHAT_CONFIGS:
        CHAT_CONFIGS[chat_id] = ChatConfig()
    return CHAT_CONFIGS[chat_id]


load_chat_configs()

# ============ WASM JS ============
WASM_JS = r"""const fs = require('fs');
const wasmPath = process.argv[2];
const signedUrl = process.argv[3];
const bytes = fs.readFileSync(wasmPath);
const enc = new TextEncoder(), dec = new TextDecoder('utf-8');
let X = null;
const impl = {
    __wbindgen_malloc: (size, align) => X.__wbindgen_malloc(size, align || 1),
    __wbindgen_realloc: (ptr, old, align, nw) => X.__wbindgen_realloc(ptr, old, align, nw),
    __wbindgen_free: () => {},
    __wbindgen_string_new: (ptr, len) => dec.decode(new Uint8Array(X.memory.buffer, ptr >>> 0, len)),
    __wbindgen_string_get: (retptr, val) => {
        const b = enc.encode(typeof val === 'string' ? val : '');
        const ptr = X.__wbindgen_malloc(b.length, 1);
        new Uint8Array(X.memory.buffer).set(b, ptr >>> 0);
        const i32 = new Int32Array(X.memory.buffer);
        i32[(retptr >>> 2)] = ptr >>> 0;
        i32[(retptr >>> 2) + 1] = b.length;
    },
    __wbindgen_exn_store: () => {},
    __wbindgen_throw: (ptr, len) => { throw new Error(dec.decode(new Uint8Array(X.memory.buffer, ptr >>> 0, len))); },
    __externref_table_alloc: () => X.__externref_table_alloc(),
    __externref_table_dealloc: (i) => X.__externref_table_dealloc(i),
    __wbindgen_start: () => {},
};
const wbg = new Proxy(impl, { get: (t, name) => (name in t) ? t[name] : ((...a) => 0) });
(async () => {
    try {
        const { instance } = await WebAssembly.instantiate(bytes, { wbg });
        X = instance.exports;
        if (X.__wbindgen_start) X.__wbindgen_start();
        if (X.init_wasm) { try { X.init_wasm(); } catch (e) {} }
        for (let i = 0; i < 60; i++) {
            try { if (X.is_initialized && X.is_initialized()) break; } catch (e) {}
            await new Promise(r => setTimeout(r, 50));
        }
        const result = X.deobfuscate(signedUrl, null);
        console.log(typeof result === 'string' ? result : JSON.stringify(result));
    } catch (e) {
        console.error(JSON.stringify({ error: e.message }));
        process.exit(1);
    }
})();
"""


# ============ CORE HELPERS ============
def setup_wasm() -> bool:
    if not os.path.exists(NODE_SCRIPT):
        with open(NODE_SCRIPT, "w", encoding="utf-8") as f:
            f.write(WASM_JS)
    if not os.path.exists(WASM_PATH):
        try:
            resp = requests.get(WASM_URL, timeout=60)
            if resp.status_code == 200:
                with open(WASM_PATH, "wb") as f:
                    f.write(resp.content)
                return True
        except Exception as exc:
            logger.error("WASM download failed: %s", exc)
    return os.path.exists(WASM_PATH)


setup_wasm()


def now_ist() -> str:
    return datetime.now(IST_TZ).strftime("%d-%m-%Y • %I:%M %p")


def clean_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name))
    cleaned = cleaned.strip().strip(".")
    return cleaned[:100] or "Untitled"


def safe_remove(*paths):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


async def safe_delete(msg: Optional[Message]):
    if not msg:
        return
    try:
        await msg.delete()
    except Exception:
        pass


def format_quality(q: Optional[int]) -> str:
    return "Auto (Best)" if q is None else f"{q}p"


def parse_quality_choice(raw: str) -> Tuple[bool, Optional[int]]:
    val = (raw or "").strip().lower().rstrip("p")
    if val in ("auto", "best", "max", "high"):
        return True, None
    if val.isdigit():
        num = int(val)
        if num in AVAILABLE_QUALITIES:
            return True, num
    return False, None


def render_progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "▱" * width + " 0%"
    ratio = max(0.0, min(1.0, done / total))
    filled = int(round(ratio * width))
    return f"{'▰' * filled}{'▱' * (width - filled)} {ratio * 100:.0f}%"


def format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 86400 * 7:
        return "--"
    secs = int(seconds)
    hrs, rem = divmod(secs, 3600)
    mins, sec = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m {sec:02d}s"
    return f"{sec}s"


def build_video_caption(
    title: str,
    idx: int,
    total: int,
    q_badge: str,
    course_name: str,
    extracted_by: str,
    compact: bool = False,
) -> str:
    safe_title = html.escape((title or "Video")[:80])
    safe_q = html.escape((q_badge or "Auto")[:30])
    safe_course = html.escape((course_name or DEFAULT_COURSE_NAME)[:60])
    safe_credit = html.escape((extracted_by or DEFAULT_EXTRACTED_BY)[:40])

    if compact:
        return (
            f"🎬 <b>{safe_title}</b>\n"
            f"🔢 <b>{idx}/{total}</b> • 🎚️ <b>{safe_q}</b>\n"
            f"📚 {safe_course} • ✍️ {safe_credit}"
        )

    return (
        "╭─── 🎬 <b>𝐕𝐈𝐃𝐄𝐎 𝐋𝐄𝐂𝐓𝐔𝐑𝐄</b> ───╮\n"
        f"│ ✨ <b>{safe_title}</b>\n"
        "├─────────────────────\n"
        f"│ 🔢 <b>Index:</b> <code>{idx}/{total}</code>\n"
        f"│ 🎚️ <b>Quality:</b> <code>{safe_q}</code>\n"
        f"│ 📚 <b>Course:</b> <code>{safe_course}</code>\n"
        f"│ ✍️ <b>Extracted By:</b> <b>{safe_credit}</b>\n"
        "╰─────────────────────╯"
    )


def build_pdf_caption(
    title: str, idx: int, total: int, course_name: str, extracted_by: str
) -> str:
    safe_title = html.escape((title or "Document")[:80])
    safe_course = html.escape((course_name or DEFAULT_COURSE_NAME)[:60])
    safe_credit = html.escape((extracted_by or DEFAULT_EXTRACTED_BY)[:40])
    return (
        "╭─── 📄 <b>𝐒𝐓𝐔𝐃𝐘 𝐍𝐎𝐓𝐄𝐒 (𝐏𝐃𝐅)</b> ───╮\n"
        f"│ ✨ <b>{safe_title}</b>\n"
        "├─────────────────────\n"
        f"│ 🔢 <b>Index:</b> <code>{idx}/{total}</code>\n"
        f"│ 📚 <b>Course:</b> <code>{safe_course}</code>\n"
        f"│ ✍️ <b>Extracted By:</b> <b>{safe_credit}</b>\n"
        "╰─────────────────────╯"
    )


# ============ COLORFUL PRO+ UI BUILDERS ============
def build_home_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    bot_title = html.escape(BOT_TEXT or "Classplus Pro+ Bot")
    ch_text = html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))
    return (
        f"╔══ ✨ <b>{bot_title}</b> ✨ ══╗\n"
        "   🔥 <b><i>Pro+ Turbo Extractor & Uploader</i></b>\n"
        "╚═════════════════════╝\n\n"
        "╭─── ⚙️ <b>𝐋𝐈𝐕𝐄 𝐏𝐑𝐎𝐅𝐈𝐋𝐄</b> ───╮\n"
        f"│ 📚 <b>Course:</b> <code>{html.escape(cfg.course_name[:40])}</code>\n"
        f"│ ✍️ <b>Credit:</b> <b>{html.escape(cfg.extracted_by[:30])}</b>\n"
        f"│ 📢 <b>Forward:</b> {ch_text}\n"
        f"│ 🎚️ <b>Quality:</b> <code>{format_quality(cfg.quality)}</code>\n"
        f"│ 📤 <b>Mode:</b> <code>{cfg.upload_mode.upper()}</code>\n"
        "╰─────────────────────╯\n\n"
        "╭─── ⚡ <b>𝐄𝐍𝐆𝐈𝐍𝐄 𝐏𝐎𝐖𝐄𝐑</b> ───╮\n"
        f"│ 🟢 <b>uvloop:</b> {'ON' if UVLOOP_ACTIVE else 'OFF'}\n"
        f"│ 🔵 <b>DL Workers:</b> {DOWNLOAD_WORKERS}x ({SEG_CONCURRENCY}x seg)\n"
        f"│ 🟣 <b>UL Workers:</b> {UPLOAD_WORKERS}x | Album: {ALBUM_SIZE}\n"
        "╰─────────────────────╯\n\n"
        "👇 <i>Neeche colorful buttons ya Menu button use karein!</i>"
    )


def build_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📥 Extract Course", callback_data="cmd_cp"),
                InlineKeyboardButton("🚀 Turbo Download", callback_data="cmd_dl"),
            ],
            [
                InlineKeyboardButton("⚙️ Pro+ Settings", callback_data="cmd_settings"),
                InlineKeyboardButton("🎚️ Video Quality", callback_data="cfg:quality"),
            ],
            [
                InlineKeyboardButton("📊 Live Status", callback_data="cmd_status"),
                InlineKeyboardButton("❓ Help Guide", callback_data="cmd_help"),
            ],
            [
                InlineKeyboardButton("👨‍💻 Developer", url=DEVELOPER_URL),
            ],
        ]
    )


def build_settings_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    ch_text = html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))
    return (
        "╔══ ⚙️ <b>𝐏𝐑𝐎+ 𝐂𝐎𝐍𝐓𝐑𝐎𝐋 𝐏𝐀𝐍𝐄𝐋</b> ══╗\n\n"
        f"📚 <b>Course Name:</b>\n   ╰ <code>{html.escape(cfg.course_name)}</code>\n\n"
        f"✍️ <b>Extracted By:</b>\n   ╰ <b>{html.escape(cfg.extracted_by)}</b>\n\n"
        f"📢 <b>Forward Channel:</b>\n   ╰ {ch_text}\n\n"
        f"🎚️ <b>Default Quality:</b> <code>{format_quality(cfg.quality)}</code>\n"
        f"📤 <b>Upload Mode:</b> <code>{cfg.upload_mode.upper()}</code>\n\n"
        "✨ <i>Kisi bhi button par tap karke live customize karein:</i>"
    )


def build_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    cfg = get_cfg(chat_id)
    mode_lbl = (
        f"📤 Mode: Parallel ({UPLOAD_WORKERS}x)"
        if cfg.upload_mode == "parallel"
        else f"🖼️ Mode: Album ({ALBUM_SIZE}x)"
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📚 Course Name", callback_data="cfg:course"),
                InlineKeyboardButton("✍️ Extracted By", callback_data="cfg:credit"),
            ],
            [
                InlineKeyboardButton("📢 Forward Channel", callback_data="cfg:channel"),
                InlineKeyboardButton(
                    f"🎚️ Quality: {format_quality(cfg.quality)}",
                    callback_data="cfg:quality",
                ),
            ],
            [
                InlineKeyboardButton(mode_lbl, callback_data="cfg:mode"),
            ],
            [
                InlineKeyboardButton("🔄 Reset Defaults", callback_data="cfg:reset"),
                InlineKeyboardButton("🏠 Home", callback_data="cmd_home"),
            ],
        ]
    )


def build_quality_keyboard(prefix: str, active_q: Optional[int]) -> InlineKeyboardMarkup:
    def btn(label: str, key: str, is_active: bool) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            f"🟢 {label}" if is_active else f"⚪ {label}",
            callback_data=f"{prefix}:{key}",
        )

    rows = [
        [btn(f"{q}p", str(q), active_q == q) for q in (360, 480, 720)],
        [
            btn("1080p", "1080", active_q == 1080),
            btn("1280p", "1280", active_q == 1280),
            btn("Auto", "auto", active_q is None),
        ],
    ]
    if prefix == "setq":
        rows.append(
            [InlineKeyboardButton("⬅️ Back to Settings", callback_data="cfg:back")]
        )
    return InlineKeyboardMarkup(rows)


def build_preflight_text(
    chat_id: int, vid_count: int, pdf_count: int, total: int
) -> str:
    cfg = get_cfg(chat_id)
    ch_text = html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))
    return (
        "╔══ 🚀 <b>𝐏𝐑𝐄-𝐅𝐋𝐈𝐆𝐇𝐓 𝐋𝐀𝐔𝐍𝐂𝐇</b> ══╗\n\n"
        f"🎬 <b>Videos:</b> <code>{vid_count}</code>  |  "
        f"📄 <b>PDFs:</b> <code>{pdf_count}</code>  |  "
        f"📦 <b>Total:</b> <code>{total}</code>\n"
        "─────────────────────\n"
        f"📚 <b>Course:</b> <code>{html.escape(cfg.course_name[:50])}</code>\n"
        f"✍️ <b>Extracted By:</b> <b>{html.escape(cfg.extracted_by[:35])}</b>\n"
        f"📢 <b>Forward To:</b> {ch_text}\n"
        f"🎚️ <b>Quality:</b> <code>{format_quality(cfg.quality)}</code>\n"
        f"📤 <b>Mode:</b> <code>{cfg.upload_mode.upper()}</code> "
        f"({UPLOAD_WORKERS}x UL / {DOWNLOAD_WORKERS}x DL)\n"
        "─────────────────────\n"
        "🎯 <i>Values change karein ya seedha Start tap karein!</i>"
    )


def build_preflight_keyboard(
    chat_id: int, has_videos: bool
) -> InlineKeyboardMarkup:
    cfg = get_cfg(chat_id)
    mode_lbl = (
        "📤 Parallel Mode" if cfg.upload_mode == "parallel" else "🖼️ Album Mode"
    )
    rows = []
    if has_videos:
        def qbtn(lbl: str, key: str, is_active: bool) -> InlineKeyboardButton:
            return InlineKeyboardButton(
                f"🟢 {lbl}" if is_active else lbl, callback_data=f"pf:q:{key}"
            )

        rows.append([qbtn(f"{q}p", str(q), cfg.quality == q) for q in (360, 480, 720)])
        rows.append(
            [
                qbtn("1080p", "1080", cfg.quality == 1080),
                qbtn("1280p", "1280", cfg.quality == 1280),
                qbtn("Auto", "auto", cfg.quality is None),
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton("📚 Edit Course", callback_data="pf:course"),
                InlineKeyboardButton("✍️ Edit Credit", callback_data="pf:credit"),
            ],
            [
                InlineKeyboardButton("📢 Edit Channel", callback_data="pf:channel"),
                InlineKeyboardButton(mode_lbl, callback_data="pf:mode"),
            ],
            [
                InlineKeyboardButton("🚀 Start Turbo Upload", callback_data="pf:start"),
                InlineKeyboardButton("❌ Cancel", callback_data="pf:cancel"),
            ],
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_live_controls_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🛑 Stop", callback_data="job:stop"),
                InlineKeyboardButton("⏭️ Skip Next", callback_data="job:skip"),
                InlineKeyboardButton("📊 Stats", callback_data="job:stats"),
            ]
        ]
    )


def build_progress_card() -> str:
    bar = render_progress_bar(JOB.done, JOB.total, width=10)
    elapsed = max(0.1, time.monotonic() - JOB.started_at) if JOB.started_at else 0.1
    eta_str = (
        format_eta((elapsed / JOB.done) * (JOB.total - JOB.done))
        if JOB.done > 0
        else "calculating..."
    )
    fwd_part = (
        f" | 📢 <b>Fwd:</b> <code>{JOB.forwarded}</code>" if JOB.channel_id else ""
    )
    return (
        "╔══ ⚡ <b>𝐋𝐈𝐕𝐄 𝐓𝐔𝐑𝐁𝐎 𝐏𝐈𝐏𝐄𝐋𝐈𝐍𝐄</b> ══╗\n\n"
        f"📚 <b>{html.escape(JOB.course_name[:42])}</b>\n"
        f"📊 <code>{bar}</code>  (<b>{JOB.done}/{JOB.total}</b>)\n\n"
        f"📄 <i>{html.escape(JOB.latest_name[:42] or 'Preparing...')}</i>\n"
        "─────────────────────\n"
        f"⬇️ <b>DL:</b> <code>{JOB.downloading}</code>  |  "
        f"⬆️ <b>UL:</b> <code>{JOB.uploading}</code>  |  "
        f"🎚️ <code>{html.escape(JOB.quality_label)}</code>\n"
        f"🟢 <b>OK:</b> <code>{JOB.ok}</code>  |  "
        f"🔴 <b>Fail:</b> <code>{JOB.fail}</code>{fwd_part}\n"
        f"⏱️ <b>Elapsed:</b> <code>{format_eta(elapsed)}</code>  |  "
        f"⏳ <b>ETA:</b> <code>{eta_str}</code>\n"
        f"📤 <b>Mode:</b> <code>{JOB.mode.upper()}</code>"
    )


def build_help_text() -> str:
    return (
        "╔══ ❓ <b>𝐏𝐑𝐎+ 𝐂𝐎𝐌𝐌𝐀𝐍𝐃 𝐆𝐔𝐈𝐃𝐄</b> ══╗\n\n"
        "🔹 <code>/start</code> — 🏠 Colorful Home Dashboard\n"
        "🔹 <code>/settings</code> — ⚙️ Pro+ Control Panel (Buttons)\n"
        "🔹 <code>/cp</code> — 📥 Extract Course to .txt\n"
        "🔹 <code>/dl</code> — 🚀 Pre-Flight Card & Fast Upload\n"
        "🔹 <code>/channel</code> — 📢 Forward Channel ID (`-100...` / `off`)\n"
        "🔹 <code>/course</code> — 📚 Manual Course / Batch Name\n"
        "🔹 <code>/by</code> — ✍️ Manual Extracted By Credit\n"
        "🔹 <code>/quality</code> — 🎚️ 360 / 480 / 720 / 1080 / 1280 / Auto\n"
        "🔹 <code>/mode</code> — 📤 <code>parallel</code> ya <code>album</code>\n"
        "🔹 <code>/stats</code> — 📊 Live Progress & ETA\n"
        "🔹 <code>/skip</code> — ⏭️ Skip Next Queued File\n"
        "🔹 <code>/stop</code> — 🛑 Stop Active Job\n"
        "🔹 <code>/status</code> — 💎 Server Health & Engine Info\n\n"
        "💡 <b>Pro Tip:</b> `.txt` line ke end mein <code>#Q=480</code> ya "
        "<code>#RES=1080</code> lagane se sirf usi video ki quality override hoti hai!"
    )


# ============ TELEGRAM SAFE HELPERS ============
async def safe_edit(msg: Message, text: str, reply_markup=None):
    try:
        if msg.photo or msg.video or msg.document or msg.animation:
            await msg.edit_caption(
                caption=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
        else:
            await msg.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
    except MessageNotModified:
        pass
    except FloodWait as exc:
        await asyncio.sleep(exc.value + 1)
    except Exception:
        pass


async def send_log_message(client, text: str):
    if not is_log_enabled():
        return
    try:
        await client.send_message(PREMIUM_LOGS, text, parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.warning("Log message error: %s", exc)


async def send_log_document(client, path: str, caption: str):
    if not is_log_enabled():
        return
    try:
        await client.send_document(
            PREMIUM_LOGS, path, caption=caption, parse_mode=ParseMode.HTML
        )
    except Exception as exc:
        logger.warning("Log document error: %s", exc)


async def resolve_and_verify_channel(
    client, raw_value: str
) -> Tuple[bool, Optional[Union[int, str]], str, str]:
    """Validate & resolve channel ID/@username. Returns (ok, id, title, note)."""
    parsed = parse_channel_value(raw_value)
    if parsed is None:
        return False, None, "", "❌ Valid `-100xxxxxxxxxx` channel ID ya `@username` bhejein (disable ke liye `off`)."

    try:
        chat = await client.get_chat(parsed)
        title = chat.title or chat.first_name or str(chat.id)
        note = ""
        try:
            me_member = await client.get_chat_member(chat.id, "me")
            if me_member.status not in (
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.OWNER,
            ):
                note = "⚠️ Note: Bot abhi admin nahi hai — forward ke liye bot ko channel admin bana dein."
        except Exception:
            note = "⚠️ Note: Admin permission verify nahi hui — ensure bot ko post rights mile hon."
        return True, chat.id, title[:60], note
    except FloodWait as exc:
        await asyncio.sleep(exc.value + 1)
        return await resolve_and_verify_channel(client, raw_value)
    except Exception as exc:
        return (
            False,
            None,
            "",
            f"❌ Channel access nahi mila (<code>{html.escape(str(exc)[:100])}</code>).\n"
            "Bot ko channel mein <b>Admin</b> add karein aur sahi ID bhejein!",
        )


async def copy_to_forward_channel(
    client, sent_msg: Message, source_chat_id: int, target_channel_id
) -> bool:
    if not target_channel_id or target_channel_id == source_chat_id or not sent_msg:
        return False
    for attempt in range(1, 3):
        try:
            await sent_msg.copy(target_channel_id)
            return True
        except FloodWait as exc:
            await asyncio.sleep(exc.value + 1)
        except Exception as exc:
            logger.warning("Channel copy error (attempt %d): %s", attempt, exc)
            return False
    return False


async def copy_album_to_forward_channel(
    client, sent_msgs: list, source_chat_id: int, target_channel_id
) -> int:
    if not target_channel_id or target_channel_id == source_chat_id or not sent_msgs:
        return 0
    try:
        await client.copy_media_group(
            chat_id=target_channel_id,
            from_chat_id=source_chat_id,
            message_id=sent_msgs[0].id,
        )
        return len(sent_msgs)
    except FloodWait as exc:
        await asyncio.sleep(exc.value + 1)
    except Exception as exc:
        logger.warning("Album forward fallback: %s", exc)

    copied = 0
    for msg in sent_msgs:
        if await copy_to_forward_channel(client, msg, source_chat_id, target_channel_id):
            copied += 1
    return copied


async def send_video_safe(
    client,
    chat_id: int,
    path: str,
    caption: str,
    dur: float,
    w: int,
    h_dim: int,
    thumb,
    retries: int = 3,
):
    for attempt in range(1, retries + 1):
        try:
            return await client.send_video(
                chat_id,
                path,
                caption=caption,
                duration=int(dur) if dur > 0 else 0,
                width=w if w > 0 else 1280,
                height=h_dim if h_dim > 0 else 720,
                thumb=thumb,
                supports_streaming=True,
                parse_mode=ParseMode.HTML,
            )
        except FloodWait as exc:
            await asyncio.sleep(exc.value + 1)
        except (RPCError, TimeoutError, OSError) as exc:
            logger.warning("Video upload retry %d/%d: %s", attempt, retries, exc)
            if attempt == retries:
                raise
            await asyncio.sleep(3)
    return None


async def send_document_safe(
    client, chat_id: int, path: str, caption: str, retries: int = 3
):
    for attempt in range(1, retries + 1):
        try:
            return await client.send_document(
                chat_id, path, caption=caption, parse_mode=ParseMode.HTML
            )
        except FloodWait as exc:
            await asyncio.sleep(exc.value + 1)
        except (RPCError, TimeoutError, OSError) as exc:
            logger.warning("Document upload retry %d/%d: %s", attempt, retries, exc)
            if attempt == retries:
                raise
            await asyncio.sleep(3)
    return None


async def send_media_group_safe(
    client,
    chat_id: int,
    batch: list,
    total: int,
    course_name: str,
    extracted_by: str,
    target_channel_id,
) -> Tuple[int, int, int]:
    """Send 2-10 videos as one Telegram album + optional forward. Returns (ok, fail, fwd)."""
    if not batch:
        return 0, 0, 0

    if len(batch) == 1:
        idx, entry, path, thumb, dur, w, h_dim, q_badge = batch[0]
        caption = build_video_caption(
            entry["name"], idx, total, q_badge, course_name, extracted_by
        )
        try:
            sent = await send_video_safe(
                client, chat_id, path, caption, dur, w, h_dim, thumb
            )
            fwd = 1 if await copy_to_forward_channel(client, sent, chat_id, target_channel_id) else 0
            return 1, 0, fwd
        except Exception as exc:
            logger.error("Single album fallback error (%s): %s", entry["name"], exc)
            return 0, 1, 0

    media_list = []
    for idx, entry, path, thumb, dur, w, h_dim, q_badge in batch:
        caption = build_video_caption(
            entry["name"], idx, total, q_badge, course_name, extracted_by, compact=True
        )
        media_list.append(
            InputMediaVideo(
                media=path,
                thumb=thumb,
                caption=caption,
                parse_mode=ParseMode.HTML,
                width=w if w > 0 else 1280,
                height=h_dim if h_dim > 0 else 720,
                duration=int(dur) if dur > 0 else 0,
                supports_streaming=True,
            )
        )

    for attempt in range(1, 3):
        try:
            sent_msgs = await client.send_media_group(chat_id, media=media_list)
            fwd = await copy_album_to_forward_channel(
                client, sent_msgs, chat_id, target_channel_id
            )
            return len(batch), 0, fwd
        except FloodWait as exc:
            await asyncio.sleep(exc.value + 1)
        except Exception as exc:
            logger.warning("Media group attempt %d error: %s", attempt, exc)
            if attempt == 2:
                break
            await asyncio.sleep(3)

    ok_cnt = fail_cnt = fwd_cnt = 0
    for idx, entry, path, thumb, dur, w, h_dim, q_badge in batch:
        caption = build_video_caption(
            entry["name"], idx, total, q_badge, course_name, extracted_by
        )
        try:
            sent = await send_video_safe(
                client, chat_id, path, caption, dur, w, h_dim, thumb
            )
            if await copy_to_forward_channel(client, sent, chat_id, target_channel_id):
                fwd_cnt += 1
            ok_cnt += 1
        except Exception as exc:
            logger.error("Album item retry failed (%s): %s", entry["name"], exc)
            fail_cnt += 1
    return ok_cnt, fail_cnt, fwd_cnt


# ============ HLS & VIDEO HELPERS ============
def parse_entry_tags(url_part: str):
    """Extract optional #HASH= and #Q=/#RES= tags in any order."""
    hash_val = None
    quality_override = None

    m_hash = re.search(r"#HASH=([^#\s]+)", url_part, re.I)
    if m_hash:
        hash_val = m_hash.group(1).strip()

    m_q = re.search(
        r"#(?:Q|RES)=(360|480|720|1080|1280|auto)p?(?=$|#|\s)", url_part, re.I
    )
    if m_q:
        raw_q = m_q.group(1).lower()
        quality_override = "auto" if raw_q == "auto" else int(raw_q)

    clean_url = re.sub(r"#HASH=[^#\s]+", "", url_part, flags=re.I)
    clean_url = re.sub(
        r"#(?:Q|RES)=(?:360|480|720|1080|1280|auto)p?(?=$|#|\s)",
        "",
        clean_url,
        flags=re.I,
    ).strip()
    return clean_url, hash_val, quality_override


def parse_m3u8_variants(playlist_text: str, base_url: str) -> List[dict]:
    lines = [ln.strip() for ln in playlist_text.splitlines()]
    variants = []

    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue

        uri = None
        for j in range(i + 1, len(lines)):
            cand = lines[j]
            if not cand:
                continue
            if cand.startswith("#"):
                if cand.startswith("#EXT-X-STREAM-INF"):
                    break
                continue
            uri = urljoin(base_url, cand)
            break

        if not uri:
            continue

        m_res = re.search(r"RESOLUTION=(\d+)x(\d+)", line, re.I)
        width = int(m_res.group(1)) if m_res else 0
        height = int(m_res.group(2)) if m_res else 0

        m_bw = re.search(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", line, re.I)
        bandwidth = int(m_bw.group(1)) if m_bw else 0

        if not height:
            m_hint = re.search(
                r"(?<!\d)(360|480|720|1080|1280)p?(?!\d)", urlparse(uri).path, re.I
            )
            if m_hint:
                height = int(m_hint.group(1))

        variants.append(
            {"url": uri, "width": width, "height": height, "bandwidth": bandwidth}
        )

    return variants


def select_variant_url(playlist_text: str, base_url: str, target_quality):
    variants = parse_m3u8_variants(playlist_text, base_url)
    if not variants:
        return None, "single"

    if target_quality is None:
        chosen = max(variants, key=lambda v: (v["height"], v["bandwidth"]))
        label = (
            f"{chosen['height']}p ({chosen['width']}x{chosen['height']})"
            if chosen["width"] and chosen["height"]
            else "Auto Best"
        )
        return chosen["url"], label

    exact = [v for v in variants if v["height"] == target_quality]
    if exact:
        chosen = max(exact, key=lambda v: v["bandwidth"])
        return chosen["url"], f"{target_quality}p"

    if target_quality == 1280:
        width_match = [v for v in variants if v["width"] == 1280]
        if width_match:
            chosen = max(width_match, key=lambda v: (v["height"], v["bandwidth"]))
            return chosen["url"], f"1280w→{chosen['width']}x{chosen['height']}"

    with_h = [v for v in variants if v["height"] > 0]
    lower = [v for v in with_h if v["height"] < target_quality]
    if lower:
        chosen = max(lower, key=lambda v: (v["height"], v["bandwidth"]))
        return chosen["url"], f"{target_quality}p→{chosen['height']}p"

    higher = [v for v in with_h if v["height"] > target_quality]
    if higher:
        chosen = min(higher, key=lambda v: (v["height"], -v["bandwidth"]))
        return chosen["url"], f"{target_quality}p→{chosen['height']}p"

    chosen = max(variants, key=lambda v: v["bandwidth"])
    return chosen["url"], f"{target_quality}p (fallback)"


def extract_ts_segments(media_playlist: str, base_url: str) -> List[str]:
    segs = []
    for raw in media_playlist.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if urlparse(line).path.lower().endswith(".ts"):
            segs.append(urljoin(base_url, line))
    return segs


def format_resolution_badge(
    actual_w: int, actual_h: int, target_q, hint: str = ""
) -> str:
    if actual_w > 0 and actual_h > 0:
        if target_q is None:
            return f"{actual_h}p ({actual_w}x{actual_h})"
        if target_q == actual_h or (target_q == 1280 and actual_w == 1280):
            return f"{actual_h}p ({actual_w}x{actual_h})"
        return f"{target_q}p→{actual_h}p ({actual_w}x{actual_h})"
    return hint or format_quality(target_q)


def get_video_info(path: str) -> Tuple[float, int, int]:
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or [{}]
        stream = streams[0] if streams else {}
        fmt = data.get("format") or {}
        duration = float(stream.get("duration") or fmt.get("duration") or 0)
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        return duration, width, height
    except Exception:
        return 0.0, 0, 0


def generate_thumbnail(
    video_path: str, thumb_path: str, duration: Optional[float] = None
) -> Optional[str]:
    try:
        if duration is None:
            duration, _, _ = get_video_info(video_path)
        ss = max(2, int(duration / 2)) if duration and duration > 4 else 1
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            str(ss),
            "-i",
            video_path,
            "-vframes",
            "1",
            "-q:v",
            "2",
            thumb_path,
        ]
        subprocess.run(cmd, capture_output=True, timeout=15)
        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 1000:
            return thumb_path
    except Exception:
        pass
    return None


def transcode_to_height(mp4_path: str, target_h: int) -> bool:
    tmp_path = mp4_path.replace(".mp4", f"_q{target_h}.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        mp4_path,
        "-vf",
        f"scale=-2:{target_h}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "27",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        tmp_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=600)
        if (
            res.returncode == 0
            and os.path.exists(tmp_path)
            and os.path.getsize(tmp_path) > 1024
        ):
            os.replace(tmp_path, mp4_path)
            return True
    except Exception as exc:
        logger.warning("Transcode error (%sp): %s", target_h, exc)
    finally:
        safe_remove(tmp_path)
    return False


# ============ WASM & CLASSPLUS API ============
def get_key_iv_cached(signed_url: str):
    base_url = signed_url.rsplit("/", 1)[0]
    if base_url in WASM_KEY_CACHE:
        return WASM_KEY_CACHE[base_url]
    try:
        res = subprocess.run(
            ["node", NODE_SCRIPT, WASM_PATH, signed_url],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            d = json.loads(res.stdout.strip())
            key = bytes.fromhex(d["key"])
            iv = bytes.fromhex(d.get("iv", "0" * 32))
            WASM_KEY_CACHE[base_url] = (key, iv)
            return key, iv
    except Exception as exc:
        logger.warning("WASM key extract error: %s", exc)
    return None, None


def get_signed_url(token: str, content_hash: str) -> Optional[str]:
    try:
        resp = requests.get(
            f"{API_URL}/cams/uploader/video/jw-signed-url",
            params={"contentId": content_hash},
            headers={"x-access-token": token},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json()
            return data.get("data", {}).get("url") or data.get("url")
    except Exception:
        pass
    return None


# ============ DOWNLOAD ENGINE ============
def download_pdf(url: str, path: str) -> bool:
    try:
        resp = requests.get(url, stream=True, timeout=60)
        if resp.status_code == 200:
            with open(path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            return os.path.exists(path) and os.path.getsize(path) > 1000
    except Exception as exc:
        logger.warning("PDF download error: %s", exc)
    return False


async def download_encrypted_video_fast(
    signed_url: str, key: bytes, iv: bytes, token: str, mp4_path: str, target_quality
) -> Tuple[bool, str]:
    headers = {"x-access-token": token}
    timeout = aiohttp.ClientTimeout(total=30)
    connector = aiohttp.TCPConnector(limit=SEG_CONCURRENCY, ttl_dns_cache=300)
    ts_path = mp4_path.replace(".mp4", "_t.ts")

    async with aiohttp.ClientSession(
        headers=headers, timeout=timeout, connector=connector
    ) as session:
        try:
            async with session.get(signed_url) as r:
                if r.status != 200:
                    return False, ""
                master_text = await r.text()

            base = signed_url.rsplit("/", 1)[0] + "/"
            variant_url, q_hint = select_variant_url(master_text, base, target_quality)

            if variant_url:
                async with session.get(variant_url) as r2:
                    if r2.status != 200:
                        return False, q_hint
                    media_text = await r2.text()
                vbase = variant_url.rsplit("/", 1)[0] + "/"
                segs = extract_ts_segments(media_text, vbase)
            else:
                segs = extract_ts_segments(master_text, base)

            if not segs:
                return False, q_hint

            logger.info("Segments: %d [%s] (%dx batch)", len(segs), q_hint, SEG_CONCURRENCY)
            semaphore = asyncio.Semaphore(SEG_CONCURRENCY)

            async def fetch_and_decrypt(seg_url: str) -> bytes:
                async with semaphore:
                    for _ in range(3):
                        if JOB.stop:
                            return b""
                        try:
                            async with session.get(seg_url) as resp:
                                if resp.status == 200:
                                    data = await resp.read()
                                    if key:
                                        dec = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
                                        if dec[:1] != b"\x47":
                                            try:
                                                dec = unpad(dec, 16)
                                            except Exception:
                                                pass
                                        return dec
                                    return data
                        except Exception:
                            await asyncio.sleep(1)
                    return b""

            with open(ts_path, "wb") as f:
                for i in range(0, len(segs), SEG_CONCURRENCY):
                    if JOB.stop:
                        return False, q_hint
                    batch = segs[i : i + SEG_CONCURRENCY]
                    results = await asyncio.gather(
                        *(fetch_and_decrypt(seg) for seg in batch)
                    )
                    for chunk in results:
                        if chunk:
                            f.write(chunk)
                    del results

            if JOB.stop:
                return False, q_hint

            cmd = [
                "ffmpeg",
                "-y",
                "-i",
                ts_path,
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                "-movflags",
                "+faststart",
                mp4_path,
            ]
            await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, timeout=300
            )
            ok = os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1024
            return ok, q_hint
        except Exception as exc:
            logger.error("Encrypted DL error: %s", exc)
            return False, ""
        finally:
            safe_remove(ts_path)


def download_plain_video(
    url: str, token: str, mp4_path: str, target_quality
) -> Tuple[bool, str]:
    chosen_url = url
    q_hint = format_quality(target_quality)

    req_headers = {
        "x-access-token": token,
        "Origin": "https://web.classplusapp.com",
        "Referer": "https://web.classplusapp.com/",
        "User-Agent": "Mozilla/5.0",
    }

    if ".m3u8" in urlparse(url).path.lower():
        try:
            resp = requests.get(url, headers=req_headers, timeout=15)
            if resp.status_code == 200 and "#EXT-X-STREAM-INF" in resp.text:
                base = url.rsplit("/", 1)[0] + "/"
                v_url, hint = select_variant_url(resp.text, base, target_quality)
                if v_url:
                    chosen_url = v_url
                    q_hint = hint
        except Exception:
            pass

    headers_str = (
        f"x-access-token: {token}\r\n"
        "Origin: https://web.classplusapp.com\r\n"
        "Referer: https://web.classplusapp.com/\r\n"
        "User-Agent: Mozilla/5.0"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-headers",
        headers_str,
        "-i",
        chosen_url,
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        mp4_path,
    ]
    subprocess.run(cmd, capture_output=True, timeout=600)
    ok = os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1024
    return ok, q_hint


# ============ INTERACTIVE SETTING PROMPT ============
async def prompt_chat_field(
    client, chat_id: int, field: str, panel_msg: Message, is_preflight: bool = False
):
    if chat_id in EDITING_LOCKS:
        return
    EDITING_LOCKS.add(chat_id)
    pf = PREFLIGHT_SESSIONS.get(chat_id) if is_preflight else None
    if pf:
        pf["editing"] = True

    cfg = get_cfg(chat_id)
    prompts = {
        "course": (
            "📚 <b>Send Course / Batch Name</b>\n\n"
            "Example: <code>Maths Foundation 2026</code>\n"
            "• Default ke liye: <code>reset</code>\n"
            "• Cancel ke liye: <code>/cancel</code>"
        ),
        "credit": (
            "✍️ <b>Send Extracted By Credit</b>\n\n"
            "Example: <code>@MyChannel • Legend</code>\n"
            "• Default ke liye: <code>reset</code>\n"
            "• Cancel ke liye: <code>/cancel</code>"
        ),
        "channel": (
            "📢 <b>Send Forward Channel ID or @username</b>\n\n"
            "Example: <code>-1001234567890</code> ya <code>@mychannel</code>\n"
            "• Disable karne ke liye: <code>off</code>\n"
            "• Cancel ke liye: <code>/cancel</code>\n\n"
            "<i>Bot ko channel mein Admin banana zaroori hai!</i>"
        ),
    }

    prompt_msg = None
    reply_msg = None
    notice = ""
    try:
        prompt_msg = await client.send_message(
            chat_id, prompts[field], parse_mode=ParseMode.HTML
        )
        reply_msg = await client.ask(
            chat_id, "⏳ <i>Waiting for your reply (120s)...</i>", timeout=120
        )
        val = (reply_msg.text or "").strip()

        if not val or val.lower() == "/cancel":
            notice = "🟡 Cancelled."
        elif field == "course":
            cfg.course_name = (
                DEFAULT_COURSE_NAME if val.lower() == "reset" else val[:80]
            )
            save_chat_configs()
            notice = f"🟢 Course updated: <b>{html.escape(cfg.course_name)}</b>"
        elif field == "credit":
            cfg.extracted_by = (
                DEFAULT_EXTRACTED_BY if val.lower() == "reset" else val[:50]
            )
            save_chat_configs()
            notice = f"🟢 Credit updated: <b>{html.escape(cfg.extracted_by)}</b>"
        elif field == "channel":
            if val.lower() in ("off", "none", "0", "-100", "disable", "skip"):
                cfg.channel_id = None
                cfg.channel_title = ""
                save_chat_configs()
                notice = "🟡 Forward Channel disabled."
            else:
                ok, cid, title, warn = await resolve_and_verify_channel(client, val)
                if ok:
                    cfg.channel_id = cid
                    cfg.channel_title = title
                    save_chat_configs()
                    notice = (
                        f"🟢 Channel set: <b>{html.escape(title)}</b> "
                        f"(<code>{cid}</code>)"
                        + (f"\n{warn}" if warn else "")
                    )
                else:
                    notice = warn
    except asyncio.TimeoutError:
        notice = "⏱ Timeout — koi change nahi hua."
    except Exception as exc:
        notice = f"🔴 Error: {html.escape(str(exc)[:120])}"
    finally:
        await safe_delete(prompt_msg)
        await safe_delete(reply_msg)
        EDITING_LOCKS.discard(chat_id)
        if pf:
            pf["editing"] = False

    if is_preflight and pf:
        vid_c, pdf_c, tot = pf["meta"]
        await safe_edit(
            panel_msg,
            build_preflight_text(chat_id, vid_c, pdf_c, tot)
            + (f"\n\n{notice}" if notice else ""),
            reply_markup=build_preflight_keyboard(chat_id, vid_c > 0),
        )
    else:
        await safe_edit(
            panel_msg,
            build_settings_text(chat_id) + (f"\n\n{notice}" if notice else ""),
            reply_markup=build_settings_keyboard(chat_id),
        )


# ============ COMMAND HANDLERS ============
@app.on_message(filters.command("start"))
async def start_cmd(client, message: Message):
    await message.reply_photo(
        photo=WELCOME_BANNER,
        caption=build_home_text(message.chat.id),
        reply_markup=build_home_keyboard(),
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command(["settings", "panel", "config"]))
async def settings_cmd(client, message: Message):
    await message.reply_text(
        build_settings_text(message.chat.id),
        reply_markup=build_settings_keyboard(message.chat.id),
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command(["channel", "fwd"]))
async def channel_cmd(client, message: Message):
    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    parts = (message.text or "").strip().split(maxsplit=1)

    if len(parts) < 2:
        ch_disp = html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))
        await message.reply_text(
            "╭─── 📢 <b>𝐅𝐎𝐑𝐖𝐀𝐑𝐃 𝐂𝐇𝐀𝐍𝐍𝐄𝐋</b> ───╮\n"
            f"│ Current: {ch_disp}\n"
            "╰─────────────────────╯\n\n"
            "• Set karein: <code>/channel -1001234567890</code>\n"
            "• Username se: <code>/channel @mychannel</code>\n"
            "• Disable karein: <code>/channel off</code>",
            reply_markup=build_settings_keyboard(chat_id),
            parse_mode=ParseMode.HTML,
        )
        return

    raw = parts[1].strip()
    if raw.lower() in ("off", "none", "0", "-100", "disable", "skip"):
        cfg.channel_id = None
        cfg.channel_title = ""
        save_chat_configs()
        await message.reply_text(
            "🟡 <b>Forward Channel disabled!</b> Ab files sirf current chat mein aayengi.",
            parse_mode=ParseMode.HTML,
        )
        return

    ok, cid, title, warn = await resolve_and_verify_channel(client, raw)
    if not ok:
        await message.reply_text(warn, parse_mode=ParseMode.HTML)
        return

    cfg.channel_id = cid
    cfg.channel_title = title
    save_chat_configs()
    await message.reply_text(
        f"🟢 <b>Forward Channel Saved!</b>\n\n"
        f"📢 Title: <b>{html.escape(title)}</b>\n"
        f"🆔 ID: <code>{cid}</code>"
        + (f"\n\n{warn}" if warn else ""),
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command(["course", "batch"]))
async def course_cmd(client, message: Message):
    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    parts = (message.text or "").strip().split(maxsplit=1)

    if len(parts) < 2:
        await message.reply_text(
            f"📚 <b>Current Course Name:</b> <code>{html.escape(cfg.course_name)}</code>\n\n"
            "• Set karein: <code>/course Maths Pro Batch 2026</code>\n"
            "• Reset karein: <code>/course reset</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    val = parts[1].strip()
    cfg.course_name = DEFAULT_COURSE_NAME if val.lower() == "reset" else val[:80]
    save_chat_configs()
    await message.reply_text(
        f"🟢 <b>Course Name Updated!</b>\n📚 <code>{html.escape(cfg.course_name)}</code>",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command(["by", "credit", "extractedby"]))
async def credit_cmd(client, message: Message):
    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    parts = (message.text or "").strip().split(maxsplit=1)

    if len(parts) < 2:
        await message.reply_text(
            f"✍️ <b>Current Extracted By:</b> <b>{html.escape(cfg.extracted_by)}</b>\n\n"
            "• Set karein: <code>/by @MyBrand ❤️</code>\n"
            "• Reset karein: <code>/by reset</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    val = parts[1].strip()
    cfg.extracted_by = DEFAULT_EXTRACTED_BY if val.lower() == "reset" else val[:50]
    save_chat_configs()
    await message.reply_text(
        f"🟢 <b>Extracted By Updated!</b>\n✍️ <b>{html.escape(cfg.extracted_by)}</b>",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command(["quality", "res"]))
async def quality_cmd(client, message: Message):
    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    parts = (message.text or "").strip().split(maxsplit=1)

    if len(parts) < 2:
        await message.reply_text(
            f"🎚️ <b>Manual Video Quality Selector</b>\n\n"
            f"🟢 Active: <b>{format_quality(cfg.quality)}</b>\n"
            "Options: <code>360</code>, <code>480</code>, <code>720</code>, "
            "<code>1080</code>, <code>1280</code>, <code>auto</code>",
            reply_markup=build_quality_keyboard("setq", cfg.quality),
            parse_mode=ParseMode.HTML,
        )
        return

    valid, q_val = parse_quality_choice(parts[1])
    if not valid:
        await message.reply_text(
            "🔴 Sirf <code>360</code>, <code>480</code>, <code>720</code>, "
            "<code>1080</code>, <code>1280</code>, ya <code>auto</code> use karein.",
            parse_mode=ParseMode.HTML,
        )
        return

    cfg.quality = q_val
    save_chat_configs()
    await message.reply_text(
        f"🟢 Video quality set to: <b>{format_quality(q_val)}</b>",
        reply_markup=build_quality_keyboard("setq", q_val),
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("mode"))
async def mode_cmd(client, message: Message):
    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    parts = (message.text or "").strip().split(maxsplit=1)

    if len(parts) < 2:
        await message.reply_text(
            f"📤 <b>Current Upload Mode:</b> <code>{cfg.upload_mode.upper()}</code>\n\n"
            f"• <code>/mode parallel</code> — {UPLOAD_WORKERS} videos ek saath parallel (fastest)\n"
            f"• <code>/mode album</code> — {ALBUM_SIZE} videos ek hi album message mein",
            parse_mode=ParseMode.HTML,
        )
        return

    choice = parts[1].strip().lower()
    if choice not in ("parallel", "album"):
        await message.reply_text(
            "🔴 Sirf <code>parallel</code> ya <code>album</code> use karein.",
            parse_mode=ParseMode.HTML,
        )
        return

    cfg.upload_mode = choice
    save_chat_configs()
    await message.reply_text(
        f"🟢 Upload mode updated to: <b>{choice.upper()}</b>",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("help"))
async def help_cmd(client, message: Message):
    await message.reply_text(
        build_help_text(),
        reply_markup=build_home_keyboard(),
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("status"))
async def status_cmd(client, message: Message):
    cfg = get_cfg(message.chat.id)
    await message.reply_text(
        "╔══ 💎 <b>𝐒𝐄𝐑𝐕𝐄𝐑 & 𝐄𝐍𝐆𝐈𝐍𝐄 𝐒𝐓𝐀𝐓𝐔𝐒</b> ══╗\n\n"
        f"🕐 <b>IST Time:</b> <code>{now_ist()}</code>\n"
        f"⚡ <b>uvloop:</b> {'🟢 ON' if UVLOOP_ACTIVE else '🔴 OFF'}\n"
        f"🔐 <b>WASM Module:</b> {'🟢 Ready' if os.path.exists(WASM_PATH) else '🔴 Missing'}\n"
        f"🔁 <b>Transcode:</b> {'🟢 ON' if ALLOW_TRANSCODE else '🟡 OFF (Fast Copy)'}\n"
        f"⬇️ <b>DL Workers:</b> <code>{DOWNLOAD_WORKERS}x</code> ({SEG_CONCURRENCY}x seg)\n"
        f"⬆️ <b>UL Workers:</b> <code>{UPLOAD_WORKERS}x</code> | Album: <code>{ALBUM_SIZE}</code>\n"
        f"📢 <b>Forward:</b> {html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))}\n"
        f"🏃 <b>Active Job:</b> {'🟢 YES' if JOB.active else '⚪ IDLE'}",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("stop"))
async def stop_cmd(client, message: Message):
    if not JOB.active:
        await message.reply_text("⚪ Koi active job nahi chal rahi.")
        return
    JOB.stop = True
    await message.reply_text(
        "🛑 <b>Stopping active pipeline...</b> Current step ke baad ruk jaayega.",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("skip"))
async def skip_cmd(client, message: Message):
    if not JOB.active:
        await message.reply_text("⚪ Koi active job nahi chal rahi.")
        return
    JOB.skip = True
    await message.reply_text(
        "⏭️ <b>Next queued file skip ki jaayegi!</b>", parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command("stats"))
async def stats_cmd(client, message: Message):
    if not JOB.active or JOB.total == 0:
        await message.reply_text(
            "📊 <b>No active download job right now.</b>", parse_mode=ParseMode.HTML
        )
        return
    await message.reply_text(
        build_progress_card(),
        reply_markup=build_live_controls_keyboard(),
        parse_mode=ParseMode.HTML,
    )


# ============ UNIFIED CALLBACK ROUTER ============
@app.on_callback_query()
async def callback_handler(client, query: CallbackQuery):
    data = query.data or ""
    if not query.message:
        await query.answer()
        return

    chat_id = query.message.chat.id
    cfg = get_cfg(chat_id)

    # Live job buttons
    if data.startswith("job:"):
        action = data.split(":", 1)[1]
        if not JOB.active:
            await query.answer("⚪ Koi active job nahi hai!", show_alert=True)
            return
        if action == "stop":
            JOB.stop = True
            await query.answer("🛑 Stopping pipeline...", show_alert=True)
        elif action == "skip":
            JOB.skip = True
            await query.answer("⏭️ Next queued file skip hogi!", show_alert=True)
        elif action == "stats":
            elapsed = max(0.1, time.monotonic() - JOB.started_at)
            eta = format_eta((elapsed / JOB.done) * (JOB.total - JOB.done)) if JOB.done else "--"
            await query.answer(
                f"Done: {JOB.done}/{JOB.total} | OK: {JOB.ok} | Fail: {JOB.fail} | "
                f"Fwd: {JOB.forwarded} | ETA: {eta}",
                show_alert=True,
            )
        return

    # Quality selection (Settings / Standalone)
    if data.startswith("setq:"):
        _, raw_q = data.split(":", 1)
        valid, q_val = parse_quality_choice(raw_q)
        if not valid:
            await query.answer("🔴 Invalid quality!", show_alert=True)
            return
        cfg.quality = q_val
        save_chat_configs()
        label = format_quality(q_val)
        await query.answer(f"🟢 Quality saved: {label}")
        await safe_edit(
            query.message,
            f"🎚️ <b>Default Video Quality</b>\n\n"
            f"🟢 Active: <b>{label}</b>\n"
            "<i>1280p exact 1280 height match karta hai; na mile toh 1280x720 HD ya nearest quality choose hoti hai.</i>",
            reply_markup=build_quality_keyboard("setq", q_val),
        )
        return

    # Pre-Flight Launch Card callbacks
    if data.startswith("pf:"):
        pf = PREFLIGHT_SESSIONS.get(chat_id)
        if not pf or pf["msg_id"] != query.message.id:
            await query.answer("⏱ Ye launch card expire ho chuka hai.", show_alert=True)
            return
        if pf.get("editing") and data not in ("pf:cancel",):
            await query.answer("⏳ Pehle active input finish ya /cancel karein!", show_alert=True)
            return

        parts = data.split(":")
        sub = parts[1]
        vid_c, pdf_c, tot = pf["meta"]

        if sub == "q" and len(parts) == 3:
            valid, q_val = parse_quality_choice(parts[2])
            if valid:
                cfg.quality = q_val
                save_chat_configs()
                await query.answer(f"🎚️ Quality: {format_quality(q_val)}")
                await safe_edit(
                    query.message,
                    build_preflight_text(chat_id, vid_c, pdf_c, tot),
                    reply_markup=build_preflight_keyboard(chat_id, vid_c > 0),
                )
            return

        if sub == "mode":
            cfg.upload_mode = "album" if cfg.upload_mode == "parallel" else "parallel"
            save_chat_configs()
            await query.answer(f"📤 Mode: {cfg.upload_mode.upper()}")
            await safe_edit(
                query.message,
                build_preflight_text(chat_id, vid_c, pdf_c, tot),
                reply_markup=build_preflight_keyboard(chat_id, vid_c > 0),
            )
            return

        if sub in ("course", "credit", "channel"):
            await query.answer()
            await prompt_chat_field(
                client, chat_id, sub, query.message, is_preflight=True
            )
            return

        if sub == "start":
            pf["action"] = "start"
            pf["event"].set()
            await query.answer("🚀 Launching Turbo Pipeline!")
            return

        if sub == "cancel":
            pf["action"] = "cancel"
            pf["event"].set()
            await query.answer("❌ Cancelled")
            return
        return

    # Pro+ Settings callbacks
    if data.startswith("cfg:"):
        sub = data.split(":", 1)[1]
        if sub == "quality":
            await query.answer()
            await safe_edit(
                query.message,
                f"🎚️ <b>Select Default Video Quality</b>\n\n"
                f"🟢 Active: <b>{format_quality(cfg.quality)}</b>",
                reply_markup=build_quality_keyboard("setq", cfg.quality),
            )
            return
        if sub == "mode":
            cfg.upload_mode = "album" if cfg.upload_mode == "parallel" else "parallel"
            save_chat_configs()
            await query.answer(f"📤 Mode: {cfg.upload_mode.upper()}")
            await safe_edit(
                query.message,
                build_settings_text(chat_id),
                reply_markup=build_settings_keyboard(chat_id),
            )
            return
        if sub in ("course", "credit", "channel"):
            await query.answer()
            await prompt_chat_field(
                client, chat_id, sub, query.message, is_preflight=False
            )
            return
        if sub == "reset":
            CHAT_CONFIGS[chat_id] = ChatConfig()
            save_chat_configs()
            await query.answer("🔄 Defaults restored!")
            await safe_edit(
                query.message,
                build_settings_text(chat_id),
                reply_markup=build_settings_keyboard(chat_id),
            )
            return
        if sub == "back":
            await query.answer()
            await safe_edit(
                query.message,
                build_settings_text(chat_id),
                reply_markup=build_settings_keyboard(chat_id),
            )
            return

    # Top-level Navigation buttons
    await query.answer()
    if data == "cmd_home":
        await safe_edit(
            query.message, build_home_text(chat_id), reply_markup=build_home_keyboard()
        )
    elif data == "cmd_settings":
        await safe_edit(
            query.message,
            build_settings_text(chat_id),
            reply_markup=build_settings_keyboard(chat_id),
        )
    elif data == "cmd_cp":
        await safe_edit(
            query.message,
            "📥 <b>Classplus Extractor</b>\n\nCourse extract karne ke liye <code>/cp</code> bhejein!",
            reply_markup=build_home_keyboard(),
        )
    elif data == "cmd_dl":
        await safe_edit(
            query.message,
            "🚀 <b>Turbo Downloader</b>\n\nDownload + Fast Upload launch karne ke liye <code>/dl</code> bhejein!",
            reply_markup=build_home_keyboard(),
        )
    elif data == "cmd_help":
        await safe_edit(
            query.message, build_help_text(), reply_markup=build_home_keyboard()
        )
    elif data == "cmd_status":
        await safe_edit(
            query.message,
            "╔══ 💎 <b>𝐋𝐈𝐕𝐄 𝐁𝐎𝐓 𝐒𝐓𝐀𝐓𝐔𝐒</b> ══╗\n\n"
            f"🕐 <code>{now_ist()}</code>\n"
            f"⚡ <b>uvloop:</b> {'🟢 ON' if UVLOOP_ACTIVE else '🔴 OFF'}\n"
            f"🎚️ <b>Quality:</b> <code>{format_quality(cfg.quality)}</code>\n"
            f"📤 <b>Mode:</b> <code>{cfg.upload_mode.upper()}</code>\n"
            f"📢 <b>Forward:</b> {html.escape(format_channel_display(cfg.channel_id, cfg.channel_title))}\n"
            f"🔐 <b>WASM:</b> {'🟢 Ready' if os.path.exists(WASM_PATH) else '🔴 Missing'}\n"
            f"🏃 <b>Job:</b> {'🟢 Running' if JOB.active else '⚪ Idle'}",
            reply_markup=build_home_keyboard(),
        )


# ============ EXTRACTOR (/cp) ============
@app.on_message(filters.command("cp"))
async def cp_cmd(client, message: Message):
    chat_id = message.chat.id
    await message.reply_text(
        "╔══ 📥 <b>𝐂𝐋𝐀𝐒𝐒𝐏𝐋𝐔𝐒 𝐄𝐗𝐓𝐑𝐀𝐂𝐓𝐎𝐑</b> ══╗\n\n"
        "Login details bhejein:\n"
        "• <b>Mobile:</b> <code>ORG_CODE*MOBILE</code>\n"
        "• <b>Token:</b> Token seedha paste karein\n\n"
        "Example: <code>mvxiz*9876543210</code>",
        parse_mode=ParseMode.HTML,
    )
    try:
        details = await client.ask(
            chat_id, "⏳ <i>Waiting for login details...</i>", timeout=300
        )
    except asyncio.TimeoutError:
        await message.reply_text("⏱ Timeout! Dubara <code>/cp</code> bhejein.")
        return

    await forward_to_log(details, "Classplus Extractor")
    if not details.text:
        await message.reply_text("🔴 Text mein ORG_CODE*MOBILE ya token bhejein!")
        return

    user_input = details.text.strip()
    token = None
    org_name = "Classplus"

    if "*" in user_input:
        try:
            org_code, mobile = (p.strip() for p in user_input.split("*", 1))
            dev_id = str(uuid.uuid4()).replace("-", "")
            h = {
                "Accept": "application/json, text/plain, */*",
                "region": "IN",
                "accept-language": "en",
                "Content-Type": "application/json;charset=utf-8",
                "Api-Version": "51",
                "device-id": dev_id,
            }
            status_msg = await message.reply_text(
                f"🔍 Fetching org: <code>{html.escape(org_code)}</code>...",
                parse_mode=ParseMode.HTML,
            )
            org_r = await asyncio.to_thread(
                scraper.get, f"{API_URL}/v2/orgs/{org_code}", headers=h, timeout=15
            )
            if org_r.status_code != 200:
                await safe_edit(status_msg, "🔴 Invalid org code!")
                return
            org_d = org_r.json().get("data", {})
            org_id = org_d.get("orgId")
            org_name = org_d.get("orgName", org_code)
            if not org_id:
                await safe_edit(status_msg, "🔴 Org not found!")
                return
            await safe_edit(
                status_msg,
                f"🟢 Org: <b>{html.escape(org_name)}</b>\n📱 Sending OTP to +91 {html.escape(mobile)}...",
            )
            otp_r = await asyncio.to_thread(
                scraper.post,
                f"{API_URL}/v2/otp/generate",
                json={
                    "countryExt": "91",
                    "orgCode": org_name,
                    "viaSms": "1",
                    "mobile": mobile,
                    "orgId": org_id,
                    "otpCount": 0,
                },
                headers=h,
                timeout=15,
            )
            if otp_r.status_code != 200:
                await safe_edit(status_msg, "🔴 OTP send failed!")
                return
            otp_msg = await client.ask(chat_id, "📱 Enter OTP received:", timeout=300)
            otp = (otp_msg.text or "").strip()
            if not otp.isdigit():
                await message.reply_text("🔴 Invalid OTP!")
                return
            await safe_edit(status_msg, "🔐 Verifying OTP...")
            fp = str(uuid.uuid4()).replace("-", "")
            session_id = otp_r.json()["data"]["sessionId"]
            v_r = await asyncio.to_thread(
                scraper.post,
                f"{API_URL}/v2/users/verify",
                json={
                    "otp": otp,
                    "countryExt": "91",
                    "sessionId": session_id,
                    "orgId": org_id,
                    "fingerprintId": fp,
                    "mobile": mobile,
                },
                headers=h,
                timeout=15,
            )
            if v_r.status_code == 200 and v_r.json().get("status") == "success":
                token = v_r.json()["data"]["token"]
            elif v_r.status_code in (201, 409):
                reg_r = await asyncio.to_thread(
                    scraper.post,
                    f"{API_URL}/v2/users/register",
                    json={
                        "contact": {
                            "email": f"{uuid.uuid4().hex[:8]}@gmail.com",
                            "countryExt": "91",
                            "mobile": mobile,
                        },
                        "fingerprintId": fp,
                        "name": "User",
                        "orgId": org_id,
                        "orgName": org_name,
                        "otp": otp,
                        "sessionId": session_id,
                        "type": 1,
                        "viaEmail": 0,
                        "viaSms": 1,
                    },
                    headers=h,
                    timeout=15,
                )
                if reg_r.status_code == 200:
                    token = reg_r.json().get("data", {}).get("token")
            if not token:
                await safe_edit(status_msg, "🔴 Login failed!")
                return
            await safe_edit(status_msg, "🟢 <b>Login Successful!</b>")
            await message.reply_text(
                f"🔑 <b>Access Token:</b>\n<code>{html.escape(token)}</code>",
                parse_mode=ParseMode.HTML,
            )
            await send_log_message(
                client,
                f"🟢 New Login\nOrg: <b>{html.escape(org_name)}</b>\n<code>{html.escape(token)}</code>",
            )
        except Exception as exc:
            await message.reply_text(f"🔴 Error: <code>{html.escape(str(exc)[:200])}</code>")
            return
    elif len(user_input) > 20:
        token = user_input
        await send_log_message(
            client, f"🔑 Token Login\n<code>{html.escape(token[:50])}...</code>"
        )
    else:
        await message.reply_text("🔴 Invalid input!")
        return

    USER_TOKENS[chat_id] = token

    await message.reply_text("📚 Fetching your courses...")
    h = {
        "x-access-token": token,
        "user-agent": "Mobile-Android",
        "app-version": "1.4.65.3",
        "api-version": "29",
        "device-id": "39F093FF35F201D9",
    }
    r = await asyncio.to_thread(
        scraper.get, f"{API_URL}/v2/courses?tabCategoryId=1", headers=h, timeout=15
    )
    if r.status_code != 200:
        await message.reply_text("🔴 Failed to fetch courses!")
        return
    courses = r.json().get("data", {}).get("courses", [])
    if not courses:
        await message.reply_text("🔴 No courses found!")
        return

    text = "╔══ 📚 <b>𝐘𝐎𝐔𝐑 𝐂𝐎𝐔𝐑𝐒𝐄𝐒</b> ══╗\n\n"
    for i, c in enumerate(courses, 1):
        line = f"<b>{i}.</b> <code>{html.escape(c.get('name', 'Unknown'))}</code>\n"
        if len(text) + len(line) > 3800:
            text += f"\n...aur {len(courses) - i + 1} courses"
            break
        text += line
    text += f"\n📦 <b>Total:</b> {len(courses)} courses"
    await message.reply_text(text, parse_mode=ParseMode.HTML)

    try:
        sel = await client.ask(chat_id, "👆 Send course number:", timeout=180)
    except asyncio.TimeoutError:
        await message.reply_text("⏱ Timeout!")
        return

    sel_txt = (sel.text or "").strip()
    if not sel_txt.isdigit():
        await message.reply_text("🔴 Invalid number!")
        return
    idx = int(sel_txt) - 1
    if idx < 0 or idx >= len(courses):
        await message.reply_text("🔴 Course number out of range!")
        return

    course = courses[idx]
    course_id = course["id"]
    course_name = course.get("name", "Unknown")

    # Auto-save extracted course name to chat profile
    cfg = get_cfg(chat_id)
    cfg.course_name = course_name[:80]
    save_chat_configs()

    await message.reply_text(
        f"🔄 Extracting: <b>{html.escape(course_name)}</b>\n⏳ Please wait...",
        parse_mode=ParseMode.HTML,
    )

    txt_path = None
    try:
        items = await crawl_course(h, course_id)
        txt_content = format_items(items)
        safe_fname = clean_name(course_name)
        txt_path = os.path.join(TEMP_DIR, f"{safe_fname}_{uuid.uuid4().hex[:4]}.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(txt_content)
        vid_count = sum(1 for it in items if it["type"] == "video")
        pdf_count = sum(1 for it in items if it["type"] == "pdf")
        me = await client.get_me()
        caption = (
            "╔══ 🎓 <b>𝐂𝐎𝐔𝐑𝐒𝐄 𝐄𝐗𝐓𝐑𝐀𝐂𝐓𝐄𝐃</b> ══╗\n\n"
            f"📱 <b>App:</b> <code>{html.escape(org_name)}</code>\n"
            f"📚 <b>Course:</b> <code>{html.escape(course_name)}</code>\n"
            f"✍️ <b>Extracted By:</b> <b>{html.escape(cfg.extracted_by)}</b>\n"
            f"📅 <b>Date:</b> <code>{now_ist()}</code>\n\n"
            f"📊 <b>Stats:</b> Total: <code>{len(items)}</code> | "
            f"🎬 <code>{vid_count}</code> | 📄 <code>{pdf_count}</code>\n"
            f"🤖 @{me.username}"
        )
        await client.send_document(
            chat_id, txt_path, caption=caption, parse_mode=ParseMode.HTML
        )
        await send_log_document(client, txt_path, caption)
        await message.reply_text(
            f"🟢 Extracted <b>{len(items)}</b> items!\n"
            f"🚀 Ab <code>/dl</code> bhejein (Pre-Flight Launch Card ke saath)!",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await message.reply_text(f"🔴 Error: <code>{html.escape(str(exc)[:200])}</code>")
    finally:
        safe_remove(txt_path)


async def crawl_course(headers, course_id, folder_id=0, path=""):
    items = []
    try:
        r = await asyncio.to_thread(
            scraper.get,
            f"{API_URL}/v2/course/content/get",
            params={"courseId": course_id, "folderId": folder_id},
            headers=headers,
            timeout=15,
        )
        data = r.json().get("data", {}).get("courseContent", [])
        for item in data:
            ct = str(item.get("contentType"))
            name = item.get("name", "Untitled")
            url = item.get("url", "")
            ch = item.get("contentHashId", "")
            cur_path = f"{path}/{name}" if path else name
            if ct == "1":
                sub = await crawl_course(headers, course_id, item.get("id"), cur_path)
                items.extend(sub)
            elif ct in ("2", "3") and url:
                icon = "🎬" if not url.lower().endswith(".pdf") else "📄"
                typ = "video" if icon == "🎬" else "pdf"
                items.append(
                    {
                        "path": cur_path,
                        "name": name,
                        "url": url,
                        "type": typ,
                        "icon": icon,
                        "hash": ch,
                    }
                )
    except Exception:
        pass
    return items


def format_items(items):
    lines = []
    for it in items:
        hash_part = (
            f"#HASH={it['hash']}" if it["hash"] and it["type"] == "video" else ""
        )
        lines.append(f"{it['icon']} {it['name']}: {it['url']}{hash_part}")
    return "\n".join(lines)


# ============ PRE-FLIGHT LAUNCH CARD ============
async def run_preflight_card(
    message: Message, vid_count: int, pdf_count: int, total: int
) -> bool:
    chat_id = message.chat.id
    ev = asyncio.Event()
    card = await message.reply_text(
        build_preflight_text(chat_id, vid_count, pdf_count, total),
        reply_markup=build_preflight_keyboard(chat_id, vid_count > 0),
        parse_mode=ParseMode.HTML,
    )
    session = {
        "event": ev,
        "action": None,
        "msg_id": card.id,
        "editing": False,
        "meta": (vid_count, pdf_count, total),
    }
    PREFLIGHT_SESSIONS[chat_id] = session

    try:
        while True:
            try:
                await asyncio.wait_for(ev.wait(), timeout=PREFLIGHT_TIMEOUT)
                break
            except asyncio.TimeoutError:
                if session.get("editing"):
                    continue
                session["action"] = "start"
                break

        if session["action"] == "cancel":
            await safe_edit(card, "❌ <b>Launch Cancelled.</b>")
            return False

        cfg = get_cfg(chat_id)
        await safe_edit(
            card,
            f"🚀 <b>Launching Turbo Upload!</b>\n"
            f"📚 <code>{html.escape(cfg.course_name)}</code> • "
            f"🎚️ <code>{format_quality(cfg.quality)}</code> • "
            f"📤 <code>{cfg.upload_mode.upper()}</code>",
        )
        return True
    finally:
        PREFLIGHT_SESSIONS.pop(chat_id, None)


# ============ DOWNLOADER (/dl) - PRO+ TURBO PIPELINE ============
@app.on_message(filters.command("dl"))
async def dl_cmd(client, message: Message):
    if JOB.active:
        await message.reply_text(
            "⏳ <b>Ek Turbo job pehle se chal rahi hai!</b>\n"
            "Live status ke liye <code>/stats</code> ya rokne ke liye <code>/stop</code> bhejein.",
            reply_markup=build_live_controls_keyboard(),
            parse_mode=ParseMode.HTML,
        )
        return

    if not setup_wasm():
        await message.reply_text("🔴 WASM setup failed.")
        return

    chat_id = message.chat.id
    token = USER_TOKENS.get(chat_id)
    if not token:
        try:
            token_msg = await client.ask(
                chat_id, "🔑 <b>Send CLASSPLUS_TOKEN:</b>", timeout=300
            )
            token = (token_msg.text or "").strip()
        except asyncio.TimeoutError:
            await message.reply_text("⏱ Timeout!")
            return
        if not token:
            await message.reply_text("🔴 Token required!")
            return
        USER_TOKENS[chat_id] = token

    await message.reply_text(
        "📂 <b>Apni <code>.txt</code> course file bhejein</b>\n\n"
        "<i>Next step mein colorful Pre-Flight Launch Card open hoga jahan aap "
        "Course Name, Extracted By, Forward Channel, Quality & Mode set kar sakte hain!</i>",
        parse_mode=ParseMode.HTML,
    )
    try:
        doc = await client.ask(
            chat_id, "⏳ <i>Waiting for .txt file...</i>", timeout=300
        )
    except asyncio.TimeoutError:
        await message.reply_text("⏱ Timeout!")
        return

    if not doc.document or not (doc.document.file_name or "").lower().endswith(".txt"):
        await message.reply_text("🔴 Valid <code>.txt</code> file bhejo!")
        return

    txt_path = await doc.download()
    try:
        with open(txt_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    finally:
        safe_remove(txt_path)

    entries = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("📁") or line.startswith("="):
            continue
        if line.startswith("🎬") or line.startswith("📄"):
            icon = line[0]
            rest = line[1:].strip()
            if ": " in rest:
                name, url_part = rest.split(": ", 1)
                name = clean_name(name)
                clean_url, hash_val, q_override = parse_entry_tags(url_part)
                if clean_url.startswith("http"):
                    entries.append(
                        {
                            "icon": icon,
                            "name": name,
                            "url": clean_url,
                            "hash": hash_val,
                            "quality": q_override,
                        }
                    )

    if not entries:
        await message.reply_text("🔴 Is .txt file mein koi valid URL nahi mila!")
        return

    JOB.active = True
    JOB.stop = False
    JOB.skip = False
    JOB.chat_id = chat_id

    try:
        total = len(entries)
        vid_count = sum(1 for e in entries if e["icon"] == "🎬")
        pdf_count = sum(1 for e in entries if e["icon"] == "📄")

        # Interactive Pro+ Pre-Flight Launch Card
        confirmed = await run_preflight_card(message, vid_count, pdf_count, total)
        if not confirmed:
            return

        # Lock snapshot of config for this job
        cfg = get_cfg(chat_id)
        chosen_quality = cfg.quality
        mode = cfg.upload_mode
        course_name = cfg.course_name
        extracted_by = cfg.extracted_by
        target_channel_id = cfg.channel_id
        target_channel_title = cfg.channel_title

        effective_ul_workers = 1 if mode == "album" else UPLOAD_WORKERS
        ul_queue_size = (
            max(PREFETCH_SIZE, ALBUM_SIZE) if mode == "album" else PREFETCH_SIZE
        )

        JOB.total = total
        JOB.done = 0
        JOB.ok = 0
        JOB.fail = 0
        JOB.forwarded = 0
        JOB.downloading = 0
        JOB.uploading = 0
        JOB.mode = mode
        JOB.quality_label = format_quality(chosen_quality)
        JOB.course_name = course_name
        JOB.extracted_by = extracted_by
        JOB.channel_id = target_channel_id
        JOB.channel_title = target_channel_title
        JOB.latest_name = "Starting workers..."
        JOB.started_at = time.monotonic()
        JOB.last_edit_ts = 0.0

        status_msg = await message.reply_text(
            build_progress_card(),
            reply_markup=build_live_controls_keyboard(),
            parse_mode=ParseMode.HTML,
        )

        dl_queue: asyncio.Queue = asyncio.Queue()
        for idx, entry in enumerate(entries, 1):
            dl_queue.put_nowait((idx, entry))
        for _ in range(DOWNLOAD_WORKERS):
            dl_queue.put_nowait(None)

        ul_queue: asyncio.Queue = asyncio.Queue(maxsize=ul_queue_size)

        async def maybe_update_status(cur_name: str, force: bool = False):
            JOB.latest_name = cur_name
            now_ts = time.monotonic()
            if force or JOB.done == JOB.total or (now_ts - JOB.last_edit_ts >= 4.0):
                JOB.last_edit_ts = now_ts
                await safe_edit(
                    status_msg,
                    build_progress_card(),
                    reply_markup=build_live_controls_keyboard(),
                )

        async def download_worker():
            while True:
                job = await dl_queue.get()
                if job is None:
                    break
                if JOB.stop:
                    continue

                idx, entry = job
                name = entry["name"]
                icon = entry["icon"]
                url = entry["url"]
                h = entry["hash"]
                item_q = entry["quality"]
                target_q = (
                    chosen_quality
                    if item_q is None
                    else (None if item_q == "auto" else item_q)
                )

                uid = f"{idx}_{uuid.uuid4().hex[:6]}"
                path = None
                thumb_path = None
                enqueued = False

                JOB.downloading += 1
                JOB.latest_name = name

                try:
                    if icon == "📄":
                        path = os.path.join(TEMP_DIR, f"{uid}.pdf")
                        success = await asyncio.to_thread(download_pdf, url, path)
                        if JOB.stop:
                            continue
                        if success:
                            await ul_queue.put((idx, entry, path, None, 0, 0, 0, "PDF"))
                            enqueued = True
                        else:
                            JOB.fail += 1
                            JOB.done += 1
                            await maybe_update_status(name)
                    else:
                        path = os.path.join(TEMP_DIR, f"{uid}.mp4")
                        thumb_path = os.path.join(TEMP_DIR, f"{uid}_thumb.jpg")
                        signed = (
                            await asyncio.to_thread(get_signed_url, token, h)
                            if h
                            else url
                        )
                        if not signed:
                            signed = url

                        is_enc = "_encn" in signed or "&o1=" in signed
                        success = False
                        q_hint = ""
                        if is_enc:
                            key, iv = await asyncio.to_thread(get_key_iv_cached, signed)
                            if key:
                                success, q_hint = await download_encrypted_video_fast(
                                    signed, key, iv, token, path, target_q
                                )
                        else:
                            success, q_hint = await asyncio.to_thread(
                                download_plain_video, signed, token, path, target_q
                            )

                        if JOB.stop:
                            continue
                        if success:
                            dur, w, h_dim = await asyncio.to_thread(get_video_info, path)

                            if (
                                ALLOW_TRANSCODE
                                and isinstance(target_q, int)
                                and h_dim > target_q + 16
                                and not (target_q == 1280 and w == 1280 and h_dim <= 720)
                            ):
                                scaled = await asyncio.to_thread(
                                    transcode_to_height, path, target_q
                                )
                                if scaled:
                                    dur, w, h_dim = await asyncio.to_thread(
                                        get_video_info, path
                                    )

                            q_badge = format_resolution_badge(w, h_dim, target_q, q_hint)
                            thumb = await asyncio.to_thread(
                                generate_thumbnail, path, thumb_path, dur
                            )
                            await ul_queue.put(
                                (idx, entry, path, thumb, dur, w, h_dim, q_badge)
                            )
                            enqueued = True
                        else:
                            JOB.fail += 1
                            JOB.done += 1
                            await maybe_update_status(name)
                except Exception as exc:
                    logger.error("DL worker error (%s): %s", name, exc)
                    if not JOB.stop:
                        JOB.fail += 1
                        JOB.done += 1
                        await maybe_update_status(name)
                finally:
                    JOB.downloading = max(0, JOB.downloading - 1)
                    if not enqueued:
                        safe_remove(path, thumb_path)

        async def run_downloads():
            try:
                await asyncio.gather(
                    *(download_worker() for _ in range(DOWNLOAD_WORKERS))
                )
            finally:
                for _ in range(effective_ul_workers):
                    await ul_queue.put(None)

        async def parallel_upload_worker():
            while True:
                item = await ul_queue.get()
                if item is None:
                    break

                idx, entry, path, thumb, dur, w, h_dim, q_badge = item
                name = entry["name"]
                icon = entry["icon"]

                JOB.uploading += 1
                try:
                    if JOB.stop:
                        continue

                    if JOB.skip:
                        JOB.skip = False
                        JOB.fail += 1
                        JOB.done += 1
                        await message.reply_text(
                            f"⏭️ <b>Skipped:</b> <code>{html.escape(name[:40])}</code>",
                            parse_mode=ParseMode.HTML,
                        )
                        continue

                    if icon == "📄":
                        caption = build_pdf_caption(
                            name, idx, total, course_name, extracted_by
                        )
                        sent = await send_document_safe(client, chat_id, path, caption)
                    else:
                        caption = build_video_caption(
                            name, idx, total, q_badge, course_name, extracted_by
                        )
                        sent = await send_video_safe(
                            client, chat_id, path, caption, dur, w, h_dim, thumb
                        )

                    if await copy_to_forward_channel(
                        client, sent, chat_id, target_channel_id
                    ):
                        JOB.forwarded += 1

                    JOB.ok += 1
                    JOB.done += 1
                except Exception as exc:
                    logger.error("UL worker error (%s): %s", name, exc)
                    JOB.fail += 1
                    JOB.done += 1
                finally:
                    JOB.uploading = max(0, JOB.uploading - 1)
                    safe_remove(path, thumb)

                await maybe_update_status(name)

        async def album_upload_worker():
            video_batch = []

            def discard_batch():
                for _, _, p, th, _, _, _, _ in video_batch:
                    safe_remove(p, th)
                video_batch.clear()

            async def flush_batch():
                if not video_batch:
                    return
                batch = list(video_batch)
                video_batch.clear()
                JOB.uploading += len(batch)
                try:
                    if JOB.stop:
                        return
                    ok_c, fail_c, fwd_c = await send_media_group_safe(
                        client,
                        chat_id,
                        batch,
                        total,
                        course_name,
                        extracted_by,
                        target_channel_id,
                    )
                    JOB.ok += ok_c
                    JOB.fail += fail_c
                    JOB.forwarded += fwd_c
                    JOB.done += len(batch)
                finally:
                    JOB.uploading = max(0, JOB.uploading - len(batch))
                    for _, _, p, th, _, _, _, _ in batch:
                        safe_remove(p, th)
                await maybe_update_status(batch[-1][1]["name"], force=True)

            while True:
                item = await ul_queue.get()
                if item is None:
                    if JOB.stop:
                        discard_batch()
                    else:
                        await flush_batch()
                    break

                idx, entry, path, thumb, dur, w, h_dim, q_badge = item
                name = entry["name"]
                icon = entry["icon"]

                if JOB.stop:
                    safe_remove(path, thumb)
                    discard_batch()
                    continue

                if JOB.skip:
                    JOB.skip = False
                    safe_remove(path, thumb)
                    JOB.fail += 1
                    JOB.done += 1
                    await message.reply_text(
                        f"⏭️ <b>Skipped:</b> <code>{html.escape(name[:40])}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                    await maybe_update_status(name)
                    continue

                if icon == "📄":
                    JOB.uploading += 1
                    try:
                        caption = build_pdf_caption(
                            name, idx, total, course_name, extracted_by
                        )
                        sent = await send_document_safe(client, chat_id, path, caption)
                        if await copy_to_forward_channel(
                            client, sent, chat_id, target_channel_id
                        ):
                            JOB.forwarded += 1
                        JOB.ok += 1
                    except Exception as exc:
                        logger.error("PDF album error (%s): %s", name, exc)
                        JOB.fail += 1
                    finally:
                        JOB.done += 1
                        JOB.uploading = max(0, JOB.uploading - 1)
                        safe_remove(path, thumb)
                    await maybe_update_status(name)
                else:
                    video_batch.append(item)
                    if len(video_batch) >= ALBUM_SIZE:
                        await flush_batch()

        if mode == "album":
            ul_tasks = [asyncio.create_task(album_upload_worker())]
        else:
            ul_tasks = [
                asyncio.create_task(parallel_upload_worker())
                for _ in range(effective_ul_workers)
            ]

        await asyncio.gather(run_downloads(), *ul_tasks)

        elapsed_total = format_eta(time.monotonic() - JOB.started_at)
        ch_line = html.escape(
            format_channel_display(target_channel_id, target_channel_title)
        )
        header = "🛑 <b>𝐉𝐎𝐁 𝐒𝐓𝐎𝐏𝐏𝐄𝐃</b>" if JOB.stop else "🎉 <b>𝐔𝐏𝐋𝐎𝐀𝐃 𝐂𝐎𝐌𝐏𝐋𝐄𝐓𝐄!</b>"
        await safe_edit(
            status_msg,
            f"╔══ {header} ══╗\n\n"
            f"📚 <b>Course:</b> <code>{html.escape(course_name)}</code>\n"
            f"✍️ <b>Extracted By:</b> <b>{html.escape(extracted_by)}</b>\n"
            f"📢 <b>Forward:</b> {ch_line}\n"
            f"🎚️ <b>Quality:</b> <code>{JOB.quality_label}</code>  |  "
            f"📤 <code>{mode.upper()}</code>\n"
            "─────────────────────\n"
            f"🟢 <b>Success:</b> <code>{JOB.ok}/{total}</code>\n"
            f"🔴 <b>Failed:</b> <code>{JOB.fail}</code>\n"
            f"📢 <b>Forwarded:</b> <code>{JOB.forwarded}</code>\n"
            f"⏱️ <b>Total Time:</b> <code>{elapsed_total}</code>",
            reply_markup=build_home_keyboard(),
        )
    finally:
        JOB.reset()


# ============ TELEGRAM COMMAND MENU REGISTRATION ============
async def register_bot_commands(client):
    commands = [
        BotCommand("start", "🏠 Home Dashboard"),
        BotCommand("settings", "⚙️ Pro+ Control Panel"),
        BotCommand("cp", "📥 Extract Course"),
        BotCommand("dl", "🚀 Download & Fast Upload"),
        BotCommand("channel", "📢 Forward Channel ID"),
        BotCommand("course", "📚 Set Course Name"),
        BotCommand("by", "✍️ Set Extracted By"),
        BotCommand("quality", "🎚️ Video Resolution"),
        BotCommand("mode", "📤 Parallel / Album Mode"),
        BotCommand("stats", "📊 Live Progress & ETA"),
        BotCommand("skip", "⏭️ Skip Next File"),
        BotCommand("stop", "🛑 Stop Active Job"),
        BotCommand("status", "💎 Bot Health Status"),
        BotCommand("help", "❓ Command Guide"),
    ]
    try:
        await client.set_bot_commands(commands)
        logger.info("Telegram Menu Command Button registered (%d commands).", len(commands))
    except Exception as exc:
        logger.warning("set_bot_commands failed: %s", exc)


# ============ RENDER WEB SERVER ============
flask_app = Flask(__name__)


@flask_app.route("/")
def home():
    return (
        "<div style='font-family:sans-serif;padding:24px;background:#0f172a;color:#e2e8f0;'>"
        f"<h1>✨ {html.escape(BOT_TEXT)}</h1>"
        f"<p>🟢 Status: <b>Online</b> | 🕐 {now_ist()}</p>"
        f"<p>⚡ uvloop: <b>{'ON' if UVLOOP_ACTIVE else 'OFF'}</b> | "
        f"DL: {DOWNLOAD_WORKERS}x | UL: {UPLOAD_WORKERS}x</p>"
        "</div>"
    )


@flask_app.route("/health")
def health():
    return {
        "status": "ok",
        "uvloop": UVLOOP_ACTIVE,
        "active_job": JOB.active,
        "mode": UPLOAD_MODE,
        "default_quality": format_quality(DEFAULT_QUALITY),
        "transcode": ALLOW_TRANSCODE,
        "dl_workers": DOWNLOAD_WORKERS,
        "ul_workers": UPLOAD_WORKERS,
        "album_size": ALBUM_SIZE,
    }


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)


# ============ BOOTSTRAP ============
async def boot_bot():
    await app.start()
    me = await app.get_me()
    await register_bot_commands(app)
    logger.info("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    logger.info("🚀 %s LIVE as @%s", BOT_TEXT, me.username)
    logger.info("⚡ uvloop=%s | WASM=%s | Logs=%s", UVLOOP_ACTIVE, os.path.exists(WASM_PATH), is_log_enabled())
    logger.info("⬇️ DL=%dx (%dx seg) | ⬆️ UL=%dx | Album=%d", DOWNLOAD_WORKERS, SEG_CONCURRENCY, UPLOAD_WORKERS, ALBUM_SIZE)
    logger.info("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    await idle()
    logger.info("Shutting down gracefully...")
    await app.stop()


if __name__ == "__main__":
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    logger.info("🌐 Flask server bound on PORT %s", os.environ.get("PORT", 8080))

    loop = asyncio.get_event_loop()
    try:
        loop.run_until_complete(boot_bot())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped cleanly.")
