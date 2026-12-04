# Stage 1: Grab the pre-compiled Telegram Bot API server binary AND its musl libraries
FROM aiogram/telegram-bot-api:latest AS tg-api

# Stage 2: Main Python + FFmpeg + Node.js 22 runtime
FROM python:3.11-slim

# Install curl, git, ffmpeg, and Node.js 22
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    gnupg \
    git \
    ffmpeg && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    rm -rf /var/lib/apt/lists/*

# Copy the telegram-bot-api binary AND its Alpine musl dynamic linker/libraries
COPY --from=tg-api /usr/local/bin/telegram-bot-api /usr/local/bin/telegram-bot-api
COPY --from=tg-api /lib/ld-musl-*.so.1 /lib/
COPY --from=tg-api /usr/lib/libstdc++.so.6* /usr/lib/
COPY --from=tg-api /usr/lib/libgcc_s.so.1* /usr/lib/
COPY --from=tg-api /lib/libcrypto.so.* /lib/
COPY --from=tg-api /lib/libssl.so.* /lib/
COPY --from=tg-api /lib/libz.so.* /lib/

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
RUN sed -i 's/\r$//' start.sh bot.py requirements.txt && chmod +x start.sh

CMD ["./start.sh"]
