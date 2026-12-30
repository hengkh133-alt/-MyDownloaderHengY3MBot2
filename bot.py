import asyncio
import base64
import glob
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import parse_qsl

import edge_tts
import qrcode
import requests
import telebot
import yt_dlp
from flask import Flask, jsonify, request, send_from_directory
from google import genai
from google.genai import types as genai_types
from PIL import Image
from telebot import types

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

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = "gemini-2.5-flash"

PORT = int(os.environ.get("PORT", 8080))
WEBAPP_URL = (
    os.environ.get("WEBAPP_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    or "https://telegram-media-bot-ivkv.onrender.com"
).rstrip("/")
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB Telegram Bot API limit
TELEGRAM_MAX_TEXT = 4000

COOKIE_PATHS = (
    "/etc/secrets/cookies.txt",  # Render Secret Files
    os.path.join(os.getcwd(), "cookies.txt"),  # Local / private repo
)
PROXY_URL = (
    os.environ.get("YTDLP_PROXY", "").strip()
    or os.environ.get("PROXY_URL", "").strip()
)
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = (
    os.environ.get("RAPIDAPI_HOST", "").strip()
    or "ytstream-download-youtube-videos.p.rapidapi.com"
)
RAPIDAPI_MP3_HOST = (
    os.environ.get("RAPIDAPI_MP3_HOST", "").strip()
    or "youtube-mp36.p.rapidapi.com"
)

URL_REGEX = re.compile(r"https?://[^\s]+", re.IGNORECASE)
YOUTUBE_ID_REGEX = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|embed/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
SPOTIFY_URL_REGEX = re.compile(
    r"https?://(?:open\.spotify\.com/(?:intl-[a-z-]+/)?track/[A-Za-z0-9]+|spotify\.link/[A-Za-z0-9]+)",
    re.IGNORECASE,
)

# Menu button labels (3x2 persistent Main Menu + Back button)
BTN_DOWNLOAD = "🎬 Download Video/MP3"
BTN_AI = "🤖 AI Chat & Translate"
BTN_OCR = "📝 Photo to Text (OCR)"
BTN_PDF = "📄 Image to PDF"
BTN_TTS = "🗣️ Text to Voice (MP3)"
BTN_QR_SHORT = "🛠️ QR & Short Link"
BTN_BACK_MENU = "🔙 Back to Main Menu"
BTN_HOME_MENU = "🏠 Main Menu"

MAIN_MENU_BUTTONS = {
    BTN_DOWNLOAD,
    BTN_AI,
    BTN_OCR,
    BTN_PDF,
    BTN_TTS,
    BTN_QR_SHORT,
}

TTS_VOICES = {
    "km-KH-SreymomNeural": "🇰🇭 Khmer Female (Sreymom)",
    "km-KH-PisethNeural": "🇰🇭 Khmer Male (Piseth)",
    "en-US-JennyNeural": "🇺🇸 English Female (Jenny)",
}
DEFAULT_TTS_VOICE = "km-KH-SreymomNeural"

# Shared thread pool (4 workers keeps memory usage well within 512MB RAM)
task_executor = ThreadPoolExecutor(max_workers=4)

# Thread-safe state stores
url_store: dict[tuple[int, int], str] = {}
url_store_lock = threading.Lock()

user_mode: dict[int, Optional[str]] = {}
user_tts_voice: dict[int, str] = {}
user_state_lock = threading.Lock()

_gemini_client: Optional[genai.Client] = None
_gemini_lock = threading.Lock()

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ---------------------------------------------------------------------------
# Flask Keep-Alive Server (for Render / Koyeb 24/7 Free Hosting)
# ---------------------------------------------------------------------------
app = Flask(__name__)


@app.route("/", methods=["GET", "HEAD"])
def health_check() -> tuple[str, int]:
    """Health-check endpoint for Render/Koyeb and UptimeRobot."""
    return "Bot is running 24/7!", 200


def verify_telegram_init_data(init_data: str) -> Optional[dict]:
    """Validate Telegram WebApp initData signature and return parsed user dict."""
    if not init_data:
        return None
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(
        b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        return None
    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except json.JSONDecodeError:
        return None


@app.route("/webapp", methods=["GET"])
def serve_webapp():
    """Serve the Telegram Mini App frontend."""
    webapp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")
    return send_from_directory(webapp_dir, "index.html")


@app.route("/api/download", methods=["POST"])
def api_download():
    """Queue a media download from the Mini App and deliver it to the user's Telegram chat."""
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("initData", ""))
    if not user or "id" not in user:
        return jsonify({"error": "Unauthorized Telegram session"}), 401
    url = (data.get("url") or "").strip()
    mode = str(data.get("mode") or "720")
    if not URL_REGEX.match(url):
        return jsonify({"error": "Invalid URL"}), 400
    if mode not in VALID_DOWNLOAD_MODES:
        return jsonify({"error": "Invalid format mode"}), 400
    chat_id = int(user["id"])
    status_msg = bot.send_message(
        chat_id,
        f"⏳ <b>កំពុងទាញយកតាម Mini App ({mode})...</b>",
    )
    task_executor.submit(process_download, chat_id, status_msg.message_id, url, mode)
    return jsonify({"message": "កំពុងទាញយក! ឯកសារនឹងផ្ញើចូលក្នុង Telegram Chat របស់អ្នក។"})


@app.route("/api/ai", methods=["POST"])
def api_ai():
    """Run Gemini AI Chat or Translation directly for the Mini App."""
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("initData", ""))
    if not user:
        return jsonify({"error": "Unauthorized Telegram session"}), 401
    text = (data.get("text") or "").strip()
    mode = str(data.get("mode") or "ai_chat")
    if not text:
        return jsonify({"error": "Text is required"}), 400
    client = get_gemini_client()
    if client is None:
        return jsonify({"error": "GEMINI_API_KEY is not configured"}), 503
    if mode == "translate_km":
        prompt = f"Translate accurately and naturally into Khmer:\n\n{text}"
    elif mode == "translate_en":
        prompt = f"Translate accurately and naturally into English:\n\n{text}"
    else:
        prompt = (
            "You are a helpful bilingual assistant (Khmer and English). "
            f"Reply in the same language:\n\n{text}"
        )
    try:
        response = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        return jsonify({"result": (response.text or "").strip() or "No response"})
    except Exception as exc:
        logger.exception("Mini App AI error: %s", exc)
        return jsonify({"error": "AI request failed"}), 500


@app.route("/api/tts", methods=["POST"])
def api_tts():
    """Generate Edge-TTS MP3 from the Mini App and send it to the user's Telegram chat."""
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("initData", ""))
    if not user or "id" not in user:
        return jsonify({"error": "Unauthorized Telegram session"}), 401
    text = (data.get("text") or "").strip()
    voice = str(data.get("voice") or DEFAULT_TTS_VOICE)
    if not text:
        return jsonify({"error": "Text is required"}), 400
    if voice not in TTS_VOICES:
        voice = DEFAULT_TTS_VOICE
    chat_id = int(user["id"])
    status_msg = bot.send_message(chat_id, "🗣️ <b>កំពុងបង្កើតសំឡេង MP3 តាម Mini App...</b>")
    task_executor.submit(process_text_to_voice, chat_id, status_msg.message_id, text, voice)
    return jsonify({"message": "បានបញ្ជូន! សំឡេង MP3 នឹងផ្ញើចូលក្នុង Telegram Chat របស់អ្នក។"})


@app.route("/api/qr", methods=["POST"])
def api_qr():
    """Generate a QR Code PNG data URL for the Mini App."""
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("initData", ""))
    if not user:
        return jsonify({"error": "Unauthorized Telegram session"}), 401
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Text is required"}), 400
    qr = qrcode.QRCode(box_size=8, border=3)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return jsonify({"image": f"data:image/png;base64,{b64}"})


@app.route("/api/shorten", methods=["POST"])
def api_shorten():
    """Shorten a URL via is.gd for the Mini App."""
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("initData", ""))
    if not user:
        return jsonify({"error": "Unauthorized Telegram session"}), 401
    url = (data.get("url") or "").strip()
    if not URL_REGEX.match(url):
        return jsonify({"error": "Invalid URL"}), 400
    try:
        resp = requests.get(
            "https://is.gd/create.php",
            params={"format": "simple", "url": url},
            timeout=10,
        )
        if resp.status_code == 200 and resp.text.startswith("http"):
            return jsonify({"short_url": resp.text.strip()})
        return jsonify({"error": "Could not shorten URL"}), 502
    except Exception as exc:
        logger.warning("Mini App shorten error: %s", exc)
        return jsonify({"error": "Shorten service unavailable"}), 502


