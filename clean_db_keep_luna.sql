-- Очистка базы SkufAI: остаётся только luna (Owner), всё остальное — удалено.
-- Выполнять при ОСТАНОВЛЕННОМ сервере, на копии или после бэкапа data\skuf.db.
-- username в таблице users — ключ-хеш; ниже подставлен ключ от 'luna'
-- (username_key('luna') в app.py). Пароль и тариф luna не меняются.

BEGIN TRANSACTION;

DELETE FROM sessions;
DELETE FROM chats;
DELETE FROM amnesty;
DELETE FROM login_requests;
DELETE FROM telegram_resets;
DELETE FROM tg_link_codes;
DELETE FROM usage_daily;

UPDATE users
   SET role = 'owner',
       telegram_id = 0,
       telegram_username = '',
       telegram_reset_required = 0
 WHERE username = '4bb8f0f99bcc27f3ff4138bde5dfdd8c332e30715b16be31fd757b2a0a442855';

DELETE FROM users
 WHERE username <> '4bb8f0f99bcc27f3ff4138bde5dfdd8c332e30715b16be31fd757b2a0a442855';

COMMIT;
VACUUM;
