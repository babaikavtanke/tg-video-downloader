#!/usr/bin/env bash
set -e

mkdir -p /tmp/tg-bot-api /app/downloads

echo "1. Starting automatic YouTube PO-Token provider (bgutil) on port 4416..."
if [ -f "/opt/bgutil-ytdlp-pot-provider/server/build/main.js" ]; then
    node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --port 4416 &
fi

echo "2. Starting Local Telegram Bot API server on port 8081..."
telegram-bot-api \
    --local \
    --api-id="${TELEGRAM_API_ID}" \
    --api-hash="${TELEGRAM_API_HASH}" \
    --http-port=8081 \
    --dir=/tmp/tg-bot-api \
    --temp-dir=/tmp/tg-bot-api &

sleep 3

echo "3. Starting Python Telegram Bot..."
exec python bot.py