def run_keep_alive() -> None:
    """Run Flask web server in a background daemon thread."""
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logger.info("Starting Flask keep-alive server on 0.0.0.0:%s", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


# ---------------------------------------------------------------------------
# State & Client Helpers
# ---------------------------------------------------------------------------
class FileTooLargeError(Exception):
    """Raised when a downloaded or target media file exceeds Telegram's 50MB limit."""


class DirectDownloadLink(Exception):
    """Raised when a server IP cannot fetch a third-party link directly, so we deliver the link to the user."""

    def __init__(self, url: str, title: str, is_audio: bool = True) -> None:
        super().__init__(title)
        self.url = url
        self.title = title
        self.is_audio = is_audio


def get_user_mode(user_id: int) -> Optional[str]:
    """Return the active tool mode for a user/chat."""
    with user_state_lock:
        return user_mode.get(user_id)


def set_user_mode(user_id: int, mode: Optional[str]) -> None:
    """Set or clear the active tool mode for a user/chat."""
    with user_state_lock:
        if mode is None:
            user_mode.pop(user_id, None)
        else:
            user_mode[user_id] = mode


def get_user_voice(user_id: int) -> str:
    """Return the selected edge-tts voice for a user/chat."""
    with user_state_lock:
        return user_tts_voice.get(user_id, DEFAULT_TTS_VOICE)


def set_user_voice(user_id: int, voice: str) -> None:
    """Store the selected edge-tts voice for a user/chat."""
    with user_state_lock:
        user_tts_voice[user_id] = voice


def get_gemini_client() -> Optional[genai.Client]:
    """Return a lazily initialized Gemini client, or None if GEMINI_API_KEY is unset."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or GEMINI_API_KEY
    if not api_key:
        return None
    with _gemini_lock:
        global _gemini_client
        if _gemini_client is None:
            _gemini_client = genai.Client(api_key=api_key)
        return _gemini_client


def remove_file_safely(file_path: Optional[str]) -> None:
    """Delete a single temporary file if it exists."""
    if not file_path:
        return
    try:
        if os.path.isfile(file_path):
            os.remove(file_path)
            logger.info("Deleted temporary file: %s", file_path)
    except OSError as exc:
        logger.warning("Failed to delete %s: %s", file_path, exc)


def cleanup_files(prefix: str) -> None:
    """Remove all temporary files matching the request's unique prefix."""
    for file_path in glob.glob(f"{prefix}*"):
        remove_file_safely(file_path)


def send_long_message(
    chat_id: int,
    text: str,
    reply_to_message_id: Optional[int] = None,
    parse_mode: Optional[str] = "HTML",
) -> None:
    """Send text safely within Telegram's 4096-character limit."""
    chunks = [
        text[i : i + TELEGRAM_MAX_TEXT]
        for i in range(0, len(text), TELEGRAM_MAX_TEXT)
    ] or [""]
    for idx, chunk in enumerate(chunks):
        bot.send_message(
            chat_id=chat_id,
            text=chunk,
            reply_to_message_id=reply_to_message_id if idx == 0 else None,
            parse_mode=parse_mode,
        )


def safe_edit_message(
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[types.InlineKeyboardMarkup] = None,
) -> None:
    """Edit a Telegram message while ignoring harmless 'not modified' errors."""
    try:
        bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
        )
    except telebot.apihelper.ApiTelegramException as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Could not edit status message: %s", exc)


# ---------------------------------------------------------------------------
# Keyboard Builders
# ---------------------------------------------------------------------------
def build_main_menu_keyboard() -> types.ReplyKeyboardMarkup:
    """Build the persistent 3x2 Main Menu ReplyKeyboardMarkup."""
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.row(types.KeyboardButton(BTN_DOWNLOAD), types.KeyboardButton(BTN_AI))
    markup.row(types.KeyboardButton(BTN_OCR), types.KeyboardButton(BTN_PDF))
    markup.row(types.KeyboardButton(BTN_TTS), types.KeyboardButton(BTN_QR_SHORT))
    return markup


def build_back_keyboard() -> types.ReplyKeyboardMarkup:
    """Build a single-button persistent keyboard to return to Main Menu."""
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.row(types.KeyboardButton(BTN_BACK_MENU))
    return markup


VALID_DOWNLOAD_MODES = {
    "360",
    "720",
    "1080",
    "mp3",
    "mp3_128",
    "mp3_192",
    "mp3_256",
    "mp3_320",
}


def _is_audio_mode(mode: str) -> bool:
    """Return True if the requested download mode is an MP3 audio bitrate."""
    return mode == "mp3" or mode.startswith("mp3_")


def _mp3_bitrate(mode: str) -> str:
    """Extract the preferred MP3 bitrate (kbps) for FFmpegExtractAudio."""
    return mode.split("_", 1)[1] if mode.startswith("mp3_") else "192"


def build_quality_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline keyboard with MP4 quality options and MP3 audio bitrates."""
    markup = types.InlineKeyboardMarkup(row_width=3)
    markup.row(
        types.InlineKeyboardButton("🎬 360p", callback_data="dl:360"),
        types.InlineKeyboardButton("🎬 720p", callback_data="dl:720"),
        types.InlineKeyboardButton("🎬 1080p", callback_data="dl:1080"),
    )
    markup.row(
        types.InlineKeyboardButton("🎵 MP3 128k", callback_data="dl:mp3_128"),
        types.InlineKeyboardButton("🎵 MP3 192k", callback_data="dl:mp3_192"),
    )
    markup.row(
        types.InlineKeyboardButton("🎵 MP3 256k", callback_data="dl:mp3_256"),
        types.InlineKeyboardButton("🎵 MP3 320k", callback_data="dl:mp3_320"),
    )
    return markup


def build_spotify_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline keyboard with MP3 bitrate options for Spotify tracks."""
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("🎵 MP3 128k", callback_data="dl:mp3_128"),
        types.InlineKeyboardButton("🎵 MP3 192k", callback_data="dl:mp3_192"),
    )
    markup.row(
        types.InlineKeyboardButton("🎵 MP3 256k", callback_data="dl:mp3_256"),
        types.InlineKeyboardButton("🎵 MP3 320k", callback_data="dl:mp3_320"),
    )
    return markup


def build_ai_submenu_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline sub-menu for AI Chat & Translate modes."""
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(
            "💬 AI Chat (សួរឆ្លើយ AI)", callback_data="mode:ai_chat"
        ),
        types.InlineKeyboardButton(
            "🇰🇭 Translate to Khmer (បកប្រែជាខ្មែរ)", callback_data="mode:translate_km"
        ),
        types.InlineKeyboardButton(
            "🇺🇸 Translate to English (បកប្រែជាអង់គ្លេស)",
            callback_data="mode:translate_en",
        ),
    )
    return markup


def build_tts_voice_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline voice selector for Text to Voice (MP3)."""
    markup = types.InlineKeyboardMarkup(row_width=1)
    for voice_id, label in TTS_VOICES.items():
        markup.add(types.InlineKeyboardButton(label, callback_data=f"tts:{voice_id}"))
    return markup


