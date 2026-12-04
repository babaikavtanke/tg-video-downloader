# Stage 1: Grab the pre-compiled Alpine Telegram Bot API server binary
FROM aiogram/telegram-bot-api:latest AS tg-api

# Stage 2: Native Alpine Python runtime
FROM python:3.11-alpine

# Install runtime dependencies + C++ headers required by Node 'canvas' package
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
    zlib \
    build-base \
    g++ \
    pkgconf \
    pixman-dev \
    cairo-dev \
    pango-dev \
    libjpeg-turbo-dev \
    giflib-dev

# Copy the Alpine telegram-bot-api binary and verify it runs natively
COPY --from=tg-api /usr/local/bin/telegram-bot-api /usr/local/bin/telegram-bot-api
RUN /usr/local/bin/telegram-bot-api --version

# Clone the matching v1.2.2 tag of bgutil-ytdlp-pot-provider and compile it
WORKDIR /opt
RUN git clone --branch 1.2.2 --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git && \
    cd bgutil-ytdlp-pot-provider/server && \
    npm install && \
    npx tsc

WORKDIR /app

COPY requirements.txt .
RUN sed -i 's/\r$//' requirements.txt && \
    pip install --no-cache-dir -U pip && \
    pip install --no-cache-dir -U -r requirements.txt

COPY start.sh .
COPY bot.py .

# Strip Windows CRLF (\r) line endings from all files and make start.sh executable
RUN sed -i 's/\r$//' start.sh bot.py && chmod +x start.sh

CMD ["./start.sh"]
