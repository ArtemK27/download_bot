# Развёртывание, обновление и диагностика `bdownload_bot` на VPS

Бот работает в изолированном каталоге `/home/aleksey/download_bot` (без `sudo`) и не пересекается с `/home/docker/balans_v2` и `/home/docker/balans_bot`.

## 1. Первичная установка на VPS

```bash
mkdir -p /home/aleksey/download_bot/data /home/aleksey/download_bot/cookies
cd /home/aleksey/download_bot
git clone https://github.com/ArtemK27/download_bot.git .
cp .env.example .env
nano .env
chmod 600 .env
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
cd /home/aleksey/download_bot
git pull --ff-only
docker compose pull
docker compose up -d
docker image prune -f
```

## 3. Подключение cookies (опционально)

Если Instagram или YouTube начнёт просить авторизацию с IP сервера, экспортируйте cookies в формате Netscape (`cookies.txt`) и положите файл в `/home/aleksey/download_bot/cookies/`:

- `instagram.txt` — для Instagram
- `youtube.txt` — для YouTube / Shorts
- `tiktok.txt` — для TikTok
- `twitter.txt` — для X / Twitter
- `default.txt` — запасной файл для остальных сайтов

Перезапускать контейнер после добавления файла не нужно — бот подхватит его автоматически (проверить можно командой `/status` в Telegram). Внутри контейнера том смонтирован `:ro`, а перед передачей в `yt-dlp` файл копируется во временную папку задания.

## 4. Видео для команды `/report`

Самый простой способ — отправить нужное видео боту в ЛС с подписью `/setreport` (или ответить `/setreport` на видео).
Альтернативно можно положить файл `/home/aleksey/download_bot/data/report_video.mp4` на сервер — бот сам загрузит его при первом `/report` и закэширует Telegram `file_id`.

## 5. Диагностика и логи на VPS

Подключение с рабочего ПК настроено через SSH alias `vps` (`ssh vps`):

```bash
cd /home/aleksey/download_bot

# Статус контейнера и healthcheck (должен быть Up ... (healthy))
docker compose ps

# Последние логи и тайминги загрузок
docker compose logs --tail=50 -f

# Потребление RAM/CPU контейнерами и свободные ресурсы VPS
docker stats --no-stream
free -h
df -h /
```

В логах после каждого скачивания пишется диагностическая строка:

```text
download_done platform=youtube cache_hit=False resolve_ms=0 probe_ms=... download_ms=... ffmpeg_ms=... ffmpeg_mode=copy thumb_ms=... total_ms=... size_mb=...
```

- `cache_hit=True` — метаданные взяты из 5-минутного in-memory кэша (например, при нажатии кнопки `⬆️ 720p` / `🎵 Только MP3`).
- `ffmpeg_mode=copy` — быстрый ремукс без перекодирования; `audio_only` — пережатие только аудио; `reencode` — однопоточное перекодирование `libx264`.

## 6. Памятка для ИИ-агента

1. **Не собирать Docker-образ на VPS** (1 vCPU, 1 ГБ RAM) — пуш в `main` → дождаться GitHub Actions → на VPS выполнить `git pull --ff-only && docker compose pull && docker compose up -d && docker image prune -f`.
2. **Не трогать `/home/docker/balans_v2` и `/home/docker/balans_bot`.**
3. **Не коммитить секреты:** репозиторий `ArtemK27/download_bot` публичный; `.env`, `data/`, `cookies/*.txt` всегда остаются только на VPS.
4. **После обновления проверять по факту:** `docker compose ps` (`healthy`), логи polling (`Run polling for bot ...`), `free -h` и `df -h /`.
