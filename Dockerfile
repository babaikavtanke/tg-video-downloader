# Stage 1: Grab the pre-compiled Telegram Bot API server binary
FROM aiogram/telegram-bot-api:latest AS tg-api

# Stage 2: Main Python + FFmpeg + Node.js 22 runtime
FROM python:3.11-slim

# Install curl, git, ffmpeg, and Node.js 22 (required by bgutil-ytdlp-pot-provider v2+)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    gnupg \
    git \
    ffmpeg \
    libssl-dev \
    zlib1g-dev \
    libstdc++6 && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    rm -rf /var/lib/apt/lists/*

# Copy the telegram-bot-api binary from Stage 1
COPY --from=tg-api /usr/local/bin/telegram-bot-api /usr/local/bin/telegram-bot-api

# Set up the automatic YouTube PO Token generator server (bgutil)
WORKDIR /opt
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git && \
    cd bgutil-ytdlp-pot-provider/server && \
    npm install && \
    npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -U pip && \
    pip install --no-cache-dir -U -r requirements.txt

COPY start.sh .
COPY bot.py .

# Strip Windows CRLF (\r) line endings and make start.sh executable
RUN sed -i 's/\r$//' start.sh && chmod +x start.sh

CMD ["./start.sh"]