def build_qr_short_submenu_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline sub-menu for QR Code & Short Link."""
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("📱 Create QR Code", callback_data="mode:qr"),
        types.InlineKeyboardButton("🔗 Shorten Link", callback_data="mode:shortlink"),
    )
    return markup


# ---------------------------------------------------------------------------
# Tool 1: Video / MP3 Downloader (yt-dlp + cookies.txt + 50MB limit)
# ---------------------------------------------------------------------------
def _decode_env_cookies() -> Optional[str]:
    """Read cookies.txt content from YOUTUBE_COOKIES or COOKIES_TXT env var."""
    raw = (
        os.environ.get("YOUTUBE_COOKIES", "").strip()
        or os.environ.get("COOKIES_TXT", "").strip()
    )
    if not raw:
        return None
    if "# Netscape HTTP Cookie File" not in raw and "\t" not in raw:
        try:
            decoded = base64.b64decode(raw).decode("utf-8", errors="replace").strip()
            if "\t" in decoded or "# Netscape HTTP Cookie File" in decoded:
                raw = decoded
        except Exception:
            pass
    return raw if raw else None


def get_cookie_file(dest_path: Optional[str] = None) -> Optional[str]:
    """Return a writable cookies.txt path from Render secrets, local file, or env var."""
    target = dest_path or "/tmp/cookies.txt"
    for path in COOKIE_PATHS:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            if dest_path or path.startswith("/etc/secrets/"):
                try:
                    shutil.copyfile(path, target)
                    return target
                except OSError as exc:
                    logger.warning("Could not copy %s to %s: %s", path, target, exc)
            return path

    env_cookies = _decode_env_cookies()
    if env_cookies:
        try:
            with open(target, "w", encoding="utf-8") as cookie_out:
                cookie_out.write(env_cookies)
                if not env_cookies.endswith("\n"):
                    cookie_out.write("\n")
            return target
        except OSError as exc:
            logger.warning("Could not write env cookies to %s: %s", target, exc)
    return None


def _is_bot_check_error(err_msg: str) -> bool:
    """Return True when yt-dlp fails due to YouTube bot/cookie verification."""
    lower = err_msg.lower()
    return any(
        marker in lower
        for marker in (
            "not a bot",
            "confirm you",
            "sign in to confirm",
            "cookies are no longer valid",
        )
    )


def build_ydl_options(
    mode: str,
    output_prefix: str,
    cookie_file: Optional[str] = None,
    player_clients: Optional[list[str]] = None,
) -> dict:
    """Construct yt-dlp options for the requested video resolution or MP3 audio."""
    common_opts: dict = {
        "outtmpl": f"{output_prefix}.%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "max_filesize": MAX_FILE_SIZE,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
    }

    if shutil.which("deno"):
        common_opts["js_runtimes"] = {"deno": {}}
    elif shutil.which("node"):
        common_opts["js_runtimes"] = {"node": {}}
    common_opts["remote_components"] = ["ejs:github"]

    if PROXY_URL:
        common_opts["proxy"] = PROXY_URL

    if player_clients:
        common_opts["extractor_args"] = {"youtube": {"player_client": player_clients}}

    if cookie_file:
        common_opts["cookiefile"] = cookie_file
        logger.debug("Using cookies from: %s", cookie_file)

    if _is_audio_mode(mode):
        common_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": _mp3_bitrate(mode),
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


def extract_youtube_id(url: str) -> Optional[str]:
    """Extract the 11-character YouTube video ID from a URL, or return None."""
    match = YOUTUBE_ID_REGEX.search(url or "")
    return match.group(1) if match else None


def is_spotify_url(url: str) -> bool:
    """Return True when the URL is a supported Spotify track link."""
    return bool(SPOTIFY_URL_REGEX.search(url or ""))


def _fetch_spotify_track_info(spotify_url: str) -> tuple[str, str]:
    """Fetch (title, artist) metadata from a public Spotify track page / oEmbed."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    title = ""
    artist = ""
    try:
        resp = requests.get(spotify_url, headers=headers, allow_redirects=True, timeout=15)
        if resp.status_code == 200:
            m_title = re.search(
                r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', resp.text
            ) or re.search(
                r'<meta[^>]+content="([^"]+)"[^>]+property="og:title"', resp.text
            )
            m_desc = re.search(
                r'<meta[^>]+property="og:description"[^>]+content="([^"]+)"', resp.text
            ) or re.search(
                r'<meta[^>]+content="([^"]+)"[^>]+property="og:description"', resp.text
            )
            if m_title:
                title = html.unescape(m_title.group(1)).strip()
            if m_desc:
                desc = html.unescape(m_desc.group(1)).strip()
                artist = desc.split("·")[0].strip()
    except Exception as exc:
        logger.warning("Spotify page fetch failed for %s: %s", spotify_url, exc)

    if not title:
        oembed = requests.get(
            "https://open.spotify.com/oembed",
            params={"url": spotify_url},
            headers=headers,
            timeout=10,
        )
        oembed.raise_for_status()
        title = (oembed.json().get("title") or "").strip()

    if not title:
        raise RuntimeError("Could not read Spotify track title.")
    return title, artist


def resolve_spotify_to_youtube(spotify_url: str) -> tuple[str, str]:
    """Resolve a Spotify track URL to a matching YouTube URL and display title."""
    title, artist = _fetch_spotify_track_info(spotify_url)
    display_title = f"{artist} - {title}" if artist else title
    query = f"{title} {artist} audio".strip()

    video_id: Optional[str] = None
    try:
        with yt_dlp.YoutubeDL(
            {"quiet": True, "extract_flat": True, "noplaylist": True, "socket_timeout": 15}
        ) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)
            entries = (info or {}).get("entries") or []
            if entries and entries[0].get("id"):
                video_id = entries[0]["id"]
    except Exception as exc:
        logger.warning("ytsearch1 failed for Spotify query %r: %s", query, exc)

    if not video_id:
        resp = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        if resp.status_code == 200:
            m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text)
            if m:
                video_id = m.group(1)

    if not video_id:
        raise RuntimeError(f"Could not find YouTube match for Spotify track: {display_title}")

    return f"https://www.youtube.com/watch?v={video_id}", display_title


