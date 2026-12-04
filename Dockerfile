# Stage 1: Grab the pre-compiled Telegram Bot API server binary
FROM aiogram/telegram-bot-api:latest AS tg-api

# Stage 2: Main Python + FFmpeg + Node.js runtime
FROM python:3.11-slim

# Install ffmpeg, nodejs, git, and libraries needed by telegram-bot-api
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    npm \
    git \
    curl \
    ca-certificates \
    libssl-dev \
    zlib1g-dev \
    libstdc++6 && \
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
RUN chmod +x start.sh

CMD ["./start.sh"]
