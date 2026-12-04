import os
import re
import uuid
import glob
import json
import shutil
import asyncio
import threading
from urllib.parse import urlparse, parse_qs, unquote
from http.server import BaseHTTPRequestHandler, HTTPServer
import httpx
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()

DOWNLOAD_DIR = "/app/downloads"
COOKIES_FILE = "/app/cookies.txt"
MAX_FILE_SIZE_MB = int(os.environ.get("MAX_FILE_SIZE_MB", "350"))

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
url_cache = {}
download_semaphore = asyncio.Semaphore(1)


# --- Render Port Health Check Server ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK - Bot and Local API running")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()


# --- Helper: Resolve Yandex Video Preview Links ---
async def resolve_yandex_preview(url: str) -> str:
    """
    Converts Yandex video search/preview URLs (e.g., yandex.com/video/preview/123456)
    into direct video stream URLs or underlying source URLs that yt-dlp supports.
    """
    parsed = urlparse(url)
    if "yandex." not in parsed.netloc or "/video/" not in parsed.path:
        return url

    # 1. Check if the original video URL is already inside query parameters
    qs = parse_qs(parsed.query)
    for key in ("url", "source", "video_url", "text"):
        if key in qs and qs[key][0].startswith(("http://", "https://")):
            return unquote(qs[key][0])

    # 2. Extract the numeric/alphanumeric filmId from /video/preview/<id> or ?filmId=<id>
    film_id = None
    match = re.search(r"/video/preview/([a-zA-Z0-9_-]+)", parsed.path)
    if match:
        film_id = match.group(1)
    elif "filmId" in qs:
        film_id = qs["filmId"][0]

    # 3. Query Yandex's page & VHS stream API to find the real stream or external embed URL
    async with httpx.AsyncClient(headers=BROWSER_HEADERS, follow_redirects=True, timeout=15) as client:
        # Try Yandex's internal VHS stream config endpoint first if we have a film_id
        if film_id:
            vh_api_url = f"https://frontend.vh.yandex.ru/v23/player/{film_id}.json"
            try:
                vh_resp = await client.get(vh_api_url)
                if vh_resp.status_code == 200:
                    vh_data = vh_resp.json()
                    content = vh_data.get("content", {})
                    # Check for direct HLS/DASH streams inside content
                    streams = content.get("streams", [])
                    if streams and streams[0].get("url"):
                        return streams[0]["url"]
                    if content.get("stream_url"):
                        return content["stream_url"]
            except Exception:
                pass

        # Fallback: Fetch the Yandex preview HTML page and extract the embedded source or stream URL
        try:
            resp = await client.get(url)
            html = resp.text

            # Look for direct HLS (.m3u8) or MP4 stream URLs hosted by Yandex VH
            m3u8_match = re.search(r'(https://strm\.yandex\.ru/[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*)', html)
            if m3u8_match:
                return m3u8_match.group(1).replace("\\u0026", "&")

            # Look for frontend.vh.yandex.ru player URLs
            vh_match = re.search(r'(https://frontend\.vh\.yandex\.ru/player/[^\s"\'<>\\]+)', html)
            if vh_match:
                return vh_match.group(1).replace("\\u0026", "&")

            # Look for external source URLs (YouTube, VK, OK.ru, Rutube, Dzen) embedded in the preview JSON
            ext_match = re.search(
                r'"(?:clip_href|player_url|source_url|embed_url|url)"\s*:\s*"(https?://(?:www\.)?(?:youtube\.com|youtu\.be|vk\.com|vkvideo\.ru|ok\.ru|rutube\.ru|dzen\.ru)[^"\\]+)"',
                html,
            )
            if ext_match:
                return ext_match.group(1).replace("\\u0026", "&").replace("\\/", "/")
        except Exception:
            pass

    return url


# --- Helper: Extract URL (Regex + Optional OpenRouter Fallback) ---
async def extract_url_from_text(text: str) -> str | None:
    match = re.search(r"(https?://[^\s]+)", text)
    if match:
        return match.group(1)

    if OPENROUTER_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}"},
                    json={
                        "model": "meta-llama/llama-3.1-8b-instruct:free",
                        "messages": [
                            {
                                "role": "system",
                                "content": "Extract the full valid https:// URL from the user message. Reply ONLY with the URL or NONE.",
                            },
                            {"role": "user", "content": text},
                        ],
                    },
                )
                data = resp.json()
                if "choices" in data and data["choices"]:
                    candidate = data["choices"][0]["message"]["content"].strip()
                    if candidate.startswith(("http://", "https://")):
                        return candidate
        except Exception:
            pass
    return None


# --- Telegram Handlers ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cookie_status = "Loaded (cookies.txt)" if os.path.exists(COOKIES_FILE) else "Auto PO-Token Mode"
    await update.message.reply_text(
        f"Send me a video link from YouTube, Yandex Preview, TikTok, Instagram, X, or any supported site!\n\n"
        f"• Max Upload Limit: {MAX_FILE_SIZE_MB} MB (Local Bot API active)\n"
        f"• Auth Status: {cookie_status}\n"
        f"• To upload or refresh a cookies.txt file directly in Telegram, send the file with the caption /setcookies."
    )