def _stream_download_url(stream_url: str, dest_path: str, max_bytes: int) -> int:
    """Stream a remote media URL to disk while enforcing a maximum byte limit."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    total = 0
    with requests.get(stream_url, headers=headers, stream=True, timeout=(15, 90)) as resp:
        resp.raise_for_status()
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise FileTooLargeError(
                f"Remote stream size ({int(cl) / (1024 * 1024):.1f} MB) exceeds limit."
            )
        with open(dest_path, "wb") as out_file:
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise FileTooLargeError("Stream exceeded maximum allowed size.")
                out_file.write(chunk)
    return total


def _content_len(fmt: dict) -> int:
    """Parse optional contentLength field from a RapidAPI format entry."""
    raw = fmt.get("contentLength")
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _pick_best_audio_stream(adaptive: list[dict], muxed: list[dict]) -> Optional[dict]:
    """Choose the best audio stream from YTStream adaptiveFormats or formats."""
    audio_streams = [
        f for f in adaptive if f.get("url") and "audio/" in (f.get("mimeType") or "").lower()
    ]
    if audio_streams:
        audio_streams.sort(
            key=lambda f: (
                1 if "audio/mp4" in (f.get("mimeType") or "").lower() else 0,
                int(f.get("bitrate") or 0),
            ),
            reverse=True,
        )
        return audio_streams[0]
    muxed_urls = [f for f in muxed if f.get("url")]
    return muxed_urls[0] if muxed_urls else None


def download_youtube_mp3_via_mp36(
    url: str, mode: str, output_prefix: str
) -> tuple[str, str]:
    """Download YouTube MP3 via RapidAPI youtube-mp36 (non-IP-locked direct MP3 link)."""
    api_key = os.environ.get("RAPIDAPI_KEY", "").strip() or RAPIDAPI_KEY
    mp3_host = os.environ.get("RAPIDAPI_MP3_HOST", "").strip() or RAPIDAPI_MP3_HOST
    if not api_key:
        raise RuntimeError("RAPIDAPI_KEY is not configured.")

    video_id = extract_youtube_id(url)
    if not video_id:
        raise RuntimeError("Not a YouTube URL.")

    data: dict = {}
    for _ in range(6):
        resp = requests.get(
            f"https://{mp3_host}/dl",
            headers={
                "X-RapidAPI-Key": api_key,
                "X-RapidAPI-Host": mp3_host,
            },
            params={"id": video_id},
            timeout=25,
        )
        resp.raise_for_status()
        data = resp.json()
        status = (data.get("status") or "").lower()
        if status == "ok" and data.get("link"):
            break
        if status == "processing":
            time.sleep(2)
            continue
        raise RuntimeError(f"youtube-mp36 returned status={status}: {data.get('msg')}")

    link = (data.get("link") or "").strip()
    if not link:
        raise RuntimeError("youtube-mp36 did not return a download link.")

    filesize = int(data.get("filesize") or 0)
    if filesize > MAX_FILE_SIZE:
        raise FileTooLargeError(
            f"MP3 size ({filesize / (1024 * 1024):.1f} MB) exceeds 50MB limit."
        )

    title = (data.get("title") or "YouTube Audio").strip()
    raw_mp3 = f"{output_prefix}_mp36.mp3"
    out_mp3 = f"{output_prefix}.mp3"
    try:
        _stream_download_url(link, raw_mp3, max_bytes=MAX_FILE_SIZE)
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else 0
        if status_code in (403, 404):
            logger.info(
                "youtube-mp36 CDN blocked server IP (HTTP %s); delivering direct link for %s",
                status_code,
                video_id,
            )
            raise DirectDownloadLink(link, title, is_audio=True) from exc
        raise

    bitrate = _mp3_bitrate(mode)
    if bitrate != "128" and shutil.which("ffmpeg"):
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                raw_mp3,
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{bitrate}k",
                out_mp3,
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode == 0 and os.path.isfile(out_mp3):
            if os.path.getsize(out_mp3) > MAX_FILE_SIZE:
                raise FileTooLargeError("Converted MP3 exceeds 50MB Telegram limit.")
            return out_mp3, title

    os.replace(raw_mp3, out_mp3)
    return out_mp3, title


def download_youtube_via_rapidapi(
    url: str, mode: str, output_prefix: str
) -> tuple[str, str]:
    """Download YouTube video/MP3 using RapidAPI (youtube-mp36 / YTStream) + FFmpeg."""
    if _is_audio_mode(mode):
        try:
            return download_youtube_mp3_via_mp36(url, mode, output_prefix)
        except (FileTooLargeError, DirectDownloadLink):
            raise
        except Exception as mp36_exc:
            logger.warning(
                "youtube-mp36 failed for %s (%s); trying YTStream fallback.",
                url,
                mp36_exc,
            )

    api_key = os.environ.get("RAPIDAPI_KEY", "").strip() or RAPIDAPI_KEY
    api_host = os.environ.get("RAPIDAPI_HOST", "").strip() or RAPIDAPI_HOST
    if not api_key:
        raise RuntimeError("RAPIDAPI_KEY is not configured.")

    video_id = extract_youtube_id(url)
    if not video_id:
        raise RuntimeError("Not a YouTube URL.")

    resp = requests.get(
        f"https://{api_host}/dl",
        headers={
            "X-RapidAPI-Key": api_key,
            "X-RapidAPI-Host": api_host,
        },
        params={"id": video_id},
        timeout=25,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "OK":
        raise RuntimeError(f"RapidAPI returned status={data.get('status')}: {data.get('msg') or data.get('error')}")

    title = (data.get("title") or "YouTube Media").strip()
    muxed = [f for f in (data.get("formats") or []) if isinstance(f, dict) and f.get("url")]
    adaptive = [
        f for f in (data.get("adaptiveFormats") or []) if isinstance(f, dict) and f.get("url")
    ]

    if _is_audio_mode(mode):
        audio_fmt = _pick_best_audio_stream(adaptive, muxed)
        if not audio_fmt:
            raise RuntimeError("No audio stream returned by RapidAPI.")
        raw_audio = f"{output_prefix}_raw_audio.tmp"
        out_mp3 = f"{output_prefix}.mp3"
        _stream_download_url(audio_fmt["url"], raw_audio, max_bytes=MAX_FILE_SIZE * 2)
        bitrate = _mp3_bitrate(mode)
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                raw_audio,
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{bitrate}k",
                out_mp3,
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0 or not os.path.isfile(out_mp3):
            raise RuntimeError(f"FFmpeg MP3 conversion failed: {proc.stderr[-300:]}")
        if os.path.getsize(out_mp3) > MAX_FILE_SIZE:
            raise FileTooLargeError("Converted MP3 exceeds 50MB Telegram limit.")
        return out_mp3, title

    max_height = int(mode)
    out_mp4 = f"{output_prefix}.mp4"

    # Prefer muxed MP4 if it already meets the requested resolution (e.g. 360p or 720p)
    muxed_mp4 = [
        f
        for f in muxed
        if "video/mp4" in (f.get("mimeType") or "").lower()
        and int(f.get("height") or 0) <= max_height
    ]
    muxed_mp4.sort(key=lambda f: (int(f.get("height") or 0), int(f.get("bitrate") or 0)), reverse=True)
    if muxed_mp4 and int(muxed_mp4[0].get("height") or 0) >= max_height:
        _stream_download_url(muxed_mp4[0]["url"], out_mp4, max_bytes=MAX_FILE_SIZE)
        return out_mp4, title

    # Otherwise merge best video-only + audio-only adaptive streams with FFmpeg
    video_candidates = [
        f
        for f in adaptive
        if "video/" in (f.get("mimeType") or "").lower()
        and int(f.get("height") or 0) > 0
        and int(f.get("height") or 0) <= max_height
    ]
    audio_fmt = _pick_best_audio_stream(adaptive, [])
    if video_candidates and audio_fmt:
        video_candidates.sort(
            key=lambda f: (
                int(f.get("height") or 0),
                1 if "video/mp4" in (f.get("mimeType") or "").lower() else 0,
                1 if "avc1" in (f.get("mimeType") or "").lower() else 0,
                int(f.get("bitrate") or 0),
            ),
            reverse=True,
        )
        chosen_video = video_candidates[0]
        est_size = _content_len(chosen_video) + _content_len(audio_fmt)
        if est_size > MAX_FILE_SIZE:
            raise FileTooLargeError(
                f"Estimated video size ({est_size / (1024 * 1024):.1f} MB) exceeds 50MB limit."
            )
        raw_v = f"{output_prefix}_v.tmp"
        raw_a = f"{output_prefix}_a.tmp"
        _stream_download_url(chosen_video["url"], raw_v, max_bytes=MAX_FILE_SIZE)
        _stream_download_url(audio_fmt["url"], raw_a, max_bytes=MAX_FILE_SIZE)
        is_mp4_video = "video/mp4" in (chosen_video.get("mimeType") or "").lower()
        v_codec = "copy" if is_mp4_video else "libx264"
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                raw_v,
                "-i",
                raw_a,
                "-c:v",
                v_codec,
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                out_mp4,
            ],
            capture_output=True,
            text=True,
            timeout=240,
        )
        if proc.returncode != 0 or not os.path.isfile(out_mp4):
            raise RuntimeError(f"FFmpeg video merge failed: {proc.stderr[-300:]}")
        if os.path.getsize(out_mp4) > MAX_FILE_SIZE:
            raise FileTooLargeError("Merged MP4 exceeds 50MB Telegram limit.")
        return out_mp4, title

    # Fallback to any available muxed format
    if muxed_mp4:
        _stream_download_url(muxed_mp4[0]["url"], out_mp4, max_bytes=MAX_FILE_SIZE)
        return out_mp4, title
    if muxed:
        _stream_download_url(muxed[0]["url"], out_mp4, max_bytes=MAX_FILE_SIZE)
        return out_mp4, title

    raise RuntimeError("No downloadable formats returned by RapidAPI.")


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


def process_download(
    chat_id: int,
    status_message_id: int,
    url: str,
    mode: str,
) -> None:
    """Download media with yt-dlp, enforce 50MB limit, send to user, and clean up."""
    unique_prefix = f"download_{chat_id}_{status_message_id}"
    spotify_title_override: Optional[str] = None
    if is_spotify_url(url):
        if not _is_audio_mode(mode):
            mode = "mp3_192"
    expected_ext = "mp3" if _is_audio_mode(mode) else "mp4"
    cookie_file = get_cookie_file(f"{unique_prefix}_cookies.txt")

    attempts: list[tuple[Optional[str], Optional[list[str]]]] = [(cookie_file, None)]
    if cookie_file:
        attempts.append((cookie_file, ["web", "mweb"]))
        attempts.append((None, ["web", "mweb"]))
        attempts.append((None, ["tv_downgraded", "android_vr"]))
    else:
        attempts.append((None, ["web", "mweb"]))
        attempts.append((None, ["android_vr", "tv_downgraded"]))
        attempts.append((None, ["mweb"]))

    try:
        if is_spotify_url(url):
            safe_edit_message(
                chat_id,
                status_message_id,
                "🎧 <b>កំពុងស្វែងរកបទចម្រៀង Spotify...</b>",
            )
            url, spotify_title_override = resolve_spotify_to_youtube(url)
            logger.info("Resolved Spotify track to %s (%s)", url, spotify_title_override)

        safe_edit_message(
            chat_id,
            status_message_id,
            "⏳ <b>កំពុងទាញយក និងដំណើរការ...</b>",
        )

        file_path: Optional[str] = None
        title: str = spotify_title_override or "Downloaded Media"

        rapidapi_key = os.environ.get("RAPIDAPI_KEY", "").strip() or RAPIDAPI_KEY
        if rapidapi_key and extract_youtube_id(url):
            try:
                file_path, rapid_title = download_youtube_via_rapidapi(url, mode, unique_prefix)
                title = spotify_title_override or rapid_title
                logger.info("Downloaded YouTube media via RapidAPI for chat_id=%s", chat_id)
            except (FileTooLargeError, DirectDownloadLink):
                raise
            except Exception as rapid_exc:
                logger.warning(
                    "RapidAPI download failed for %s (%s); falling back to yt-dlp.",
                    url,
                    rapid_exc,
                )
                cleanup_files(unique_prefix)
                cookie_file = get_cookie_file(f"{unique_prefix}_cookies.txt")
                if cookie_file:
                    attempts = [
                        (cookie_file, None),
                        (cookie_file, ["web", "mweb"]),
                        (None, ["web", "mweb"]),
                        (None, ["tv_downgraded", "android_vr"]),
                    ]

        if not file_path:
            info = None
            last_dl_error: Optional[yt_dlp.utils.DownloadError] = None
            for idx, (attempt_cookie, attempt_clients) in enumerate(attempts):
                ydl_opts = build_ydl_options(
                    mode,
                    unique_prefix,
                    cookie_file=attempt_cookie,
                    player_clients=attempt_clients,
                )
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(url, download=True)
                    last_dl_error = None
                    break
                except yt_dlp.utils.DownloadError as exc:
                    last_dl_error = exc
                    err_msg = str(exc)
                    if "File is larger than max-filesize" in err_msg:
                        raise
                    if idx + 1 < len(attempts):
                        logger.warning(
                            "yt-dlp attempt %d/%d failed for %s (clients=%s): %s",
                            idx + 1,
                            len(attempts),
                            url,
                            attempt_clients or "default",
                            err_msg,
                        )

            if last_dl_error is not None:
                raise last_dl_error

            if info is None:
                raise RuntimeError("Could not extract media information from URL.")

            file_path = find_downloaded_file(unique_prefix, expected_ext)
            if not file_path:
                raise FileTooLargeError(
                    "The requested file exceeds Telegram's 50MB limit or could not be saved."
                )
            title = spotify_title_override or info.get("title", "Downloaded Media")

        file_size = os.path.getsize(file_path)
        if file_size > MAX_FILE_SIZE:
            raise FileTooLargeError(
                f"File size ({file_size / (1024 * 1024):.1f} MB) exceeds Telegram's 50MB limit."
            )

        safe_edit_message(
            chat_id,
            status_message_id,
            "📤 <b>កំពុងផ្ញើទៅកាន់ Telegram...</b>",
        )

        with open(file_path, "rb") as media_file:
            if _is_audio_mode(mode):
                bitrate = _mp3_bitrate(mode)
                bot.send_chat_action(chat_id, "upload_audio")
                bot.send_audio(
                    chat_id=chat_id,
                    audio=media_file,
                    title=title[:64],
                    caption=f"🎵 <b>{telebot.util.escape(title)}</b> (MP3 {bitrate}kbps)",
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

        try:
            bot.delete_message(chat_id, status_message_id)
        except telebot.apihelper.ApiTelegramException:
            pass

    except DirectDownloadLink as ddl:
        final_title = spotify_title_override or ddl.title
        sent_direct = False
        if ddl.is_audio:
            try:
                bot.send_chat_action(chat_id, "upload_audio")
                bot.send_audio(
                    chat_id=chat_id,
                    audio=ddl.url,
                    title=final_title[:64],
                    caption=f"🎵 <b>{telebot.util.escape(final_title)}</b> (MP3)",
                    timeout=60,
                )
                sent_direct = True
                try:
                    bot.delete_message(chat_id, status_message_id)
                except telebot.apihelper.ApiTelegramException:
                    pass
            except Exception as tg_exc:
                logger.info("Telegram direct URL fetch declined (%s); sending download button.", tg_exc)

        if not sent_direct:
            kb = types.InlineKeyboardMarkup()
            kb.add(
                types.InlineKeyboardButton(
                    "⬇️ ទាញយក MP3 ផ្ទាល់ (Download MP3)",
                    url=ddl.url,
                )
            )
            safe_edit_message(
                chat_id,
                status_message_id,
                f"🎵 <b>{telebot.util.escape(final_title)}</b>\n\n"
                "✅ <b>រួចរាល់!</b> ចុចប៊ូតុងខាងក្រោមដើម្បីទាញយកឯកសារ MP3 ផ្ទាល់ទៅកាន់ទូរស័ព្ទ/កុំព្យូទ័ររបស់អ្នក៖",
                reply_markup=kb,
            )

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
        elif _is_bot_check_error(err_msg):
            safe_edit_message(
                chat_id,
                status_message_id,
                "⚠️ <b>YouTube Blocked Server IP (Bot Check)</b>\n\n"
                "YouTube is requiring fresh cookies or a proxy on this cloud server.\n"
                "Please update <code>cookies.txt</code> in Render <b>Environment → Secret Files</b> "
                "(or set <code>YOUTUBE_COOKIES</code> / <code>YTDLP_PROXY</code>).",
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


def prompt_video_download(message: types.Message) -> None:
    """Detect URLs and present inline format/quality selection buttons."""
    match = URL_REGEX.search(message.text or "")
    if not match:
        bot.reply_to(
            message,
            "⚠️ សូមផ្ញើតំណភ្ជាប់វីដេអូដែលត្រឹមត្រូវ (<code>http://</code> ឬ <code>https://</code>)\n"
            "Please send a valid video URL starting with <code>http://</code> or <code>https://</code>.",
        )
        return

    url = match.group(0).strip()
    if is_spotify_url(url):
        sent = bot.reply_to(
            message,
            "🎧 <b>រកឃើញតំណភ្ជាប់ Spotify!</b>\nសូមជ្រើសរើសគុណភាព MP3 ដែលអ្នកចង់បានខាងក្រោម៖",
            reply_markup=build_spotify_keyboard(),
        )
    else:
        sent = bot.reply_to(
            message,
            "🔗 <b>រកឃើញតំណភ្ជាប់!</b>\nសូមជ្រើសរើសទម្រង់ដែលអ្នកចង់បានខាងក្រោម៖",
            reply_markup=build_quality_keyboard(),
        )

    with url_store_lock:
        url_store[(sent.chat.id, sent.message_id)] = url


# ---------------------------------------------------------------------------
# Tool 2: AI Chat & Translate (Google Gemini 2.5 Flash)
# ---------------------------------------------------------------------------
def process_ai_text(
    chat_id: int, reply_to_id: int, text: str, mode: str
) -> None:
    """Process AI Chat or Translation using google-genai."""
    client = get_gemini_client()
    if client is None:
        bot.send_message(
            chat_id,
            "⚠️ <b>មុខងារ AI មិនទាន់បានកំណត់ GEMINI_API_KEY ទេ។</b>\n"
            "AI feature is unavailable because <code>GEMINI_API_KEY</code> is not configured.",
            reply_to_message_id=reply_to_id,
        )
        return

    if mode == "translate_km":
        prompt = (
            "Translate the following text accurately and naturally into Khmer (ភាសាខ្មែរ). "
            "Return only the translated text:\n\n"
            f"{text}"
        )
    elif mode == "translate_en":
        prompt = (
            "Translate the following text accurately and naturally into English. "
            "Return only the translated text:\n\n"
            f"{text}"
        )
    else:
        prompt = (
            "You are a helpful, concise bilingual assistant (Khmer and English). "
            "Reply in the same language the user used unless they ask otherwise.\n\n"
            f"User: {text}"
        )

    try:
        bot.send_chat_action(chat_id, "typing")
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        result_text = (response.text or "").strip()
        if not result_text:
            result_text = "⚠️ មិនមានចម្លើយពី AI ទេ។ / No response generated."
        send_long_message(
            chat_id,
            telebot.util.escape(result_text),
            reply_to_message_id=reply_to_id,
        )
    except Exception as exc:
        logger.exception("Gemini AI error for chat_id=%s: %s", chat_id, exc)
        bot.send_message(
            chat_id,
            "❌ <b>មានបញ្ហាក្នុងការទាក់ទង AI។</b> សូមព្យាយាមម្តងទៀត។\n"
            "Could not get an AI response. Please try again later.",
            reply_to_message_id=reply_to_id,
        )


# ---------------------------------------------------------------------------
# Tool 3: Photo to Text (OCR — Khmer & English via Gemini 2.5 Flash)
# ---------------------------------------------------------------------------
def process_ocr_image(
    chat_id: int, reply_to_id: int, file_id: str, mime_type: str = "image/jpeg"
) -> None:
    """Download image temporarily, extract Khmer & English text with Gemini, and clean up."""
    tmp_path = f"ocr_{chat_id}_{reply_to_id}.jpg"
    status_msg = bot.send_message(
        chat_id,
        "📝 <b>កំពុងស្កេនអក្សរពីរូបភាព...</b>\nExtracting text from image...",
        reply_to_message_id=reply_to_id,
    )

    try:
        client = get_gemini_client()
        if client is None:
            safe_edit_message(
                chat_id,
                status_msg.message_id,
                "⚠️ <b>មុខងារ OCR មិនទាន់បានកំណត់ GEMINI_API_KEY ទេ។</b>\n"
                "OCR is unavailable because <code>GEMINI_API_KEY</code> is not set on the server.",
            )
            return

        file_info = bot.get_file(file_id)
        downloaded_bytes = bot.download_file(file_info.file_path)
        with open(tmp_path, "wb") as f:
            f.write(downloaded_bytes)

        with open(tmp_path, "rb") as f:
            image_bytes = f.read()

        ocr_prompt = (
            "Extract all visible Khmer and English text from this image accurately, "
            "preserving line breaks and reading order. Do not add commentary or explanations. "
            "If no readable text is found, reply with: NO_TEXT_FOUND"
        )
        image_part = genai_types.Part.from_bytes(
            data=image_bytes, mime_type=mime_type
        )
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[ocr_prompt, image_part],
        )
        extracted = (response.text or "").strip()

        if not extracted or extracted == "NO_TEXT_FOUND":
            safe_edit_message(
                chat_id,
                status_msg.message_id,
                "⚠️ <b>រកមិនឃើញអក្សរនៅក្នុងរូបភាពនេះទេ។</b>\nNo readable text found in this image.",
            )
            return

        try:
            bot.delete_message(chat_id, status_msg.message_id)
        except telebot.apihelper.ApiTelegramException:
            pass

        formatted = (
            "📝 <b>អក្សរដែលបានដកស្រង់ (Extracted Text):</b>\n\n"
            f"<code>{telebot.util.escape(extracted)}</code>"
        )
        if len(formatted) <= TELEGRAM_MAX_TEXT:
            bot.send_message(
                chat_id, formatted, reply_to_message_id=reply_to_id
            )
        else:
            send_long_message(
                chat_id,
                telebot.util.escape(extracted),
                reply_to_message_id=reply_to_id,
            )
    except Exception as exc:
        logger.exception("OCR failed for chat_id=%s: %s", chat_id, exc)
        safe_edit_message(
            chat_id,
            status_msg.message_id,
            "❌ <b>បរាជ័យក្នុងការដកស្រង់អក្សរ។</b> សូមព្យាយាមម្តងទៀត។\n"
            "Failed to extract text from image. Please try again.",
        )
    finally:
        remove_file_safely(tmp_path)


# ---------------------------------------------------------------------------
# Tool 4: Image to PDF Converter (Pillow)
# ---------------------------------------------------------------------------
def process_image_to_pdf(
    chat_id: int, reply_to_id: int, file_id: str
) -> None:
    """Download photo, convert to RGB PDF via Pillow, send document, and clean up."""
    tmp_img_path = f"pdf_src_{chat_id}_{reply_to_id}.jpg"
    tmp_pdf_path = f"image_{chat_id}_{reply_to_id}.pdf"
    status_msg = bot.send_message(
        chat_id,
        "📄 <b>កំពុងបំប្លែងរូបភាពទៅជា PDF...</b>\nConverting image to PDF...",
        reply_to_message_id=reply_to_id,
    )

    try:
        file_info = bot.get_file(file_id)
        downloaded_bytes = bot.download_file(file_info.file_path)
        with open(tmp_img_path, "wb") as f:
            f.write(downloaded_bytes)

        with Image.open(tmp_img_path) as img:
            rgb_img = img.convert("RGB")
            rgb_img.save(tmp_pdf_path, "PDF", resolution=100.0)

        bot.send_chat_action(chat_id, "upload_document")
        with open(tmp_pdf_path, "rb") as pdf_file:
            bot.send_document(
                chat_id=chat_id,
                document=pdf_file,
                caption="📄 <b>រូបភាពរបស់អ្នកត្រូវបានបំប្លែងជា PDF រួចរាល់!</b>\nConverted to PDF.",
                reply_to_message_id=reply_to_id,
                timeout=120,
            )

        try:
            bot.delete_message(chat_id, status_msg.message_id)
        except telebot.apihelper.ApiTelegramException:
            pass
    except Exception as exc:
        logger.exception("Image to PDF failed for chat_id=%s: %s", chat_id, exc)
        safe_edit_message(
            chat_id,
            status_msg.message_id,
            "❌ <b>បរាជ័យក្នុងការបំប្លែងទៅជា PDF។</b> សូមព្យាយាមម្តងទៀត។\n"
            "Failed to convert image to PDF.",
        )
    finally:
        remove_file_safely(tmp_img_path)
        remove_file_safely(tmp_pdf_path)


# ---------------------------------------------------------------------------
# Tool 5: Text to Voice (MP3 via edge-tts)
# ---------------------------------------------------------------------------
async def _synthesize_edge_tts(text: str, voice: str, output_path: str) -> None:
    """Async helper to synthesize speech to an MP3 file using edge-tts."""
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(output_path)


def process_text_to_voice(
    chat_id: int, reply_to_id: int, text: str, voice: str
) -> None:
    """Convert text to MP3 using edge-tts, send audio, and delete temp file."""
    tmp_mp3_path = f"tts_{chat_id}_{reply_to_id}.mp3"
    status_msg = bot.send_message(
        chat_id,
        "🗣️ <b>កំពុងបង្កើតសំឡេង MP3...</b>\nGenerating voice audio...",
        reply_to_message_id=reply_to_id,
    )

    try:
        asyncio.run(_synthesize_edge_tts(text, voice, tmp_mp3_path))

        if not os.path.isfile(tmp_mp3_path) or os.path.getsize(tmp_mp3_path) == 0:
            raise RuntimeError("edge-tts produced an empty audio file.")

        voice_label = TTS_VOICES.get(voice, voice)
        bot.send_chat_action(chat_id, "upload_audio")
        with open(tmp_mp3_path, "rb") as audio_file:
            bot.send_audio(
                chat_id=chat_id,
                audio=audio_file,
                title="Text to Voice",
                performer=voice_label,
                caption=f"🗣️ <b>{telebot.util.escape(voice_label)}</b>",
                reply_to_message_id=reply_to_id,
                timeout=120,
            )

        try:
            bot.delete_message(chat_id, status_msg.message_id)
        except telebot.apihelper.ApiTelegramException:
            pass
    except Exception as exc:
        logger.exception("TTS failed for chat_id=%s: %s", chat_id, exc)
        safe_edit_message(
            chat_id,
            status_msg.message_id,
            "❌ <b>បរាជ័យក្នុងការបង្កើតសំឡេង។</b> សូមពិនិត្យអត្ថបទ ហើយព្យាយាមម្តងទៀត។\n"
            "Failed to generate speech audio. Please try again.",
        )
    finally:
        remove_file_safely(tmp_mp3_path)


# ---------------------------------------------------------------------------
# Tool 6: QR Code Generator & URL Shortener
# ---------------------------------------------------------------------------
def process_qr_code(chat_id: int, reply_to_id: int, text: str) -> None:
    """Generate a QR code PNG via qrcode[pil], send it, and clean up."""
    tmp_qr_path = f"qr_{chat_id}_{reply_to_id}.png"
    try:
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(tmp_qr_path)

        bot.send_chat_action(chat_id, "upload_photo")
        with open(tmp_qr_path, "rb") as photo_file:
            bot.send_photo(
                chat_id=chat_id,
                photo=photo_file,
                caption="📱 <b>QR Code របស់អ្នករួចរាល់ហើយ!</b>\nHere is your QR Code.",
                reply_to_message_id=reply_to_id,
            )
    except Exception as exc:
        logger.exception("QR generation failed for chat_id=%s: %s", chat_id, exc)
        bot.send_message(
            chat_id,
            "❌ <b>បរាជ័យក្នុងការបង្កើត QR Code។</b>\nFailed to generate QR Code.",
            reply_to_message_id=reply_to_id,
        )
    finally:
        remove_file_safely(tmp_qr_path)


def process_shorten_link(chat_id: int, reply_to_id: int, text: str) -> None:
    """Shorten a URL using the free TinyURL API."""
    match = URL_REGEX.search(text)
    if not match:
        bot.send_message(
            chat_id,
            "⚠️ <b>សូមផ្ញើតំណភ្ជាប់ (URL) ដែលត្រឹមត្រូវ</b> (ចាប់ផ្តើមដោយ <code>http://</code> ឬ <code>https://</code>)។\n"
            "Please send a valid URL starting with <code>http://</code> or <code>https://</code>.",
            reply_to_message_id=reply_to_id,
        )
        return

    long_url = match.group(0).strip()
    try:
        resp = requests.get(
            "https://tinyurl.com/api-create.php",
            params={"url": long_url},
            timeout=15,
        )
        resp.raise_for_status()
        short_url = resp.text.strip()
        if not short_url.startswith("http"):
            raise ValueError(f"Unexpected TinyURL response: {short_url}")

        bot.send_message(
            chat_id,
            "🔗 <b>តំណភ្ជាប់ខ្លីរបស់អ្នក (Shortened Link):</b>\n"
            f"<code>{telebot.util.escape(short_url)}</code>",
            reply_to_message_id=reply_to_id,
        )
    except Exception as exc:
        logger.exception("Shorten link failed for %s: %s", long_url, exc)
        bot.send_message(
            chat_id,
            "❌ <b>មិនអាចបង្រួមតំណភ្ជាប់បានទេ។</b> សូមព្យាយាមម្តងទៀត។\n"
            "Failed to shorten the link. Please try again.",
            reply_to_message_id=reply_to_id,
        )


# ---------------------------------------------------------------------------
# Telegram Bot Handlers: Navigation & Main Menu
# ---------------------------------------------------------------------------
def send_main_menu(chat_id: int, reply_to_id: Optional[int] = None) -> None:
    """Reset user mode and display the 3x2 persistent Main Menu."""
    set_user_mode(chat_id, None)
    welcome_text = (
        "🏠 <b>ម៉ឺនុយមេ (Main Menu) — Snnheng Utility Bot</b>\n\n"
        "សូមជ្រើសរើសឧបករណ៍ខាងក្រោម៖\n"
        "• 🎬 <b>Download Video/MP3</b> — ទាញយកវីដេអូ/សំឡេង (YouTube, FB, TikTok)\n"
        "• 🤖 <b>AI Chat & Translate</b> — សួរឆ្លើយ AI និងបកប្រែភាសា\n"
        "• 📝 <b>Photo to Text (OCR)</b> — ដកស្រង់អក្សរខ្មែរ/អង់គ្លេសពីរូបភាព\n"
        "• 📄 <b>Image to PDF</b> — បំប្លែងរូបភាពទៅជាឯកសារ PDF\n"
        "• 🗣️ <b>Text to Voice (MP3)</b> — បំប្លែងអក្សរទៅជាសំឡេង MP3\n"
        "• 🛠️ <b>QR & Short Link</b> — បង្កើត QR Code និងបង្រួម Link\n\n"
        "<i>Choose a tool from the menu below (or paste a video link directly):</i>"
    )
    bot.send_message(
        chat_id=chat_id,
        text=welcome_text,
        reply_to_message_id=reply_to_id,
        reply_markup=build_main_menu_keyboard(),
    )


@bot.message_handler(commands=["start", "help", "menu"])
def handle_start(message: types.Message) -> None:
    """Show the 3x2 persistent Main Menu on /start, /help, or /menu."""
    send_main_menu(message.chat.id, reply_to_id=message.message_id)


@bot.message_handler(commands=["app", "webapp"])
def handle_webapp_command(message: types.Message) -> None:
    """Send an inline button that launches the Telegram Mini App."""
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "📱 បើក Mini App (Open App)",
            web_app=types.WebAppInfo(url=f"{WEBAPP_URL}/webapp"),
        )
    )
    bot.reply_to(
        message,
        "⚡ <b>Snnheng Utility Mini App</b>\nចុចប៊ូតុងខាងក្រោមដើម្បីបើកកម្មវិធី៖",
        reply_markup=markup,
    )


@bot.message_handler(
    func=lambda msg: bool(msg.text and msg.text.strip() in {BTN_BACK_MENU, BTN_HOME_MENU})
)
def handle_back_to_menu(message: types.Message) -> None:
    """Return user to the Main Menu and reset their active mode."""
    send_main_menu(message.chat.id, reply_to_id=message.message_id)


@bot.message_handler(
    func=lambda msg: bool(msg.text and msg.text.strip() in MAIN_MENU_BUTTONS)
)
def handle_main_menu_selection(message: types.Message) -> None:
    """Handle taps on any of the 6 Main Menu buttons and switch mode immediately."""
    choice = (message.text or "").strip()
    chat_id = message.chat.id

    if choice == BTN_DOWNLOAD:
        set_user_mode(chat_id, "download")
        bot.send_message(
            chat_id,
            "🎬 <b>ទាញយកវីដេអូ និងសំឡេង (Download Video/MP3)</b>\n\n"
            "សូមផ្ញើតំណភ្ជាប់ (Link) ពី YouTube, Spotify, Facebook ឬ TikTok មកកាន់ខ្ញុំ។\n"
            "Please send a video link (<code>http://</code> or <code>https://</code>).\n\n"
            "<i>ចំណាំ៖ ទំហំឯកសារអតិបរមា 50MB។</i>",
            reply_markup=build_back_keyboard(),
        )
    elif choice == BTN_AI:
        set_user_mode(chat_id, "ai_chat")
        bot.send_message(
            chat_id,
            "🤖 <b>AI Chat & Translate</b>\n"
            "បានប្តូរទៅមុខងារ AI។ ចុច 🔙 Back to Main Menu ដើម្បីត្រឡប់ក្រោយ។",
            reply_markup=build_back_keyboard(),
        )
        bot.send_message(
            chat_id,
            "សូមជ្រើសរើសមុខងាររងខាងក្រោម (Select an AI mode) ឬផ្ញើសារដើម្បីជជែកជាមួយ AI៖",
            reply_markup=build_ai_submenu_keyboard(),
        )
    elif choice == BTN_OCR:
        set_user_mode(chat_id, "ocr")
        bot.send_message(
            chat_id,
            "📝 <b>ដកស្រង់អក្សរពីរូបភាព (Photo to Text - OCR)</b>\n\n"
            "សូមផ្ញើរូបភាពដែលមានអក្សរខ្មែរ ឬអង់គ្លេស មកកាន់ខ្ញុំ។\n"
            "Please send a photo containing Khmer or English text to extract.",
            reply_markup=build_back_keyboard(),
        )
    elif choice == BTN_PDF:
        set_user_mode(chat_id, "pdf")
        bot.send_message(
            chat_id,
            "📄 <b>បំប្លែងរូបភាពជា PDF (Image to PDF)</b>\n\n"
            "សូមផ្ញើរូបភាពមកកាន់ខ្ញុំ ដើម្បីបំប្លែងទៅជាឯកសារ PDF។\n"
            "Please send a photo to convert it into a PDF document.",
            reply_markup=build_back_keyboard(),
        )
    elif choice == BTN_TTS:
        set_user_mode(chat_id, "tts")
        current_voice = TTS_VOICES.get(get_user_voice(chat_id), DEFAULT_TTS_VOICE)
        bot.send_message(
            chat_id,
            f"🗣️ <b>បំប្លែងអក្សរជាសំឡេង (Text to Voice - MP3)</b>\n"
            f"សំឡេងបច្ចុប្បន្ន: <b>{current_voice}</b>",
            reply_markup=build_back_keyboard(),
        )
        bot.send_message(
            chat_id,
            "សូមជ្រើសរើសសំឡេងខាងក្រោម រួចផ្ញើអត្ថបទរបស់អ្នក៖\n"
            "Please select a voice below, then send your text:",
            reply_markup=build_tts_voice_keyboard(),
        )
    elif choice == BTN_QR_SHORT:
        set_user_mode(chat_id, "qr")
        bot.send_message(
            chat_id,
            "🛠️ <b>QR Code & Short Link</b>\n"
            "សូមជ្រើសរើសមុខងារខាងក្រោម៖",
            reply_markup=build_back_keyboard(),
        )
        bot.send_message(
            chat_id,
            "ជ្រើសរើស <b>Create QR Code</b> ឬ <b>Shorten Link</b>៖\n"
            "Choose an option below:",
            reply_markup=build_qr_short_submenu_keyboard(),
        )


# ---------------------------------------------------------------------------
# Telegram Bot Handlers: Inline Callbacks
# ---------------------------------------------------------------------------
@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("dl:"))
def handle_download_callback(call: types.CallbackQuery) -> None:
    """Handle inline button clicks for video quality or MP3 audio."""
    mode = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id
    message_id = call.message.message_id

    with url_store_lock:
        url = url_store.pop((chat_id, message_id), None)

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
    task_executor.submit(process_download, chat_id, message_id, url, mode)


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("mode:")
)
def handle_submode_callback(call: types.CallbackQuery) -> None:
    """Handle inline sub-menu selection for AI Chat/Translate and QR/Short Link."""
    submode = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id
    message_id = call.message.message_id

    mode_instructions = {
        "ai_chat": (
            "💬 <b>AI Chat Mode</b>\n"
            "សូមសរសេរសំណួរ ឬសាររបស់អ្នកមកកាន់ខ្ញុំ!\n"
            "Send any question or message to chat with AI."
        ),
        "translate_km": (
            "🇰🇭 <b>Translate to Khmer Mode</b>\n"
            "សូមផ្ញើអត្ថបទដែលអ្នកចង់បកប្រែជាភាសាខ្មែរ។\n"
            "Send any text to translate it into Khmer."
        ),
        "translate_en": (
            "🇺🇸 <b>Translate to English Mode</b>\n"
            "សូមផ្ញើអត្ថបទដែលអ្នកចង់បកប្រែជាភាសាអង់គ្លេស។\n"
            "Send any text to translate it into English."
        ),
        "qr": (
            "📱 <b>Create QR Code Mode</b>\n"
            "សូមផ្ញើអត្ថបទ ឬតំណភ្ជាប់ (URL) ដើម្បីបង្កើតជា QR Code។\n"
            "Send any text or URL to generate a QR Code."
        ),
        "shortlink": (
            "🔗 <b>Shorten Link Mode</b>\n"
            "សូមផ្ញើតំណភ្ជាប់វែង (<code>http://</code> ឬ <code>https://</code>) ដើម្បីបង្រួមឲ្យខ្លី។\n"
            "Send a long URL to shorten it via TinyURL."
        ),
    }

    if submode not in mode_instructions:
        bot.answer_callback_query(call.id, "Unknown option.")
        return

    set_user_mode(chat_id, submode)
    bot.answer_callback_query(call.id, "បានជ្រើសរើសមុខងារ!")
    safe_edit_message(chat_id, message_id, mode_instructions[submode])


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("tts:")
)
def handle_tts_voice_callback(call: types.CallbackQuery) -> None:
    """Handle inline voice selection for Text to Voice (MP3)."""
    voice_id = call.data.split(":", 1)[1]
    if voice_id not in TTS_VOICES:
        bot.answer_callback_query(call.id, "Unsupported voice.")
        return

    chat_id = call.message.chat.id
    set_user_voice(chat_id, voice_id)
    set_user_mode(chat_id, "tts")
    voice_label = TTS_VOICES[voice_id]

    bot.answer_callback_query(call.id, f"Selected {voice_label}")
    safe_edit_message(
        chat_id,
        call.message.message_id,
        f"✅ <b>បានជ្រើសរើសសំឡេង៖</b> {voice_label}\n\n"
        "ឥឡូវនេះ សូមផ្ញើអត្ថបទមកកាន់ខ្ញុំ ដើម្បីបំប្លែងទៅជាសំឡេង MP3!\n"
        "Now send any text to convert it into an MP3 audio file.",
        reply_markup=build_tts_voice_keyboard(),
    )


# ---------------------------------------------------------------------------
# Telegram Bot Handlers: Media & Text Routing
# ---------------------------------------------------------------------------
@bot.message_handler(content_types=["photo"])
def handle_photo(message: types.Message) -> None:
    """Route incoming photos to OCR or Image-to-PDF based on user_mode."""
    chat_id = message.chat.id
    mode = get_user_mode(chat_id)
    file_id = message.photo[-1].file_id

    if mode == "ocr":
        task_executor.submit(
            process_ocr_image, chat_id, message.message_id, file_id, "image/jpeg"
        )
    elif mode == "pdf":
        task_executor.submit(
            process_image_to_pdf, chat_id, message.message_id, file_id
        )
    else:
        bot.reply_to(
            message,
            "📷 សូមជ្រើសរើសមុខងារ <b>📝 Photo to Text (OCR)</b> ឬ <b>📄 Image to PDF</b> ពីម៉ឺនុយជាមុនសិន!\n"
            "Please select <b>📝 Photo to Text (OCR)</b> or <b>📄 Image to PDF</b> from the Main Menu first.",
            reply_markup=build_main_menu_keyboard(),
        )


@bot.message_handler(
    content_types=["document"],
    func=lambda msg: bool(
        msg.document
        and msg.document.mime_type
        and msg.document.mime_type.startswith("image/")
    ),
)
def handle_image_document(message: types.Message) -> None:
    """Also support uncompressed image files sent as documents for OCR/PDF."""
    chat_id = message.chat.id
    mode = get_user_mode(chat_id)
    file_id = message.document.file_id
    mime_type = message.document.mime_type or "image/jpeg"

    if mode == "ocr":
        task_executor.submit(
            process_ocr_image, chat_id, message.message_id, file_id, mime_type
        )
    elif mode == "pdf":
        task_executor.submit(
            process_image_to_pdf, chat_id, message.message_id, file_id
        )
    else:
        bot.reply_to(
            message,
            "📷 សូមជ្រើសរើសមុខងារ <b>📝 Photo to Text (OCR)</b> ឬ <b>📄 Image to PDF</b> ពីម៉ឺនុយជាមុនសិន!\n"
            "Please select <b>📝 Photo to Text (OCR)</b> or <b>📄 Image to PDF</b> from the Main Menu first.",
            reply_markup=build_main_menu_keyboard(),
        )


@bot.message_handler(func=lambda msg: True)
def handle_text_message(message: types.Message) -> None:
    """Route text messages according to the user's active tool mode."""
    chat_id = message.chat.id
    text = (message.text or "").strip()
    mode = get_user_mode(chat_id)

    if not text:
        return

    if mode == "download":
        prompt_video_download(message)
    elif mode in {"ai_chat", "translate_km", "translate_en"}:
        task_executor.submit(process_ai_text, chat_id, message.message_id, text, mode)
    elif mode == "tts":
        voice = get_user_voice(chat_id)
        task_executor.submit(
            process_text_to_voice, chat_id, message.message_id, text, voice
        )
    elif mode == "qr":
        task_executor.submit(process_qr_code, chat_id, message.message_id, text)
    elif mode == "shortlink":
        task_executor.submit(process_shorten_link, chat_id, message.message_id, text)
    elif mode in {"ocr", "pdf"}:
        bot.reply_to(
            message,
            "📷 មុខងារនេះត្រូវការ <b>រូបភាព</b>។ សូមផ្ញើរូបភាពមកកាន់ខ្ញុំ ឬចុច <b>🔙 Back to Main Menu</b>។\n"
            "This mode requires a <b>photo</b>. Please send an image or tap <b>🔙 Back to Main Menu</b>.",
        )
    elif URL_REGEX.search(text):
        # Preserve seamless URL download even from the Main Menu
        prompt_video_download(message)
    else:
        bot.reply_to(
            message,
            "សូមជ្រើសរើសមុខងារពីម៉ឺនុយខាងក្រោម ឬផ្ញើតំណភ្ជាប់វីដេអូ (<code>http://</code> ឬ <code>https://</code>)។\n"
            "Please select a tool from the menu below or send a video link.",
            reply_markup=build_main_menu_keyboard(),
        )


