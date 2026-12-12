СЕРТИФИКАТЫ / HTTPS
===================

1. Скопируй nginx-skuf.conf.example в /etc/nginx/sites-available/skuf,
   замени your-domain.example на свой домен, включи сайт (symlink в sites-enabled).
2. Получи бесплатный сертификат:  sudo certbot --nginx -d твой-домен
3. В .env сервера укажи SITE_URL=https://твой-домен/

Сам сертификат не обязателен для работы приложения: Flask слушает HTTP на
127.0.0.1:5000 (или 0.0.0.0:PORT при запуске python app.py), TLS терминирует nginx.
