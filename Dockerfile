# Stage 1: Grab the pre-compiled Alpine Telegram Bot API server binary
FROM aiogram/telegram-bot-api:latest AS tg-api

# Stage 2: Native Alpine Python runtime (100% compatible with Stage 1 binary)
FROM python:3.11-alpine

# Install ffmpeg, nodejs (v22 on Alpine), npm, git, curl, bash, and telegram-bot-api runtime libs
RUN apk add --no-cache \
    bash \
    curl \
    ca-certificates \
    git \
    ffmpeg \
    nodejs \
    npm \
    libstdc++ \
    libgcc \
    openssl \
    zlib

# Copy the Alpine telegram-bot-api binary directly into Alpine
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

# Strip any Windows CRLF (\r) line endings and make start.sh executable
RUN sed -i 's/\r$//' start.sh bot.py requirements.txt && chmod +x start.sh

CMD ["./start.sh"]