def start_bgutil_pot_server() -> None:
    """Start the local bgutil-ytdlp-pot-provider Deno HTTP server if installed."""
    main_ts = "/opt/bgutil/src/main.ts"
    deno_bin = shutil.which("deno")
    if not (deno_bin and os.path.isfile(main_ts)):
        return
    try:
        subprocess.Popen(
            [
                deno_bin,
                "run",
                "--allow-env",
                "--allow-net",
                "--allow-ffi=/opt/bgutil/node_modules",
                "--allow-read=/opt/bgutil/node_modules",
                main_ts,
                "--host",
                "127.0.0.1",
                "--port",
                "4416",
            ],
            cwd="/opt/bgutil",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info("Started bgutil PO Token server on 127.0.0.1:4416")
    except Exception as exc:
        logger.warning("Could not start bgutil PO Token server: %s", exc)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    start_bgutil_pot_server()

    if RAPIDAPI_KEY:
        logger.info("RapidAPI YouTube downloader enabled (host=%s)", RAPIDAPI_HOST)

    cookie_path = get_cookie_file()
    if cookie_path:
        logger.info("Loaded YouTube cookies from %s", cookie_path)
    else:
        logger.info("No cookies.txt found; proceeding without cookies.")

    keep_alive_thread = threading.Thread(target=run_keep_alive, daemon=True)
    keep_alive_thread.start()

    try:
        bot.set_chat_menu_button(
            menu_button=types.MenuButtonWebApp(
                text="📱 Open App",
                web_app=types.WebAppInfo(url=f"{WEBAPP_URL}/webapp"),
            )
        )
        logger.info("Configured Telegram Mini App menu button: %s/webapp", WEBAPP_URL)
    except Exception as exc:
        logger.warning("Could not set chat menu button: %s", exc)

    logger.info("Starting Telegram bot polling...")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
