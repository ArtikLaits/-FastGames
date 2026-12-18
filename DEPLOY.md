# Развёртывание на VPS (Ubuntu, root)

База теперь локальная (SQLite, файл `data/rooms.db`), Supabase и Render не нужны.
Переменные `SUPABASE_URL` и `SUPABASE_SERVICE_KEY` больше не используются.

## 0. DuckDNS
1. На duckdns.org войти, создать поддомен (например `fastgames`), в поле current ip указать IP сервера.
2. Адрес приложения будет `https://fastgames.duckdns.org` (подставляйте свой поддомен ниже).

## 1. Пакеты и пользователь
```bash
apt update && apt install -y python3-venv python3-pip ffmpeg caddy ufw unzip
useradd -r -m -d /opt/fastgames -s /usr/sbin/nologin fastgames || true
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
```

## 2. Код
Скачать репозиторий с GitHub (Code → Download ZIP), загрузить на сервер (например в `/root/fg.zip`):
```bash
cd /root && unzip -o fg.zip
cp -r /root/FastGames-main/. /opt/fastgames/      # папка внутри архива может называться иначе
cd /opt/fastgames
python3 -m venv venv
venv/bin/pip install -r requirements.txt
mkdir -p data && chown -R fastgames:fastgames /opt/fastgames
```

## 3. Настройки
```bash
cp /opt/fastgames/deploy/fastgames.env.example /etc/fastgames.env
nano /etc/fastgames.env          # вписать BOT_TOKEN и APP_LINK
chmod 600 /etc/fastgames.env
```

## 4. Запуск сервера
```bash
cp /opt/fastgames/deploy/fastgames.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now fastgames
systemctl status fastgames        # должно быть active (running)
curl http://127.0.0.1:8000/api/health   # {"ok":true,"db":true}
```

## 5. HTTPS (Caddy сам получит сертификат)
```bash
cp /opt/fastgames/deploy/Caddyfile /etc/caddy/Caddyfile
nano /etc/caddy/Caddyfile        # заменить ВАШ-ПОДДОМЕН на свой (fastgames.duckdns.org целиком)
systemctl restart caddy
```
Проверка: открыть `https://ваш-поддомен.duckdns.org/api/health` в браузере.

## 6. Telegram
@BotFather → `/myapps` → выбрать приложение → Edit Web App URL → новый адрес `https://ваш-поддомен.duckdns.org`.
Если у бота есть кнопка меню, поменять и её (`/mybots` → бот → Bot Settings → Menu Button).

## Обновление кода позже
Залить новые `server.py` / `static/index.html` в `/opt/fastgames/`, затем:
```bash
chown -R fastgames:fastgames /opt/fastgames && systemctl restart fastgames
```

## Полезное
- Логи: `journalctl -u fastgames -f`
- Резервная копия комнат не нужна (они живут 2 дня), но файл базы: `/opt/fastgames/data/rooms.db`
- Перевыпустите токен бота в BotFather (`/revoke`), он ранее светился в переписке, и впишите новый в `/etc/fastgames.env`.


## Караоке: загрузка инструментала и сборка MP3
Пакет `yt-dlp` устанавливается из Python Package Index по `requirements.txt` (исходники стороннего проекта не изменяются). Для его работы на VPS обязателен `ffmpeg` (установлен командой выше). После выбора версий сервер начинает скачивать **только выбранный инструментал** в фоне. Оригинал не загружается. В конце записи сервер через FFmpeg собирает MP3 из инструментала и голосовых дорожек.
