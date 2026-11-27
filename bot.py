import glob
import logging
import os
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import telebot
from flask import Flask
from telebot import types
import yt_dlp

# ---------------------------------------------------------------------------
# Configuration & Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("MediaDownloaderBot")


def load_dotenv_if_exists(env_path: str = ".env") -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as env_file:
        for raw_line in env_file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv_if_exists()

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN environment variable is missing. "
        "Set BOT_TOKEN before starting the bot."
    )

PORT = int(os.environ.get("PORT", 8080))
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB Telegram Bot API limit

COOKIE_PATHS = (
    "/etc/secrets/cookies.txt",  # Render Secret Files
    os.path.join(os.getcwd(), "cookies.txt"),  # Local / private repo
)

URL_REGEX = re.compile(r"https?://[^\s]+", re.IGNORECASE)

# Thread pool for concurrent downloads without blocking Telegram polling
download_executor = ThreadPoolExecutor(max_workers=4)

# Thread-safe URL store keyed by (chat_id, bot_prompt_message_id)
url_store: dict[tuple[int, int], str] = {}
url_store_lock = threading.Lock()

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ---------------------------------------------------------------------------
# Flask Keep-Alive Server (for Render / Koyeb 24/7 Free Hosting)
# ---------------------------------------------------------------------------
app = Flask(__name__)


@app.route("/", methods=["GET", "HEAD"])
def health_check() -> tuple[str, int]:
    """Health-check endpoint for Render/Koyeb and UptimeRobot."""
    return "Bot is running 24/7!", 200


