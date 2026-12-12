#!/usr/bin/env bash
# Запускает сайт и Telegram-бота в ОДНОМ сервисе.
# Это важно: бот и сайт должны работать с одной и той же базой (DATA_DIR),
# иначе сайт не видит коды, которые выдаёт бот.
set -euo pipefail
export PYTHONUNBUFFERED=1
# Бот запускается отдельным процессом ниже; встроенный бот в app.py не нужен.
export RUN_BOT=0

python bot.py &
BOT_PID=$!

gunicorn \
  --bind "0.0.0.0:${PORT:-5000}" \
  --workers 1 \
  --threads 8 \
  --timeout 300 \
  --access-logfile - \
  app:app &
WEB_PID=$!

stop_all() {
  kill "$BOT_PID" "$WEB_PID" 2>/dev/null || true
}
trap stop_all EXIT INT TERM

# Если упадёт любой из процессов — завершаем второй и даём сервису
# перезапуститься целиком (иначе сайт останется без бота).
wait -n "$BOT_PID" "$WEB_PID"
