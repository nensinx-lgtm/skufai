# Переход SKUF AI на PostgreSQL (Render) — пошаговая инструкция

Старого SQLite в корне проекта не должно остаться как основной базы.
Код уже переписан: `app.py` и `bot.py` работают через слой `skufdb.py`,
который сам определяет, какая СУБД используется — PostgreSQL (`DATABASE_URL`)
или локальный файл `data/skuf.db` (SQLite).

## 1. Создание базы PostgreSQL в панели Render

1. Войдите в [Render Dashboard](https://dashboard.render.com).
2. Нажмите **New** → **PostgreSQL**.
3. Укажите:
   - Name: `skuf-ai-db` (любое)
   - Database Name: `skufdb`
   - User: `skufuser` (или оставить `postgres`)
   - Region: выберите тот же регион, что и у веб-сервиса (например, Frankfurt).
   - Plan: **Free** (хватает для старта).
4. Нажмите **Create Database**.
5. Подождите, пока статус станет `Available`.

## 2. Получение строки подключения (DATABASE_URL)

1. Откройте созданную базу PostgreSQL в Dashboard.
2. Вкладка **Connections** → **Internal Connection String** (внутриRender).
   Это строка вида:
   ```
   postgres://skufuser:пароль@dpg-xxx-xxx.oregon-postgres.render.com:5432/skufdb
   ```
   Если доступен только `External Connection String` — тоже подойдёт,
   но Internal работает быстрее и надёжнее внутри Render.
3. Скопируйте эту строку целиком.

## 3. Вставка DATABASE_URL в Render (Environment Variables)

Перейдите в настройки **веб-сервиса** `skuf-ai` (не базы данных!), вкладка **Environment**:

Добавьте переменную:
```
DATABASE_URL = <Internal Connection String из п.2>
```

Обязательные переменные для работы бота и сайта:

| Переменная | Значение |
|---|---|
| `DATABASE_URL` | `postgres://...` (из подключения к PostgreSQL) |
| `TELEGRAM_BOT_TOKEN` | токен `@skufv2bot` из @BotFather |
| `GIGACHAT_CREDENTIALS` | ключ GigaChat |
| `SITE_URL` | `https://skuf-ai.onrender.com/` (ваш адрес сайта) |

После добавления нажмите **Save Changes**. Render автоматически перезапустит сервис.

## 4. Миграция структуры таблиц в новую базу

Код делает это автоматически при первом запуске:

- Функция `init_db()` (в `app.py`) создаёт **все таблицы** (`users`, `sessions`,
  `chats`, `tg_link_codes`, `promo_codes`, `usage_daily` и др.) через `CREATE TABLE IF NOT EXISTS`.
- При добавлении новых колонок (`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`) код не ломается на повторном запуске.
- Поэтому достаточно просто **задеплоить приложение с `DATABASE_URL`** — таблицы создадутся сами.

Старые данные из локального `data/skuf.db` **не переносятся** автоматически (если не копировать вручную SQL-дамп). Аккаунты и коды будут создаваться заново. Это ожидаемо, так как на Render старый файл SQLite стирался при каждом деплое.

## 5. Что залить на Render

В папке `zapret/` на рабочем столе лежит полный набор файлов для деплоя. Загрузите их в репозиторий/архив Render:

```
app.py          # основной сайт + встроенный бот (PostgreSQL через skufdb.py)
bot.py          # Telegram-бот (использует app.db(), совместимо с PostgreSQL)
skufdb.py       # слой совместимости SQLite ↔ PostgreSQL
requirements.txt  # добавлен psycopg2-binary
render.yaml     # Blueprint для Render (DATABASE_URL, статический старт gunicorn app:app)
.env.example    # пример переменных окружения (включая DATABASE_URL)
DEPLOY.md       # инструкция деплоя
README.txt      # описание проекта
static/, src/, fonts/  # фронтенд (уже собранные ассеты)
secrets_store.py   # работа с зашифрованными секретами
```

**Не обязательно**, но можно оставить: `bot.bat`, `start.bat`, `start_all.sh`,
`run.py`, `clean_db_keep_luna.py` — только для локальной разработки.

## 6. Проверка после деплоя

1. Откройте `https://<ваш-сайт>.onrender.com/healthz` — должно вернуть JSON `{"ok": true, ...}`.
2. В логах Render должно быть:
   ```
   [bot] Встроенный Telegram-бот запущен в процессе сайта.
   Бот @skufv2bot запущен. Ожидаю сообщения…
   ```
   Если нет — проверьте, что `TELEGRAM_BOT_TOKEN` задан в Environment.
3. Напишите боту `/start` — он создаст код в **PostgreSQL**.
4. Введите код на сайте — регистрация пройдёт, аккаунт останется после перезапуска.

## 7. Важные моменты

- **Второй экземпляр бота с тем же токеном не запускайте** — Telegram отдаст обновления только одному long-polling.
- Локальный бот на вашем ПК после деплоя **не нужен** — бот работает внутри веб-сервиса Render.
- `DATABASE_URL` не храните в `.env` или в репозитории — только в Environment Variables Render (Render скроет значение).
- `secrets.enc` и `master.key` продолжают лежать на постоянном диске `/var/data` (патч `DATA_DIR`, `SKUF_KEY_DIR`).
