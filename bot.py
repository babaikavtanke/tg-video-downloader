import os
import re
import uuid
import glob
import shutil
import asyncio
import threading
from http.cookiejar import MozillaCookieJar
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
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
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


# --- Helper: Resolve Yandex / ya.ru Video Preview Links ---
def is_yandex_video_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    return (
        ("yandex." in host or host == "ya.ru" or host.endswith(".ya.ru"))
        and "/video/" in parsed.path
    )


async def resolve_yandex_preview(url: str) -> str:
    """
    Normalizes ya.ru/video/preview/<id> to yandex.ru/video/preview/<id>
    and attempts to extract direct stream or third-party embed URLs.
    """
    # Normalize ya.ru -> yandex.ru so yt-dlp's built-in YandexVideoPreviewIE recognizes it
    normalized_url = re.sub(
        r"^https?://(?:www\.)?ya\.ru/",
        "https://yandex.ru/",
        url,
        flags=re.IGNORECASE,
    )

    parsed = urlparse(normalized_url)
    qs = parse_qs(parsed.query)
    for key in ("url", "source", "video_url"):
        if key in qs and qs[key][0].startswith(("http://", "https://")):
            return unquote(qs[key][0])

    # Load cookies.txt into httpx if present (helps bypass Yandex SmartCaptcha)
    cookie_jar = None
    if os.path.exists(COOKIES_FILE):
        try:
            cj = MozillaCookieJar(COOKIES_FILE)
            cj.load(ignore_discard=True, ignore_expires=True)
            cookie_jar = cj
        except Exception:
            cookie_jar = None

    try:
        async with httpx.AsyncClient(
            headers=BROWSER_HEADERS,
            cookies=cookie_jar,
            follow_redirects=True,
            timeout=15,
        ) as client:
            resp = await client.get(normalized_url)
            html = resp.text.replace("\\u0026", "&").replace("\\/", "/")

            # 1. Check for direct Yandex HLS stream (.m3u8)
            m3u8_match = re.search(
                r'(https://strm\.yandex\.ru/[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*)',
                html,
            )
            if m3u8_match:
                return m3u8_match.group(1)

            # 2. Check for frontend.vh.yandex.ru player URL
            vh_match = re.search(
                r'(https://frontend\.vh\.yandex\.ru/player/[a-zA-Z0-9_-]+)',
                html,
            )
            if vh_match:
                return vh_match.group(1)

            # 3. Check for embedded third-party video URLs (YouTube, VK, OK.ru, Rutube, Dzen, Mail.ru)
            ext_match = re.search(
                r'(https?://(?:www\.|m\.)?(?:youtube\.com/watch\?[^\s"\'<>\\]+|youtu\.be/[^\s"\'<>\\]+|vk\.com/video[^\s"\'<>\\]+|vkvideo\.ru/video[^\s"\'<>\\]+|ok\.ru/video/[^\s"\'<>\\]+|rutube\.ru/video/[^\s"\'<>\\]+|dzen\.ru/video/watch/[^\s"\'<>\\]+))',
                html,
            )
            if ext_match:
                return ext_match.group(1)
    except Exception:
        pass

    # Fallback to normalized https://yandex.ru/video/preview/... for yt-dlp's native extractor
    return normalized_url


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
        f"Send me a video link from YouTube, Yandex Preview (ya.ru / yandex.ru), TikTok, Instagram, X, or any supported site!\n\n"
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

    if is_yandex_video_url(url):
        url = await resolve_yandex_preview(url)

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
