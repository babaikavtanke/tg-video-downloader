import os
import re
import uuid
import glob
import shutil
import asyncio
import threading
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
# Render Free Tier has 512 MB RAM and shared ephemeral disk; 350 MB keeps it from crashing
MAX_FILE_SIZE_MB = int(os.environ.get("MAX_FILE_SIZE_MB", "350"))

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
url_cache = {}
download_semaphore = asyncio.Semaphore(1)  # 1 download at a time to protect 512MB RAM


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
                candidate = resp.json()["choices"][0]["message"]["content"].strip()
                if candidate.startswith(("http://", "https://")):
                    return candidate
        except Exception:
            pass
    return None


# --- Telegram Handlers ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cookie_status = "✅ Loaded" if os.path.exists(COOKIES_FILE) else "🤖 Auto PO-Token Mode"
    await update.message.reply_text(
        f"👋 Send me a video link from YouTube, TikTok, Instagram, X, or any supported site!\n\n"
        f"• **Max Upload Limit:** {MAX_FILE_SIZE_MB} MB (Local Bot API active)\n"
        f"• **Auth Status:** {cookie_status}\n"
        f"• To upload or refresh a `cookies.txt` file directly in Telegram, send the file with the caption `/setcookies`.",
        parse_mode="Markdown",
    )


async def handle_cookies_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    caption = (update.message.caption or "").strip()
    if not doc:
        return

    if caption == "/setcookies" or (doc.file_name and "cookie" in doc.file_name.lower()):
        tg_file = await context.bot.get_file(doc.file_id)
        # In --local mode, file_path is already a local path on disk, or we can download it
        if tg_file.file_path and os.path.exists(tg_file.file_path):
            shutil.copy(tg_file.file_path, COOKIES_FILE)
        else:
            await tg_file.download_to_drive(COOKIES_FILE)
        await update.message.reply_text("✅ `cookies.txt` updated! Future downloads will use it.", parse_mode="Markdown")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = await extract_url_from_text(update.message.text or "")
    if not url:
        await update.message.reply_text("Please send a valid link starting with http:// or https://")
        return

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
        # Point yt-dlp to the local automatic PO-Token server on port 4416
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
            "youtube": {"player_client": ["mweb", "web", "tv"]},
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

    matches = glob.glob(f"{output_base}.*")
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

            # Because local_mode=True is enabled, passing open(file_path, 'rb') or file_path works smoothly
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
                f"❌ Download failed:\n`{str(e)[:300]}`\n\n"
                "Tip: If YouTube blocked this datacenter IP, send a `cookies.txt` file to the bot with caption `/setcookies`.",
                parse_mode="Markdown",
            )
        finally:
            for f in glob.glob(f"{output_base}*"):
                try:
                    os.remove(f)
                except OSError:
                    pass


async def post_init(application: Application):
    # Log out from public api.telegram.org once if needed; ignore if already running on local server
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            await client.get(f"http://127.0.0.1:8081/bot{BOT_TOKEN}/getMe")
    except Exception as e:
        print(f"Warning checking local API: {e}")


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is missing!")

    threading.Thread(target=start_health_server, daemon=True).start()

    # Point python-telegram-bot to our internal Local Bot API server on port 8081
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .base_url("http://127.0.0.1:8081/bot")
        .base_file_url("http://127.0.0.1:8081/file/bot")
        .local_mode(True)
        .read_timeout(600)
        .write_timeout(600)
        .post_init(post_init)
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