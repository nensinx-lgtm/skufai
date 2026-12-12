# SKUF AI — деплой (Render и VPS)

Проект в открытой бете (OBT). Домен/адрес — любой, модель представляется
как **SKUF AI 4.1 Flash**, разработчик — **компания Skuf**.

## Быстрый деплой на Render

1. Залейте папку в Git-репозиторий (GitHub/GitLab). В репозиторий **не** должны
   попадать `data/skuf.db`, `data/secrets.enc`, `data/*.key`, `generated/`, `__pycache__/`.
2. Render Dashboard → **New → Blueprint** → выберите репозиторий.
   Render прочитает `render.yaml` и создаст web service `skuf-ai`.
3. В `render.yaml` уже заданы:
   - `DATA_DIR=/var/data` — база и секреты на постоянном диске;
   - `SKUF_KEY_DIR=/var/data/keys` — мастер-ключ шифрования на том же диске;
   - `healthCheckPath: /healthz` — проверка живости;
   - запуск `gunicorn app:app` (1 воркер, 8 потоков).
4. В Render Dashboard → Environment добавьте секреты (они помечены `sync: false`):
   - `GIGACHAT_CREDENTIALS` — ключ GigaChat (обязательно для ответов ИИ);
   - `TELEGRAM_BOT_TOKEN` — токен @skufv2bot (нужен только боту);
   - `SITE_URL` — публичный адрес сайта, например `https://skuf-ai.onrender.com/`.
5. Нажмите **Deploy**. После сборки откройте `https://<сервис>.onrender.com/healthz` —
   должно вернуться `{"ok": true, "service": "SKUF AI", ...}`.

### Важно про план

- **Starter ($7/мес) + disk 1 GB** — единственный вариант, где аккаунты и чаты
  сохраняются между рестартами. Диски на Free-плане недоступны.
- **Free** — можно попробовать без диска: приложение возьмёт временную папку,
  но база обнулится после каждого рестарта/деплоя. Для реальных пользователей не подходит.
- Render сам терминирует HTTPS. Реальный IP приходит в `X-Forwarded-For`;
  `ProxyFix` включается автоматически при `RENDER=true`.

### Telegram-бот

Бот (`bot.py`) — отдельный процесс с long polling. Постоянный диск Render
нельзя подключить к двум сервисам одновременно, поэтому бота лучше держать
на VPS/домашнем сервере (или отдельном хосте) с той же базой либо с собственной.
На Render бот запускается как Background Worker только со своим диском.

## Промокоды

Owner **не выдаётся автоматически** при регистрации — только промокодом.
- `CODEX-OWNER-9X7K-Q3MZ` — выдаёт **Owner** (регистр не важен, дефисы можно не писать).
- `lunaebetfemlove` — служебный Owner-код владельца.
- Остальные коды (`skuf2027`, `codex30` и т.д.) — внутренние тестовые.

## Обычный VPS / свой сервер

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
gunicorn -w 1 --threads 8 -b 127.0.0.1:5000 app:app
python bot.py   # отдельным процессом
```

Nginx + Let's Encrypt — пример в `certs/nginx-skuf.conf.example`.
Прокси должен передавать `X-Forwarded-For`; доверяйте ему только за своим nginx.

## Секреты

Два взаимозаменяемых способа:

1. **Переменные окружения** (рекомендуется для Render):
   `GIGACHAT_CREDENTIALS`, `TELEGRAM_BOT_TOKEN`, `SITE_URL`.
2. **Зашифрованный файл** `data/secrets.enc` + мастер-ключ:
   - Windows: `%LOCALAPPDATA%\SkufAI\master.key`;
   - Linux: `~/.local/share/SkufAI/master.key` или `SKUF_KEY_DIR`;
   - либо env `DATA_ENCRYPTION_KEY`, `SKUF_KEY_FILE`.

Без мастер-ключа зашифрованные имена/сообщения/секреты не восстановить.
Никогда не публикуйте `data/skuf.db`, `data/secrets.enc` и мастер-ключ.

## Данные и бэкап

- База: `$DATA_DIR/skuf.db` (по умолчанию `data/skuf.db`).
- Бэкап = папка `data/` **плюс** мастер-ключ.
- На Render диск `/var/data` переживает рестарты и деплои (на платном плане).

## Сборка фронта

Читаемые исходники — в `src/` (`app.js`, `app.css`, `index.html`).
Сайт отдаёт собранные `static/app.min.js`, `static/app.min.css` и корневой
`index.html`. Перед деплоем при изменении `src/` пересоберите их.
