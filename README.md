# Telegram Video & Audio Downloader Bot

A production-ready Telegram bot built with **Python 3.11**, **pyTelegramBotAPI**, **yt-dlp**, **FFmpeg**, and **Flask** to download videos (360p, 720p, 1080p MP4) and audio (192kbps MP3) from **YouTube**, **Facebook**, and **TikTok**.

Pre-configured for **100% free 24/7 cloud hosting** on **Render** (or **Koyeb**).

---

## Features

- **Multi-Platform Support**: Downloads public videos & audio from YouTube, Facebook, and TikTok.
- **Clean Inline UI**: Automatically detects `http://` and `https://` links and replies with:
  - Row 1: `🎬 360p` | `🎬 720p` | `🎬 1080p` (MP4)
  - Row 2: `🎵 Audio (MP3)` (192kbps)
- **Telegram 50MB Limit Protection**: Enforces Telegram's 50MB Bot API upload limit and prompts users to pick a lower resolution or MP3 if a file is too large.
- **Concurrent & Disk-Safe**: Uses unique per-request filenames (`download_{chat_id}_{message_id}`) and always deletes temporary files in a `finally` block.
- **YouTube Anti-Bot Bypass**: Automatically loads `cookies.txt` from `/etc/secrets/cookies.txt` (Render Secret Files) or `./cookies.txt` (local).
- **24/7 Keep-Alive**: Runs a lightweight Flask server on `0.0.0.0:$PORT` with a `/` health-check endpoint returning `"Bot is running 24/7!"`.

---

## Step-by-Step Deployment Guide (100% Free)

### Step 1: Get a `BOT_TOKEN` from `@BotFather`

1. Open Telegram and search for **`@BotFather`**.
2. Send `/newbot`.
3. Follow the prompts to choose a display name and a username (must end in `bot`, e.g., `MyMediaDownloaderBot`).
4. Copy the HTTP API token provided by `@BotFather` (e.g., `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`). Keep this secret!

---

### Step 2: Upload the Repository to GitHub

1. Create a new repository on [GitHub](https://github.com/new) (public or private).
2. Push these project files to your repository:
   ```bash
   git init
   git add .
   git commit -m "Initial commit: Telegram Media Downloader Bot"
   git branch -M main
   git remote add origin https://github.com/<your-username>/<your-repo>.git
   git push -u origin main
   ```
   > **Note:** `.gitignore` automatically excludes `cookies.txt`, `.env`, `__pycache__/`, and temporary media files so secrets are never leaked.

---

### Step 3: Deploy 100% Free on Render.com

1. Sign up or log in to [Render.com](https://render.com/) using your GitHub account.
2. Click **New +** → **Web Service**.
3. Connect and select your GitHub repository.
4. Configure the service:
   - **Name**: `telegram-media-bot` (or any name you like)
   - **Language / Runtime**: **Docker**
   - **Instance Type**: **Free** (`$0/month`)
5. Scroll to **Environment Variables** and add:
   - **Key**: `BOT_TOKEN`
   - **Value**: *Your Telegram Bot Token from `@BotFather`*
6. Click **Deploy Web Service**. Render will build the `Dockerfile` (installing Python 3.11, FFmpeg, and dependencies) and start `bot.py`.

---

### Step 4: Export `cookies.txt` Safely (YouTube Anti-Bot Bypass)

YouTube often blocks cloud server IPs with *"Sign in to confirm you’re not a bot"*. Adding `cookies.txt` solves this.

1. Open a **new Incognito / Private Browser window**.
2. Log in to **YouTube** using a **throwaway/secondary Google account** (recommended for safety).
3. Install a browser extension such as **"Get cookies.txt LOCALLY"** (allow it in Incognito temporarily).
4. While on `youtube.com`, export the cookies to a file named `cookies.txt`.
5. **Close the Incognito window immediately** without logging out (logging out invalidates the session cookies).
6. In your **Render Dashboard**:
   - Open your Web Service → **Environment** → **Secret Files**.
   - Click **Add Secret File**.
   - **Filename**: `cookies.txt` (Render mounts this automatically at `/etc/secrets/cookies.txt`).
   - **Contents**: Paste the entire contents of your exported `cookies.txt`.
   - Save changes and trigger a manual deploy/restart.

---

### Step 5: Keep the Bot Awake 24/7 with UptimeRobot

Render's Free Tier spins down Web Services after 15 minutes of inactivity. Prevent this with a free HTTP monitor:

1. Copy your Render service's public URL (e.g., `https://telegram-media-bot.onrender.com`).
2. Create a free account on [UptimeRobot](https://uptimerobot.com/).
3. Click **+ Add New Monitor**:
   - **Monitor Type**: `HTTP(s)`
   - **Friendly Name**: `Telegram Bot Keep-Alive`
   - **URL (or IP)**: `https://your-render-app.onrender.com/`
   - **Monitoring Interval**: **5 minutes**
4. Click **Create Monitor**. UptimeRobot will ping `/` every 5 minutes, receive `"Bot is running 24/7!"` (`200 OK`), and keep your bot online 24/7.

---

## Local Development

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export BOT_TOKEN="your_telegram_bot_token"
python bot.py
```
> Make sure `ffmpeg` is installed on your machine (`brew install ffmpeg` on macOS or `sudo apt install ffmpeg` on Ubuntu/Debian).
