# Развёртывание и обновление `bdownload_bot` на VPS

Бот работает в изолированном каталоге `/home/docker/bdownload_bot` и не пересекается с `balans_v2` и `balans_bot`.

## 1. Первичная установка на VPS

```bash
mkdir -p /home/docker/bdownload_bot/data /home/docker/bdownload_bot/cookies
cd /home/docker/bdownload_bot
git clone https://github.com/ArtemK27/bdownload_bot.git .
cp .env.example .env
nano .env
```

Заполните в `.env` минимум две переменные:

```env
BOT_TOKEN=<токен_от_BotFather>
OWNER_USER_ID=<ваш_telegram_user_id>
```

Запуск:

```bash
docker compose pull
docker compose up -d
docker compose ps
docker compose logs --tail=50 -f
```

## 2. Обновление (и свежее `yt-dlp`)

Образ собирается автоматически в GitHub Actions при каждом `git push` в `main`, по расписанию каждый понедельник в `04:00 UTC` и вручную через кнопку **Run workflow**.

```bash
cd /home/docker/bdownload_bot
docker compose pull
docker compose up -d
docker image prune -f
```

## 3. Подключение cookies (опционально)

Если Instagram или YouTube начнёт просить авторизацию с IP сервера, экспортируйте cookies в формате Netscape (`cookies.txt`) и положите файл в `/home/docker/bdownload_bot/cookies/`:

- `instagram.txt` — для Instagram
- `youtube.txt` — для YouTube / Shorts
- `tiktok.txt` — для TikTok
- `twitter.txt` — для X / Twitter
- `default.txt` — запасной файл для остальных сайтов

Перезапускать контейнер после добавления файла не нужно — бот подхватит его автоматически (проверить можно командой `/status` в Telegram).
