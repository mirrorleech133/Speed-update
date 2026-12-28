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
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urljoin

import aiohttp
import cloudscraper
import pyromod.listen  # noqa: F401
import pytz
import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from flask import Flask
from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaVideo,
    Message,
)

from config import (
    ALBUM_SIZE,
    BOT_TEXT,
    DOWNLOAD_WORKERS,
    PREFETCH_SIZE,
    PREMIUM_LOGS,
    SEG_CONCURRENCY,
    UPLOAD_MODE,
    UPLOAD_WORKERS,
)
from Extractor import app
from Extractor.core.utils import forward_to_log, is_log_enabled

# ============ CONFIG ============
API_URL = "https://api.classplusapp.com"
scraper = cloudscraper.create_scraper()
s = scraper
s.session_data = {}
USER_TOKENS = {}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WASM_PATH = os.path.join(BASE_DIR, "obfuscator_bg.wasm")
NODE_SCRIPT = os.path.join(BASE_DIR, "wasm_run.js")
WASM_URL = "https://web.classplusapp.com/obfuscator_bg.wasm"
TEMP_DIR = os.path.join(BASE_DIR, "_temp_dl")
shutil.rmtree(TEMP_DIR, ignore_errors=True)
os.makedirs(TEMP_DIR, exist_ok=True)

# ============ CONTROL FLAGS ============
STOP_FLAG = False
SKIP_FLAG = False
ACTIVE_JOB = False
CURRENT_UPLOAD_MODE = UPLOAD_MODE
CURRENT_STATS = {
    "idx": 0,
    "total": 0,
    "ok": 0,
    "fail": 0,
    "downloading": 0,
    "uploading": 0,
    "name": "",
}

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


# ============ HELPERS ============
def setup_wasm():
    if not os.path.exists(NODE_SCRIPT):
        with open(NODE_SCRIPT, "w", encoding="utf-8") as f:
            f.write(WASM_JS)
    if not os.path.exists(WASM_PATH):
        try:
            r = requests.get(WASM_URL, timeout=60)
            if r.status_code == 200:
                with open(WASM_PATH, "wb") as f:
                    f.write(r.content)
                return True
        except Exception as e:
            print(f"WASM download error: {e}")
    return os.path.exists(WASM_PATH)


setup_wasm()


def now():
    return datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%d-%m-%Y %I:%M %p")


