FROM brainicism/bgutil-ytdlp-pot-provider:deno AS bgutil

FROM python:3.11-slim

# Prevent Python from buffering stdout/stderr and writing .pyc files
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DENO_DIR=/opt/bgutil/.cache/deno \
    DENO_NO_PROMPT=1 \
    DENO_NO_UPDATE_CHECK=1

WORKDIR /app

# Install FFmpeg and clean up apt cache to keep image small
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

# Install Deno (default JS runtime required by yt-dlp and bgutil PO Token server)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Copy bgutil-ytdlp-pot-provider Deno server (PO Token generator on 127.0.0.1:4416)
COPY --from=bgutil /app /opt/bgutil

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade -r requirements.txt

# Copy application source
COPY . .

# Expose default port (Render/Koyeb will inject PORT dynamically)
EXPOSE 8080

CMD ["python", "bot.py"]
