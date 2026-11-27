FROM python:3.11-slim

# Prevent Python from buffering stdout/stderr and writing .pyc files
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install FFmpeg and clean up apt cache to keep image small
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

# Install Deno (default JS runtime required by yt-dlp for YouTube extraction)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade -r requirements.txt

# Copy application source
COPY . .

# Expose default port (Render/Koyeb will inject PORT dynamically)
EXPOSE 8080

CMD ["python", "bot.py"]