async def handle_cookies_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    caption = (update.message.caption or "").strip()
    if not doc:
        return

    if caption == "/setcookies" or (doc.file_name and "cookie" in doc.file_name.lower()):
        tg_file = await context.bot.get_file(doc.file_id)
        if tg_file.file_path and os.path.exists(tg_file.file_path):
            shutil.copy(tg_file.file_path, COOKIES_FILE)
        else:
            await tg_file.download_to_drive(COOKIES_FILE)
        await update.message.reply_text("✅ cookies.txt updated! Future downloads will use it.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = await extract_url_from_text(update.message.text or "")
    if not url:
        await update.message.reply_text("Please send a valid link starting with http:// or https://")
        return

    # If the user sent a Yandex preview link, resolve it to its underlying video stream or host URL
    if "yandex." in url and "/video/" in url:
        resolved_url = await resolve_yandex_preview(url)
        url = resolved_url

    url_id = str(uuid.uuid4())[:8]
    url_cache[url_id] = url
    if len(url_cache) > 500:
        url_cache.pop(next(iter(url_cache)))

    keyboard = [
        [
            InlineKeyboardButton("🎬 1080p", callback_data=f"dl|{url_id}|1080"),
            InlineKeyboardButton("🎬 720p", callback_data=f"dl|{url_id}|720"),
        ],
        [
            InlineKeyboardButton("🎬 480p", callback_data=f"dl|{url_id}|480"),
            InlineKeyboardButton("🎬 360p", callback_data=f"dl|{url_id}|360"),
        ],
        [
            InlineKeyboardButton(f"⚡ Best (<{MAX_FILE_SIZE_MB}MB)", callback_data=f"dl|{url_id}|best"),
            InlineKeyboardButton("🎵 Audio (MP3)", callback_data=f"dl|{url_id}|audio"),
        ],
    ]
    await update.message.reply_text(
        "Choose your download quality:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def download_media(url: str, quality: str, output_base: str) -> str:
    common_opts = {
        "outtmpl": f"{output_base}.%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "max_filesize": MAX_FILE_SIZE_MB * 1024 * 1024,
        "http_headers": BROWSER_HEADERS,
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
        },
    }

    if os.path.exists(COOKIES_FILE):
        common_opts["cookiefile"] = COOKIES_FILE

    if quality == "audio":
        ydl_opts = {
            **common_opts,
            "format": "bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
    else:
        max_bytes = f"{MAX_FILE_SIZE_MB}M"
        if quality == "best":
            fmt = f"bestvideo[filesize<{max_bytes}]+bestaudio/best[filesize<{max_bytes}]/best"
        else:
            fmt = (
                f"bestvideo[height<={quality}][filesize<{max_bytes}]+bestaudio/"
                f"best[height<={quality}]/best"
            )
        ydl_opts = {
            **common_opts,
            "format": fmt,
            "merge_output_format": "mp4",
        }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(url, download=True)

    matches = [
        f for f in glob.glob(f"{output_base}.*")
        if not f.endswith((".part", ".ytdl"))
    ]
    if not matches:
        raise FileNotFoundError("Media file could not be downloaded (or exceeded the size limit).")
    return matches[0]


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    _, url_id, quality = query.data.split("|")
    url = url_cache.get(url_id)
    if not url:
        await query.edit_message_text("⚠️ Link session expired. Please send the URL again.")
        return

    if download_semaphore.locked():
        await query.edit_message_text("⏳ Another download is currently in progress. You are in the queue...")

    output_base = os.path.join(DOWNLOAD_DIR, f"{url_id}_{quality}")
    file_path = None

    async with download_semaphore:
        try:
            await query.edit_message_text(f"⏳ Downloading ({quality})... Please wait.")
            file_path = await asyncio.to_thread(download_media, url, quality, output_base)

            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
            if file_size_mb > MAX_FILE_SIZE_MB:
                await query.edit_message_text(
                    f"⚠️ File is {file_size_mb:.1f} MB, which exceeds the {MAX_FILE_SIZE_MB} MB Free Tier safety cap. "
                    "Please pick a lower quality or Audio."
                )
                return

            await query.edit_message_text(f"📤 Uploading ({file_size_mb:.1f} MB) to Telegram...")

            with open(file_path, "rb") as media_file:
                if quality == "audio" or file_path.endswith(".mp3"):
                    await context.bot.send_audio(
                        chat_id=query.message.chat_id,
                        audio=media_file,
                        read_timeout=600,
                        write_timeout=600,
                    )
                else:
                    await context.bot.send_video(
                        chat_id=query.message.chat_id,
                        video=media_file,
                        supports_streaming=True,
                        read_timeout=600,
                        write_timeout=600,
                    )
            await query.delete_message()

        except Exception as e:
            await query.edit_message_text(
                f"❌ Download failed:\n{str(e)[:300]}\n\n"
                "Tip: If YouTube or Yandex blocked this datacenter IP, send a cookies.txt file to the bot with caption /setcookies."
            )
        finally:
            for f in glob.glob(f"{output_base}*"):
                try:
                    os.remove(f)
                except OSError:
                    pass


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is missing!")

    threading.Thread(target=start_health_server, daemon=True).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .base_url("http://127.0.0.1:8081/bot")
        .base_file_url("http://127.0.0.1:8081/file/bot")
        .local_mode(True)
        .read_timeout(600)
        .write_timeout(600)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_cookies_upload))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_callback, pattern=r"^dl\|"))

    print("Bot is polling via Local Bot API Server on 127.0.0.1:8081...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