def run_keep_alive() -> None:
    """Run Flask web server in a background daemon thread."""
    # Disable Werkzeug's reloader and reduce noisy request logs
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logger.info("Starting Flask keep-alive server on 0.0.0.0:%s", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------
class FileTooLargeError(Exception):
    """Raised when a downloaded or target media file exceeds Telegram's 50MB limit."""


def get_cookie_file() -> Optional[str]:
    """Return a usable cookies.txt path, copying read-only Render secrets to /tmp."""
    for path in COOKIE_PATHS:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            if path.startswith("/etc/secrets/"):
                tmp_cookie = "/tmp/cookies.txt"
                try:
                    shutil.copyfile(path, tmp_cookie)
                    return tmp_cookie
                except OSError as exc:
                    logger.warning("Could not copy %s to /tmp: %s", path, exc)
            return path
    return None


def cleanup_files(prefix: str) -> None:
    """Remove all temporary files matching the request's unique prefix."""
    for file_path in glob.glob(f"{prefix}*"):
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
                logger.info("Deleted temporary file: %s", file_path)
        except OSError as exc:
            logger.warning("Failed to delete %s: %s", file_path, exc)


def build_quality_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline keyboard with MP4 quality options and MP3 audio option."""
    markup = types.InlineKeyboardMarkup(row_width=3)
    btn_360 = types.InlineKeyboardButton("🎬 360p", callback_data="dl:360")
    btn_720 = types.InlineKeyboardButton("🎬 720p", callback_data="dl:720")
    btn_1080 = types.InlineKeyboardButton("🎬 1080p", callback_data="dl:1080")
    btn_mp3 = types.InlineKeyboardButton("🎵 សំឡេង (MP3)", callback_data="dl:mp3")

    markup.row(btn_360, btn_720, btn_1080)
    markup.row(btn_mp3)
    return markup


def build_ydl_options(mode: str, output_prefix: str) -> dict:
    """Construct yt-dlp options for the requested video resolution or MP3 audio."""
    common_opts: dict = {
        "outtmpl": f"{output_prefix}.%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "max_filesize": MAX_FILE_SIZE,
        "retries": 3,
        "fragment_retries": 3,
    }

    if shutil.which("deno"):
        common_opts["js_runtimes"] = {"deno": {}}
    elif shutil.which("node"):
        common_opts["js_runtimes"] = {"node": {}}
    common_opts["remote_components"] = ["ejs:github"]

    cookie_file = get_cookie_file()
    if cookie_file:
        common_opts["cookiefile"] = cookie_file
        logger.debug("Using cookies from: %s", cookie_file)

    if mode == "mp3":
        common_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    else:
        height = int(mode)
        common_opts.update(
            {
                "format": (
                    f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={height}]+bestaudio/"
                    f"best[height<={height}]/best"
                ),
                "merge_output_format": "mp4",
            }
        )

    return common_opts


def find_downloaded_file(output_prefix: str, expected_ext: str) -> Optional[str]:
    """Locate the final processed media file on disk."""
    exact_path = f"{output_prefix}.{expected_ext}"
    if os.path.isfile(exact_path):
        return exact_path

    candidates = [
        p
        for p in glob.glob(f"{output_prefix}.*")
        if not p.endswith((".part", ".ytdl", ".temp"))
    ]
    return candidates[0] if candidates else None


def safe_edit_message(chat_id: int, message_id: int, text: str) -> None:
    """Edit a Telegram message while ignoring harmless 'not modified' errors."""
    try:
        bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id)
    except telebot.apihelper.ApiTelegramException as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Could not edit status message: %s", exc)


def process_download(
    chat_id: int,
    status_message_id: int,
    url: str,
    mode: str,
) -> None:
    """Download media with yt-dlp, enforce 50MB limit, send to user, and clean up."""
    unique_prefix = f"download_{chat_id}_{status_message_id}"
    expected_ext = "mp3" if mode == "mp3" else "mp4"
    ydl_opts = build_ydl_options(mode, unique_prefix)

    try:
        safe_edit_message(
            chat_id,
            status_message_id,
            "⏳ <b>កំពុងទាញយក និងដំណើរការ...</b>",
        )

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if info is None:
            raise RuntimeError("Could not extract media information from URL.")

        # If yt-dlp skipped download due to max_filesize, file won't exist
        file_path = find_downloaded_file(unique_prefix, expected_ext)
        if not file_path:
            raise FileTooLargeError(
                "The requested file exceeds Telegram's 50MB limit or could not be saved."
            )

        file_size = os.path.getsize(file_path)
        if file_size > MAX_FILE_SIZE:
            raise FileTooLargeError(
                f"File size ({file_size / (1024 * 1024):.1f} MB) exceeds Telegram's 50MB limit."
            )

        title = info.get("title", "Downloaded Media")
        safe_edit_message(
            chat_id,
            status_message_id,
            "📤 <b>កំពុងផ្ញើទៅកាន់ Telegram...</b>",
        )

        with open(file_path, "rb") as media_file:
            if mode == "mp3":
                bot.send_chat_action(chat_id, "upload_audio")
                bot.send_audio(
                    chat_id=chat_id,
                    audio=media_file,
                    title=title[:64],
                    caption=f"🎵 <b>{telebot.util.escape(title)}</b>",
                    timeout=120,
                )
            else:
                bot.send_chat_action(chat_id, "upload_video")
                bot.send_video(
                    chat_id=chat_id,
                    video=media_file,
                    supports_streaming=True,
                    caption=f"🎬 <b>{telebot.util.escape(title)}</b> ({mode}p)",
                    timeout=120,
                )

        # Remove the status message once the media is delivered
        try:
            bot.delete_message(chat_id, status_message_id)
        except telebot.apihelper.ApiTelegramException:
            pass

    except FileTooLargeError:
        logger.info("File exceeded 50MB limit for chat_id=%s, mode=%s", chat_id, mode)
        safe_edit_message(
            chat_id,
            status_message_id,
            "⚠️ <b>ឯកសារមានទំហំធំពេក (លើសកំណត់ 50MB)</b>\n\n"
            "Telegram Bot អាចផ្ញើឯកសារបានត្រឹមតែ <b>50 MB</b> ប៉ុណ្ណោះ។\n"
            "សូមជ្រើសរើសកម្រិតគុណភាពទាបជាងនេះ (ឧទាហរណ៍ <b>360p</b> ឬ <b>720p</b>) "
            "ឬជ្រើសរើស <b>🎵 សំឡេង (MP3)</b>។",
        )
    except yt_dlp.utils.DownloadError as exc:
        err_msg = str(exc)
        logger.error("yt-dlp DownloadError for %s: %s", url, err_msg)
        if "File is larger than max-filesize" in err_msg:
            safe_edit_message(
                chat_id,
                status_message_id,
                "⚠️ <b>ឯកសារមានទំហំធំពេក (លើសកំណត់ 50MB)</b>\n\n"
                "ឯកសារនេះលើសពីកំណត់ទំហំ <b>50 MB</b> របស់ Telegram។\n"
                "សូមជ្រើសរើសកម្រិតគុណភាពទាបជាងនេះ (ឧទាហរណ៍ <b>360p</b> ឬ <b>720p</b>) "
                "ឬ <b>🎵 សំឡេង (MP3)</b>។",
            )
        elif "not a bot" in err_msg.lower() or "confirm you" in err_msg.lower():
            safe_edit_message(
                chat_id,
                status_message_id,
                "⚠️ <b>YouTube Blocked Server IP (Bot Check)</b>\n\n"
                "YouTube is requiring cookies on this cloud server.\n"
                "Please add/update <code>cookies.txt</code> in Render <b>Environment → Secret Files</b>.",
            )
        else:
            safe_edit_message(
                chat_id,
                status_message_id,
                "❌ <b>ទាញយកមិនបានសម្រេច</b>\n\n"
                "មិនអាចទាញយកតំណភ្ជាប់នេះបានទេ។ សូមពិនិត្យមើលថា Link ជាសាធារណៈ និងគាំទ្រដោយប្រព័ន្ធ "
                "(YouTube, Facebook, TikTok)។",
            )
    except Exception as exc:
        logger.exception("Unexpected error processing %s: %s", url, exc)
        safe_edit_message(
            chat_id,
            status_message_id,
            "❌ <b>មានបញ្ហាមិនរំពឹងទុកបានកើតឡើង។</b> សូមព្យាយាមម្តងទៀតនៅពេលក្រោយ។",
        )
    finally:
        cleanup_files(unique_prefix)


# ---------------------------------------------------------------------------
# Telegram Bot Handlers
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["start", "help"])
def handle_start(message: types.Message) -> None:
    """Welcome message explaining how to use the bot."""
    welcome_text = (
        "👋 <b>សូមស្វាគមន៍មកកាន់ Snnheng Bot ទាញយកវីដេអូ និងសំឡេង!</b>\n\n"
        "ខ្ញុំអាចជួយទាញយកវីដេអូ និងសំឡេងពី <b>YouTube</b>, <b>Facebook</b> និង <b>TikTok</b>។\n\n"
        "<b>របៀបប្រើប្រាស់៖</b>\n"
        "1️⃣ ផ្ញើតំណភ្ជាប់ (Link) ដែលត្រឹមត្រូវ ដែលចាប់ផ្តើមដោយ <code>http://</code> ឬ <code>https://</code> មកកាន់ខ្ញុំ។\n"
        "2️⃣ ជ្រើសរើសកម្រិតគុណភាពវីដេអូដែលអ្នកចង់បាន (<b>360p</b>, <b>720p</b>, <b>1080p</b>) "
        "ឬ <b>សំឡេង (MP3)</b>។\n"
        "3️⃣ រង់ចាំមួយភ្លែត ខណៈពេលដែលខ្ញុំដំណើរការ និងផ្ញើឯកសារជូនអ្នក!\n\n"
        "<i>ចំណាំ៖ Telegram កំណត់ទំហំឯកសារដែល Bot អាចផ្ញើបានត្រឹម 50 MB ប៉ុណ្ណោះ។ "
        "សម្រាប់វីដេអូដែលមានរយៈពេលវែង សូមជ្រើសរើស 360p, 720p ឬ MP3។</i>"
    )
    bot.reply_to(message, welcome_text)


@bot.message_handler(func=lambda msg: bool(msg.text and URL_REGEX.search(msg.text)))
def handle_url(message: types.Message) -> None:
    """Detect URLs and present inline format/quality selection buttons."""
    match = URL_REGEX.search(message.text or "")
    if not match:
        return

    url = match.group(0).strip()
    sent = bot.reply_to(
        message,
        "🔗 <b>រកឃើញតំណភ្ជាប់!</b>\nសូមជ្រើសរើសទម្រង់ដែលអ្នកចង់បានខាងក្រោម៖",
        reply_markup=build_quality_keyboard(),
    )

    with url_store_lock:
        url_store[(sent.chat.id, sent.message_id)] = url


@bot.message_handler(func=lambda msg: True)
def handle_fallback(message: types.Message) -> None:
    """Prompt users who send non-URL text."""
    bot.reply_to(
        message,
        "សូមផ្ញើតំណភ្ជាប់វីដេអូដែលត្រឹមត្រូវ ដែលចាប់ផ្តើមដោយ <code>http://</code> ឬ <code>https://</code> "
        "(YouTube, Facebook ឬ TikTok)។",
    )


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("dl:"))
def handle_download_callback(call: types.CallbackQuery) -> None:
    """Handle inline button clicks for video quality or MP3 audio."""
    mode = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id
    message_id = call.message.message_id

    with url_store_lock:
        url = url_store.pop((chat_id, message_id), None)

    # Fallback: extract URL from the original user message if bot restarted
    if not url and call.message.reply_to_message and call.message.reply_to_message.text:
        match = URL_REGEX.search(call.message.reply_to_message.text)
        if match:
            url = match.group(0).strip()

    if not url:
        bot.answer_callback_query(
            call.id,
            "ផុតកំណត់ហើយ។ សូមផ្ញើតំណភ្ជាប់ម្តងទៀត។",
            show_alert=True,
        )
        return

    bot.answer_callback_query(call.id, "កំពុងចាប់ផ្តើមទាញយក...")
    download_executor.submit(process_download, chat_id, message_id, url, mode)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    cookie_path = get_cookie_file()
    if cookie_path:
        logger.info("Loaded YouTube cookies from %s", cookie_path)
    else:
        logger.info("No cookies.txt found; proceeding without cookies.")

    keep_alive_thread = threading.Thread(target=run_keep_alive, daemon=True)
    keep_alive_thread.start()

    logger.info("Starting Telegram bot polling...")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