def clean_name(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", n).strip()[:100] or "Untitled"


def safe_remove(*paths):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


async def safe_edit(msg: Message, text: str):
    try:
        await msg.edit_text(text, parse_mode=ParseMode.HTML)
    except MessageNotModified:
        pass
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
    except Exception:
        pass


async def send_log_message(client, text: str):
    if not is_log_enabled():
        return
    try:
        await client.send_message(PREMIUM_LOGS, text, parse_mode=ParseMode.HTML)
    except Exception as e:
        print(f"Log message error: {e}")


async def send_log_document(client, path: str, caption: str):
    if not is_log_enabled():
        return
    try:
        await client.send_document(
            PREMIUM_LOGS, path, caption=caption, parse_mode=ParseMode.HTML
        )
    except Exception as e:
        print(f"Log document error: {e}")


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
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except (RPCError, TimeoutError, OSError) as e:
            print(f"Upload retry {attempt}/{retries} failed: {e}")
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
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except (RPCError, TimeoutError, OSError) as e:
            print(f"Document retry {attempt}/{retries} failed: {e}")
            if attempt == retries:
                raise
            await asyncio.sleep(3)
    return None


async def send_media_group_safe(client, chat_id: int, batch: list, total: int):
    """Send 2-10 videos in one Telegram album with single-file fallback."""
    if not batch:
        return 0, 0

    if len(batch) == 1:
        idx, entry, path, thumb, dur, w, h_dim = batch[0]
        safe_title = html.escape(entry["name"][:80])
        try:
            await send_video_safe(
                client,
                chat_id,
                path,
                caption=(
                    f"🎬 <b>{safe_title}</b>\n\n"
                    f"Index: {idx}/{total}\n"
                    f"Batch: Course\n"
                    f"Extracted By: 🇮🇳❤️"
                ),
                dur=dur,
                w=w,
                h_dim=h_dim,
                thumb=thumb,
            )
            return 1, 0
        except Exception as e:
            print(f"Single album fallback error ({entry['name']}): {e}")
            return 0, 1

    media_list = []
    for idx, entry, path, thumb, dur, w, h_dim in batch:
        safe_title = html.escape(entry["name"][:80])
        media_list.append(
            InputMediaVideo(
                media=path,
                thumb=thumb,
                caption=(
                    f"🎬 <b>{safe_title}</b>\n"
                    f"Index: {idx}/{total}"
                ),
                parse_mode=ParseMode.HTML,
                width=w if w > 0 else 1280,
                height=h_dim if h_dim > 0 else 720,
                duration=int(dur) if dur > 0 else 0,
                supports_streaming=True,
            )
        )

    for attempt in range(1, 3):
        try:
            await client.send_media_group(chat_id, media=media_list)
            return len(batch), 0
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            print(f"Media group attempt {attempt} error: {e}")
            if attempt == 2:
                break
            await asyncio.sleep(3)

    # Agar poora album fail ho jaaye, toh ek-ek video bhej kar bacha lo
    ok_cnt = 0
    fail_cnt = 0
    for idx, entry, path, thumb, dur, w, h_dim in batch:
        safe_title = html.escape(entry["name"][:80])
        try:
            await send_video_safe(
                client,
                chat_id,
                path,
                caption=(
                    f"🎬 <b>{safe_title}</b>\n\n"
                    f"Index: {idx}/{total}\n"
                    f"Batch: Course\n"
                    f"Extracted By: 🇮🇳❤️"
                ),
                dur=dur,
                w=w,
                h_dim=h_dim,
                thumb=thumb,
            )
            ok_cnt += 1
        except Exception as e:
            print(f"Album item retry error ({entry['name']}): {e}")
            fail_cnt += 1
    return ok_cnt, fail_cnt


# ============ VIDEO HELPERS ============
def get_video_info(path):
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
        width = int(stream.get("width") or 1280)
        height = int(stream.get("height") or 720)
        return duration, width, height
    except Exception:
        return 0, 1280, 720


def generate_thumbnail(video_path, thumb_path, duration=None):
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


# ============ WASM KEY WITH CACHE ============
WASM_KEY_CACHE = {}


def get_key_iv_cached(signed_url):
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
    except Exception:
        pass
    return None, None


def get_signed_url(token, content_hash):
    try:
        r = requests.get(
            f"{API_URL}/cams/uploader/video/jw-signed-url",
            params={"contentId": content_hash},
            headers={"x-access-token": token},
            timeout=15,
        )
        if r.status_code == 200:
            d = r.json()
            return d.get("data", {}).get("url") or d.get("url")
    except Exception:
        pass
    return None


# ============ DOWNLOAD FUNCTIONS ============
def download_pdf(url, path):
    try:
        r = requests.get(url, stream=True, timeout=60)
        if r.status_code == 200:
            with open(path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            return os.path.exists(path) and os.path.getsize(path) > 1000
    except Exception:
        pass
    return False


async def download_encrypted_video_fast(signed_url, key, iv, token, mp4_path):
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
                    return False
                lines = (await r.text()).split("\n")

            variant_url = None
            base = signed_url.rsplit("/", 1)[0] + "/"
            for i, line in enumerate(lines):
                if "#EXT-X-STREAM-INF" in line and i + 1 < len(lines):
                    variant_url = urljoin(base, lines[i + 1].strip())
                    break
            if not variant_url:
                return False

            async with session.get(variant_url) as r2:
                vbase = variant_url.rsplit("/", 1)[0] + "/"
                segs = [
                    urljoin(vbase, l.strip())
                    for l in (await r2.text()).split("\n")
                    if l.strip().endswith(".ts") and not l.startswith("#")
                ]
            if not segs:
                return False

            print(
                f"  [*] Downloading {len(segs)} segments (batch {SEG_CONCURRENCY}x)..."
            )
            semaphore = asyncio.Semaphore(SEG_CONCURRENCY)

            async def fetch_and_decrypt(seg_url):
                async with semaphore:
                    for _ in range(3):
                        if STOP_FLAG:
                            return b""
                        try:
                            async with session.get(seg_url) as resp:
                                if resp.status == 200:
                                    data = await resp.read()
                                    if key:
                                        dec = AES.new(
                                            key, AES.MODE_CBC, iv
                                        ).decrypt(data)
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

            # RAM-safe ordered batch writing (Render 512MB RAM crash se bachata hai)
            with open(ts_path, "wb") as f:
                for i in range(0, len(segs), SEG_CONCURRENCY):
                    if STOP_FLAG:
                        return False
                    batch = segs[i : i + SEG_CONCURRENCY]
                    results = await asyncio.gather(
                        *(fetch_and_decrypt(seg) for seg in batch)
                    )
                    for chunk in results:
                        if chunk:
                            f.write(chunk)
                    del results

            if STOP_FLAG:
                return False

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
            return os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1024
        except Exception as e:
            print(f"  [!] Error: {e}")
            return False
        finally:
            safe_remove(ts_path)


def download_plain_video(url, token, mp4_path):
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
        url,
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        mp4_path,
    ]
    subprocess.run(cmd, capture_output=True, timeout=600)
    return os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1024


# ============ WELCOME ============
WELCOME_TEXT = (
    "👋 <b>Welcome to {bot_name}!</b>\n\n"
    "🎓 <b>Classplus Course Extractor & Downloader</b>\n\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "📌 <b>COMMANDS</b>\n"
    "━━━━━━━━━━━━━━━━━━━━\n\n"
    "🔹 <code>/cp</code> - Extract course\n"
    "🔹 <code>/dl</code> - Download & fast upload from .txt\n"
    "🔹 <code>/mode</code> - Switch <code>parallel</code> / <code>album</code>\n"
    "🔹 <code>/stop</code> - Stop download 🛑\n"
    "🔹 <code>/skip</code> - Skip current queued file ⏭️\n"
    "🔹 <code>/stats</code> - Current progress 📊\n"
    "🔹 <code>/help</code> - Help guide\n"
    "🔹 <code>/status</code> - Bot status\n\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "⚡ <b>Active Turbo Setup:</b>\n"
    "• Mode: <b>{mode}</b>\n"
    "• Download Workers: <b>{dl_workers}x</b> ({seg}x segments each)\n"
    "• Upload Workers: <b>{ul_workers}x</b> | Album Batch: <b>{album_size}</b>\n"
    "• RAM-Safe Disk Streaming + Auto Thumbnail\n"
    "━━━━━━━━━━━━━━━━━━━━\n\n"
    "🚀 <b>Click a button below!</b>"
)


@app.on_message(filters.command("start"))
async def start_cmd(client, message: Message):
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📥 Extract", callback_data="cmd_cp"),
                InlineKeyboardButton("⬇️ Download", callback_data="cmd_dl"),
            ],
            [
                InlineKeyboardButton("❓ Help", callback_data="cmd_help"),
                InlineKeyboardButton("📊 Status", callback_data="cmd_status"),
            ],
            [InlineKeyboardButton("👨‍💻 Developer", url="https://t.me/piyushh_rm")],
        ]
    )
    await message.reply_photo(
        photo="https://envs.sh/PQ_.jpg",
        caption=WELCOME_TEXT.format(
            bot_name=html.escape(BOT_TEXT or "Classplus Bot"),
            mode=CURRENT_UPLOAD_MODE,
            dl_workers=DOWNLOAD_WORKERS,
            seg=SEG_CONCURRENCY,
            ul_workers=UPLOAD_WORKERS,
            album_size=ALBUM_SIZE,
        ),
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


@app.on_callback_query()
async def callback_handler(client, query: CallbackQuery):
    data = query.data
    if data == "cmd_cp":
        await safe_edit(query.message, "📥 <b>Send /cp to extract course</b>")
    elif data == "cmd_dl":
        await safe_edit(query.message, "⬇️ <b>Send /dl to download</b>")
    elif data == "cmd_help":
        await safe_edit(
            query.message,
            "❓ <b>HELP</b>\n\n"
            "<code>/cp</code> - Extract course\n"
            "<code>/dl</code> - Download & fast upload videos/PDFs\n"
            "<code>/mode parallel</code> - Multiple videos ek saath parallel upload\n"
            f"<code>/mode album</code> - {ALBUM_SIZE} videos ek hi album message mein\n"
            "<code>/stop</code> - Stop download\n"
            "<code>/skip</code> - Skip next queued file\n"
            "<code>/stats</code> - Show progress\n"
            "<code>/status</code> - Bot status",
        )
    elif data == "cmd_status":
        await safe_edit(
            query.message,
            f"✅ <b>Bot Online</b>\n\n"
            f"🕐 {now()}\n"
            f"⚡ uvloop: {'✅' if UVLOOP_ACTIVE else '❌'}\n"
            f"📤 Mode: <b>{CURRENT_UPLOAD_MODE}</b>\n"
            f"⬇️ DL Workers: {DOWNLOAD_WORKERS}x ({SEG_CONCURRENCY}x seg)\n"
            f"⬆️ UL Workers: {UPLOAD_WORKERS}x | Album: {ALBUM_SIZE}\n"
            f"🔐 WASM: {'✅' if os.path.exists(WASM_PATH) else '❌'}\n"
            f"⏳ Active: {'YES' if ACTIVE_JOB else 'NO'}",
        )


@app.on_message(filters.command("help"))
async def help_cmd(client, message: Message):
    await message.reply_text(
        "❓ <b>HELP</b>\n\n"
        "<code>/cp</code> - Extract course\n"
        "<code>/dl</code> - Download from .txt\n"
        "<code>/mode parallel</code> - Ek saath multiple parallel uploads\n"
        f"<code>/mode album</code> - Ek message mein {ALBUM_SIZE} videos album\n"
        "<code>/stop</code> - Stop download 🛑\n"
        "<code>/skip</code> - Skip next queued file ⏭️\n"
        "<code>/stats</code> - Progress 📊\n"
        "<code>/status</code> - Bot status",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("status"))
async def status_cmd(client, message: Message):
    await message.reply_text(
        f"✅ <b>Bot Online</b>\n"
        f"🕐 {now()}\n"
        f"⚡ uvloop: {'ON' if UVLOOP_ACTIVE else 'OFF'}\n"
        f"📤 Mode: <b>{CURRENT_UPLOAD_MODE}</b>\n"
        f"⬇️ DL: {DOWNLOAD_WORKERS}x | ⬆️ UL: {UPLOAD_WORKERS}x | Album: {ALBUM_SIZE}",
        parse_mode=ParseMode.HTML,
    )


@app.on_message(filters.command("mode"))
async def mode_cmd(client, message: Message):
    global CURRENT_UPLOAD_MODE
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text(
            f"📤 Current Upload Mode: <b>{CURRENT_UPLOAD_MODE}</b>\n\n"
            f"Switch karne ke liye bhejein:\n"
            f"• <code>/mode parallel</code> — {UPLOAD_WORKERS} videos ek saath parallel upload (fastest)\n"
            f"• <code>/mode album</code> — {ALBUM_SIZE} videos ek hi Telegram album message mein",
            parse_mode=ParseMode.HTML,
        )
        return

    if ACTIVE_JOB:
        await message.reply_text(
            "⚠️ Active job chal rahi hai! Pehle complete hone dein ya <code>/stop</code> bhejein.",
            parse_mode=ParseMode.HTML,
        )
        return

    choice = parts[1].strip().lower()
    if choice not in ("parallel", "album"):
        await message.reply_text(
            "❌ Sirf <code>parallel</code> ya <code>album</code> use karein.",
            parse_mode=ParseMode.HTML,
        )
        return

    CURRENT_UPLOAD_MODE = choice
    await message.reply_text(
        f"✅ Upload mode updated to: <b>{CURRENT_UPLOAD_MODE}</b>",
        parse_mode=ParseMode.HTML,
    )


# ============ CONTROL COMMANDS ============
@app.on_message(filters.command("stop"))
async def stop_cmd(client, message: Message):
    global STOP_FLAG
    STOP_FLAG = True
    await message.reply_text(
        "🛑 <b>Download/upload queue stop ho raha hai!</b>", parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command("skip"))
async def skip_cmd(client, message: Message):
    global SKIP_FLAG
    SKIP_FLAG = True
    await message.reply_text(
        "⏭️ <b>Next queued file skip hogi!</b>", parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command("stats"))
async def stats_cmd(client, message: Message):
    stats = CURRENT_STATS
    if not ACTIVE_JOB or stats["total"] == 0:
        await message.reply_text(
            "📊 <b>No active download</b>", parse_mode=ParseMode.HTML
        )
        return
    remaining = max(0, stats["total"] - stats["idx"])
    await message.reply_text(
        f"📊 <b>Live Turbo Stats</b>\n\n"
        f"📤 Mode: <b>{CURRENT_UPLOAD_MODE}</b>\n"
        f"🔄 Completed: [{stats['idx']}/{stats['total']}]\n"
        f"⬇️ Downloading now: {stats['downloading']}\n"
        f"⬆️ Uploading now: {stats['uploading']}\n"
        f"📄 Latest: {html.escape(stats['name'][:40])}\n\n"
        f"✅ Success: {stats['ok']}\n"
        f"❌ Failed: {stats['fail']}\n"
        f"⏳ Remaining: {remaining}",
        parse_mode=ParseMode.HTML,
    )


# ============ EXTRACTOR (/cp) ============
@app.on_message(filters.command("cp"))
async def cp_cmd(client, message: Message):
    await message.reply_text(
        "🔹 <b>CLASSPLUS EXTRACTOR</b> 🔹\n\n"
        "Send login details:\n"
        "• <b>Mobile:</b> <code>ORG_CODE*MOBILE</code>\n"
        "• <b>Token:</b> paste token directly\n\n"
        "Example: <code>mvxiz*9876543210</code>",
        parse_mode=ParseMode.HTML,
    )
    details = await client.ask(
        message.chat.id, "⏳ Waiting for login details...", timeout=300
    )
    await forward_to_log(details, "Classplus Extractor")
    if not details.text:
        await message.reply_text(
            "❌ Text mein ORG_CODE*MOBILE ya token bhejein!", parse_mode=ParseMode.HTML
        )
        return

    user_input = details.text.strip()
    token = None
    org_name = "Classplus"

    if "*" in user_input:
        try:
            org_code, mobile = user_input.split("*", 1)
            org_code = org_code.strip()
            mobile = mobile.strip()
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
                await safe_edit(status_msg, "❌ Invalid org code!")
                return
            org_d = org_r.json().get("data", {})
            org_id = org_d.get("orgId")
            org_name = org_d.get("orgName", org_code)
            if not org_id:
                await safe_edit(status_msg, "❌ Org not found!")
                return
            await safe_edit(
                status_msg,
                f"✅ Org: <b>{html.escape(org_name)}</b>\n📱 Sending OTP to +91 {html.escape(mobile)}...",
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
                await safe_edit(status_msg, "❌ OTP send failed!")
                return
            otp_msg = await client.ask(
                message.chat.id, "📱 Enter OTP received:", timeout=300
            )
            otp = (otp_msg.text or "").strip()
            if not otp.isdigit():
                await message.reply_text("❌ Invalid OTP!")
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
                await safe_edit(status_msg, "❌ Login failed!")
                return
            await safe_edit(status_msg, "✅ <b>Login Successful!</b>")
            await message.reply_text(
                f"🔑 Token:\n<code>{html.escape(token)}</code>",
                parse_mode=ParseMode.HTML,
            )
            await send_log_message(
                client,
                f"✅ New Login\nOrg: {html.escape(org_name)}\n<code>{html.escape(token)}</code>",
            )
        except Exception as e:
            await message.reply_text(
                f"❌ Error: {html.escape(str(e)[:200])}", parse_mode=ParseMode.HTML
            )
            return
    elif len(user_input) > 20:
        token = user_input
        await send_log_message(
            client, f"🔑 Token Login\n<code>{html.escape(token[:50])}...</code>"
        )
    else:
        await message.reply_text("❌ Invalid input!")
        return

    USER_TOKENS[message.chat.id] = token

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
        await message.reply_text("❌ Failed to fetch courses!")
        return
    courses = r.json().get("data", {}).get("courses", [])
    if not courses:
        await message.reply_text("❌ No courses found!")
        return

    text = "📚 <b>Your Courses</b>\n\n"
    for i, c in enumerate(courses, 1):
        line = f"{i}. <code>{html.escape(c.get('name', 'Unknown'))}</code>\n"
        if len(text) + len(line) > 3800:
            text += f"\n...aur {len(courses) - i + 1} courses"
            break
        text += line
    text += f"\nTotal: {len(courses)} courses"
    await message.reply_text(text, parse_mode=ParseMode.HTML)

    sel = await client.ask(message.chat.id, "👆 Send course number:", timeout=180)
    sel_txt = (sel.text or "").strip()
    if not sel_txt.isdigit():
        await message.reply_text("❌ Invalid!")
        return
    idx = int(sel_txt) - 1
    if idx < 0 or idx >= len(courses):
        await message.reply_text("❌ Invalid number!")
        return

    course = courses[idx]
    course_id = course["id"]
    course_name = course.get("name", "Unknown")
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
        vid_count = sum(1 for i in items if i["type"] == "video")
        pdf_count = sum(1 for i in items if i["type"] == "pdf")
        me = await client.get_me()
        caption = (
            f"🎓 <b>COURSE EXTRACTED</b>\n\n"
            f"📱 App: {html.escape(org_name)}\n"
            f"📚 Batch: {html.escape(course_name)}\n"
            f"📅 Date: {now()}\n\n"
            f"📊 Stats:\n"
            f"├─ Total: {len(items)}\n"
            f"├─ Videos: {vid_count}\n"
            f"└─ PDFs: {pdf_count}\n\n"
            f"🚀 By: @{me.username}"
        )
        await client.send_document(
            message.chat.id, txt_path, caption=caption, parse_mode=ParseMode.HTML
        )
        await send_log_document(client, txt_path, caption)
        await message.reply_text(
            f"✅ Extracted {len(items)} items!\n📥 Send <code>/dl</code> to download & fast upload.",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await message.reply_text(
            f"❌ Error: {html.escape(str(e)[:200])}", parse_mode=ParseMode.HTML
        )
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


# ============ DOWNLOADER (/dl) - MULTI-VIDEO FAST PIPELINE ============
@app.on_message(filters.command("dl"))
async def dl_cmd(client, message: Message):
    global STOP_FLAG, SKIP_FLAG, ACTIVE_JOB

    if ACTIVE_JOB:
        await message.reply_text(
            "⏳ <b>Ek download/upload job pehle se chal raha hai!</b>\n"
            "Status ke liye <code>/stats</code> ya rokne ke liye <code>/stop</code> bhejein.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not setup_wasm():
        await message.reply_text("❌ WASM setup failed.")
        return

    token = USER_TOKENS.get(message.chat.id)
    if not token:
        token_msg = await client.ask(
            message.chat.id, "🔑 Send CLASSPLUS_TOKEN:", timeout=300
        )
        token = (token_msg.text or "").strip()
        if not token:
            await message.reply_text("❌ Token required!")
            return
        USER_TOKENS[message.chat.id] = token

    await message.reply_text(
        f"📂 <b>Send the .txt file</b>\n\n"
        f"Active Mode: <b>{CURRENT_UPLOAD_MODE}</b> (badalne ke liye <code>/mode</code>)",
        parse_mode=ParseMode.HTML,
    )
    doc = await client.ask(message.chat.id, "⏳ Waiting for .txt file...", timeout=300)
    if (
        not doc.document
        or not (doc.document.file_name or "").lower().endswith(".txt")
    ):
        await message.reply_text("❌ Valid .txt file bhejo!")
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
                hash_val = None
                if "#HASH=" in url_part:
                    url_part, hash_val = url_part.split("#HASH=", 1)
                url_part = url_part.strip()
                if url_part.startswith("http"):
                    entries.append(
                        {
                            "icon": icon,
                            "name": name,
                            "url": url_part,
                            "hash": hash_val,
                        }
                    )

    if not entries:
        await message.reply_text("❌ No valid entries!")
        return

    STOP_FLAG = False
    SKIP_FLAG = False
    ACTIVE_JOB = True

    mode = CURRENT_UPLOAD_MODE
    effective_ul_workers = 1 if mode == "album" else UPLOAD_WORKERS
    ul_queue_size = max(PREFETCH_SIZE, ALBUM_SIZE) if mode == "album" else PREFETCH_SIZE

    total = len(entries)
    vid_count = sum(1 for e in entries if e["icon"] == "🎬")
    pdf_count = sum(1 for e in entries if e["icon"] == "📄")

    status = await message.reply_text(
        f"📊 <b>Turbo Queue Ready</b>\n\n"
        f"🎬 Videos: {vid_count} | 📄 PDFs: {pdf_count} | 📦 Total: {total}\n"
        f"📤 Mode: <b>{mode}</b>\n"
        f"⬇️ Download Workers: {DOWNLOAD_WORKERS}x ({SEG_CONCURRENCY}x seg)\n"
        f"⬆️ Upload Workers: {effective_ul_workers}x"
        + (f" (Album: {ALBUM_SIZE} videos)" if mode == "album" else "")
        + "\n\n🛑 /stop | ⏭️ /skip | 📊 /stats",
        parse_mode=ParseMode.HTML,
    )

    dl_queue: asyncio.Queue = asyncio.Queue()
    for idx, entry in enumerate(entries, 1):
        dl_queue.put_nowait((idx, entry))
    for _ in range(DOWNLOAD_WORKERS):
        dl_queue.put_nowait(None)

    ul_queue: asyncio.Queue = asyncio.Queue(maxsize=ul_queue_size)

    state = {
        "ok": 0,
        "fail": 0,
        "done": 0,
        "downloading": 0,
        "uploading": 0,
        "last_edit_ts": 0.0,
    }
    CURRENT_STATS.update(
        {
            "idx": 0,
            "total": total,
            "ok": 0,
            "fail": 0,
            "downloading": 0,
            "uploading": 0,
            "name": "",
        }
    )

    async def maybe_update_status(cur_name: str, icon: str, force: bool = False):
        CURRENT_STATS.update(
            {
                "idx": state["done"],
                "total": total,
                "ok": state["ok"],
                "fail": state["fail"],
                "downloading": state["downloading"],
                "uploading": state["uploading"],
                "name": cur_name,
            }
        )
        now_ts = time.monotonic()
        if force or state["done"] == total or (now_ts - state["last_edit_ts"] >= 4.0):
            state["last_edit_ts"] = now_ts
            await safe_edit(
                status,
                f"🔄 <b>[{state['done']}/{total}]</b> ({mode})\n"
                f"{icon} {html.escape(cur_name[:40])}\n\n"
                f"⬇️ DL Active: {state['downloading']} | ⬆️ UL Active: {state['uploading']}\n"
                f"✅ {state['ok']} | ❌ {state['fail']}",
            )

    async def download_worker():
        while True:
            job = await dl_queue.get()
            if job is None:
                break
            if STOP_FLAG:
                continue

            idx, entry = job
            name = entry["name"]
            icon = entry["icon"]
            url = entry["url"]
            h = entry["hash"]
            uid = f"{idx}_{uuid.uuid4().hex[:6]}"
            path = None
            thumb_path = None
            enqueued = False

            state["downloading"] += 1
            CURRENT_STATS["downloading"] = state["downloading"]
            CURRENT_STATS["name"] = name

            try:
                if icon == "📄":
                    path = os.path.join(TEMP_DIR, f"{uid}.pdf")
                    success = await asyncio.to_thread(download_pdf, url, path)
                    if STOP_FLAG:
                        continue
                    if success:
                        await ul_queue.put((idx, entry, path, None, 0, 0, 0))
                        enqueued = True
                    else:
                        state["fail"] += 1
                        state["done"] += 1
                        await maybe_update_status(name, icon)
                else:
                    path = os.path.join(TEMP_DIR, f"{uid}.mp4")
                    thumb_path = os.path.join(TEMP_DIR, f"{uid}_thumb.jpg")
                    signed = (
                        await asyncio.to_thread(get_signed_url, token, h) if h else url
                    )
                    if not signed:
                        signed = url

                    is_enc = "_encn" in signed or "&o1=" in signed
                    success = False
                    if is_enc:
                        key, iv = await asyncio.to_thread(get_key_iv_cached, signed)
                        if key:
                            success = await download_encrypted_video_fast(
                                signed, key, iv, token, path
                            )
                    else:
                        success = await asyncio.to_thread(
                            download_plain_video, signed, token, path
                        )

                    if STOP_FLAG:
                        continue
                    if success:
                        dur, w, h_dim = await asyncio.to_thread(get_video_info, path)
                        thumb = await asyncio.to_thread(
                            generate_thumbnail, path, thumb_path, dur
                        )
                        await ul_queue.put((idx, entry, path, thumb, dur, w, h_dim))
                        enqueued = True
                    else:
                        state["fail"] += 1
                        state["done"] += 1
                        await maybe_update_status(name, icon)
            except Exception as e:
                print(f"Download worker error ({name}): {e}")
                if not STOP_FLAG:
                    state["fail"] += 1
                    state["done"] += 1
                    await maybe_update_status(name, icon)
            finally:
                state["downloading"] = max(0, state["downloading"] - 1)
                CURRENT_STATS["downloading"] = state["downloading"]
                if not enqueued:
                    safe_remove(path, thumb_path)

    async def run_downloads():
        try:
            await asyncio.gather(*(download_worker() for _ in range(DOWNLOAD_WORKERS)))
        finally:
            for _ in range(effective_ul_workers):
                await ul_queue.put(None)

    async def parallel_upload_worker():
        global SKIP_FLAG
        while True:
            item = await ul_queue.get()
            if item is None:
                break

            idx, entry, path, thumb, dur, w, h_dim = item
            name = entry["name"]
            icon = entry["icon"]
            safe_title = html.escape(name[:80])

            state["uploading"] += 1
            CURRENT_STATS["uploading"] = state["uploading"]
            try:
                if STOP_FLAG:
                    continue

                if SKIP_FLAG:
                    SKIP_FLAG = False
                    state["fail"] += 1
                    state["done"] += 1
                    await message.reply_text(
                        f"⏭️ <b>Skipped: {safe_title[:40]}</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    continue

                if icon == "📄":
                    await send_document_safe(
                        client,
                        message.chat.id,
                        path,
                        caption=f"📄 <b>{safe_title}</b>\n\nIndex: {idx}/{total}",
                    )
                else:
                    await send_video_safe(
                        client,
                        message.chat.id,
                        path,
                        caption=(
                            f"🎬 <b>{safe_title}</b>\n\n"
                            f"Index: {idx}/{total}\n"
                            f"Batch: Course\n"
                            f"Extracted By: 🇮🇳❤️"
                        ),
                        dur=dur,
                        w=w,
                        h_dim=h_dim,
                        thumb=thumb,
                    )
                state["ok"] += 1
                state["done"] += 1
            except Exception as e:
                print(f"Upload error ({name}): {e}")
                state["fail"] += 1
                state["done"] += 1
            finally:
                state["uploading"] = max(0, state["uploading"] - 1)
                CURRENT_STATS["uploading"] = state["uploading"]
                safe_remove(path, thumb)

            await maybe_update_status(name, icon)

    async def album_upload_worker():
        global SKIP_FLAG
        video_batch = []

        def discard_batch():
            for _, _, p, th, _, _, _ in video_batch:
                safe_remove(p, th)
            video_batch.clear()

        async def flush_batch():
            if not video_batch:
                return
            batch = list(video_batch)
            video_batch.clear()
            state["uploading"] += len(batch)
            CURRENT_STATS["uploading"] = state["uploading"]
            try:
                if STOP_FLAG:
                    return
                ok_c, fail_c = await send_media_group_safe(
                    client, message.chat.id, batch, total
                )
                state["ok"] += ok_c
                state["fail"] += fail_c
                state["done"] += len(batch)
            finally:
                state["uploading"] = max(0, state["uploading"] - len(batch))
                CURRENT_STATS["uploading"] = state["uploading"]
                for _, _, p, th, _, _, _ in batch:
                    safe_remove(p, th)
            await maybe_update_status(batch[-1][1]["name"], "🎬", force=True)

        while True:
            item = await ul_queue.get()
            if item is None:
                if STOP_FLAG:
                    discard_batch()
                else:
                    await flush_batch()
                break

            idx, entry, path, thumb, dur, w, h_dim = item
            name = entry["name"]
            icon = entry["icon"]

            if STOP_FLAG:
                safe_remove(path, thumb)
                discard_batch()
                continue

            if SKIP_FLAG:
                SKIP_FLAG = False
                safe_remove(path, thumb)
                state["fail"] += 1
                state["done"] += 1
                await message.reply_text(
                    f"⏭️ <b>Skipped: {html.escape(name[:40])}</b>",
                    parse_mode=ParseMode.HTML,
                )
                await maybe_update_status(name, icon)
                continue

            if icon == "📄":
                state["uploading"] += 1
                CURRENT_STATS["uploading"] = state["uploading"]
                try:
                    await send_document_safe(
                        client,
                        message.chat.id,
                        path,
                        caption=f"📄 <b>{html.escape(name[:80])}</b>\n\nIndex: {idx}/{total}",
                    )
                    state["ok"] += 1
                except Exception as e:
                    print(f"PDF upload error ({name}): {e}")
                    state["fail"] += 1
                finally:
                    state["done"] += 1
                    state["uploading"] = max(0, state["uploading"] - 1)
                    CURRENT_STATS["uploading"] = state["uploading"]
                    safe_remove(path, thumb)
                await maybe_update_status(name, icon)
            else:
                video_batch.append(item)
                if len(video_batch) >= ALBUM_SIZE:
                    await flush_batch()

    try:
        if mode == "album":
            ul_tasks = [asyncio.create_task(album_upload_worker())]
        else:
            ul_tasks = [
                asyncio.create_task(parallel_upload_worker())
                for _ in range(effective_ul_workers)
            ]

        await asyncio.gather(run_downloads(), *ul_tasks)

        if STOP_FLAG:
            await safe_edit(
                status,
                f"🛑 <b>STOPPED!</b>\n\n"
                f"Completed: {state['done']}/{total}\n"
                f"✅ Success: {state['ok']}\n"
                f"❌ Failed: {state['fail']}",
            )
        else:
            await safe_edit(
                status,
                f"🎉 <b>COMPLETE!</b>\n\n"
                f"Total: {total}\n"
                f"✅ Success: {state['ok']}\n"
                f"❌ Failed: {state['fail']}",
            )
    finally:
        ACTIVE_JOB = False
        CURRENT_STATS.update(
            {
                "idx": 0,
                "total": 0,
                "ok": 0,
                "fail": 0,
                "downloading": 0,
                "uploading": 0,
                "name": "",
            }
        )


# ============ RENDER WEB SERVER ============
flask_app = Flask(__name__)


@flask_app.route("/")
def home():
    return f"<h1>✅ Bot is Running!</h1><p>Time: {now()}</p>"


@flask_app.route("/health")
def health():
    return {
        "status": "ok",
        "uvloop": UVLOOP_ACTIVE,
        "mode": CURRENT_UPLOAD_MODE,
        "dl_workers": DOWNLOAD_WORKERS,
        "ul_workers": UPLOAD_WORKERS,
        "album_size": ALBUM_SIZE,
    }


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)


# ============ RUN ============
if __name__ == "__main__":
    print("🤖 Bot Starting...")
    print(f"⚡ uvloop: {'ON' if UVLOOP_ACTIVE else 'OFF'}")
    print(
        f"📤 Mode: {CURRENT_UPLOAD_MODE} | DL: {DOWNLOAD_WORKERS}x ({SEG_CONCURRENCY}x seg) | "
        f"UL: {UPLOAD_WORKERS}x | Album: {ALBUM_SIZE}"
    )
    print(f"📂 Temp: {TEMP_DIR}")
    print(f"🔐 WASM: {'✅' if os.path.exists(WASM_PATH) else '❌'}")

    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    print(f"🌐 Web server started on PORT {os.environ.get('PORT', 8080)}")

    app.run()
