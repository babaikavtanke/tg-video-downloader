#!/usr/bin/env bash
set -e

mkdir -p /tmp/tg-bot-api /app/downloads

if [ -z "${BOT_TOKEN}" ]; then
    echo "ERROR: BOT_TOKEN is missing in Render Environment Variables!"
    exit 1
fi

if [ -z "${TELEGRAM_API_ID}" ] || [ -z "${TELEGRAM_API_HASH}" ]; then
    echo "ERROR: TELEGRAM_API_ID or TELEGRAM_API_HASH is missing in Render Environment Variables!"
    exit 1
fi

echo "1. Starting automatic YouTube PO-Token provider (bgutil) on port 4416..."
node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --port 4416 &
BGUTIL_PID=$!

echo "2. Starting Local Telegram Bot API server on port 8081..."
/usr/local/bin/telegram-bot-api \
    --local \
    --api-id="${TELEGRAM_API_ID}" \
    --api-hash="${TELEGRAM_API_HASH}" \
    --http-port=8081 \
    --dir=/tmp/tg-bot-api \
    --temp-dir=/tmp/tg-bot-api \
    --verbosity=1 &
TG_PID=$!

echo "Waiting for Local Telegram Bot API server on port 8081..."
READY=0
for i in $(seq 1 30); do
    if ! kill -0 $TG_PID 2>/dev/null; then
        echo "ERROR: telegram-bot-api crashed on startup! Verify TELEGRAM_API_ID and TELEGRAM_API_HASH."
        exit 1
    fi
    if curl -s http://127.0.0.1:8081 >/dev/null 2>&1; then
        echo "Local Telegram Bot API server is listening on port 8081!"
        READY=1
        break
    fi
    sleep 1
done

if [ "$READY" -ne 1 ]; then
    echo "ERROR: Timed out waiting for Local Telegram Bot API server on port 8081."
    exit 1
fi

echo "3. Starting Python Telegram Bot..."
exec python bot.py
