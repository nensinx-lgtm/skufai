СЕКРЕТЫ SKUF AI — ГДЕ ЛЕЖАТ И КАК ЗАДАТЬ
=========================================

В релизной папке секретов НЕТ. Ключи задаются одним из двух способов:

1) Переменные окружения на сервере (рекомендуется для хостинга):
     GIGACHAT_CREDENTIALS=...        ключ GigaChat
     TELEGRAM_BOT_TOKEN=...          токен бота @skufv2bot
     SITE_URL=https://ваш-домен/     адрес сайта для кнопки в боте

2) Зашифрованный файл data/secrets.enc:
   - Значения шифруются Fernet-ключом (secrets_store.py).
   - Мастер-ключ лежит ВНЕ папки проекта:
       Windows: %LOCALAPPDATA%\SkufAI\master.key
       Linux:   ~/.local/share/SkufAI/master.key
     либо задаётся env-переменными DATA_ENCRYPTION_KEY / SKUF_KEY_DIR / SKUF_KEY_FILE.
   - Создать/обновить значения: python -c "from secrets_store import save_secrets; ..."
     Либо бот сам сохраняет токен при вводе (bot.py -> save_secrets).

Правила:
- Никогда не публикуйте data/skuf.db, data/secrets.enc и мастер-ключ.
- Бэкап данных = папка data/ + мастер-ключ вместе. Без ключа данные не открыть.
- Эта папка secrets/ — только памятка, реальных файлов с ключами здесь нет.
