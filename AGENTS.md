# AGENTS.md — Инженерные правила проекта `bdownload_bot`

Подробная карта всех модулей, схема БД и разбор ограничений — в [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Инструкция по VPS и диагностике — в [docs/DEPLOY.md](docs/DEPLOY.md).

## 1. Назначение и ограничения VPS
- Персональный Telegram-бот для быстрого скачивания видео, аудио (MP3) и фотокаруселей (YouTube, Shorts, TikTok, Instagram Reels/Posts, X, Reddit и др.).
- Целевой VPS (`ak1976.duckdns.org`, SSH alias `vps`): **1 vCPU (AMD Ryzen 9 3900), 1 ГБ RAM (+ 512 МБ swap), ~3.4–4 ГБ свободного диска**.
- **Не собирать Docker-образ на VPS.** Сборка и тесты идут в GitHub Actions → `ghcr.io/artemk27/download_bot:latest`. На VPS выполняется только `docker compose pull && docker compose up -d`.
- **Изоляция:** бот живёт в `/home/aleksey/download_bot` с лимитами `mem_limit: 512m` и `cpus: "0.75"`. Существующие `/home/docker/balans_v2` и `/home/docker/balans_bot` не трогать.
- **Никакого `tmpfs` в `compose.yaml`** — при 1 ГБ RAM временные файлы должны лежать на диске и удаляться сразу в `finally` (`JobQueue.job_workdir`).
- **Нулевое кэширование видео:** медиафайлы на диске не хранятся; SQLite (`data/bot.db`, WAL) держит белый список пользователей, заявки на доступ, настройки (`/report` `file_id`) и короткие `link_tokens` (TTL 24 ч). Для ускорения `yt-dlp` использует `--cache-dir /app/data/ytdlp_cache` (только JS-скрипты плеера), in-memory кэш метаданных на 5 мин и `--load-info-json` внутри задания.

## 2. Политика качества и медиа
- По умолчанию (авто): **720p**, если ≤ `AUTO_720P_MAX_MB` (10 МБ), иначе **480p** (≤ `HARD_MAX_MB` = 30 МБ), иначе **360p**. **1080p** не выбирается автоматически при наличии 720p/480p — только вручную (кнопкой или припиской `1080`) для роликов ≤ 30 сек и ≤ 25 МБ (тяжёлый одиночный 1080p-поток > 10 МБ и > 30 сек автоматически уменьшается до 720p/480p).
- Лимит длительности: 5 мин для целого видео, 2 мин для вырезаемого фрагмента (можно резать даже из часовых видео через `--download-sections`), 15 мин для MP3.
- Вертикальное видео (9:16): каноническое разрешение считается через `min(width, height)` (`720x1280` = 720p), а `ffprobe` учитывает `rotate`/`rotation`, чтобы видео не сплющивалось в Telegram.
- Предпочтение отдаётся нативному H.264 (`avc1`) + AAC (`mp4a`) с быстрым ремуксом (`-c copy -movflags +faststart`) или пережатием только аудио (`-c:v copy -c:a aac`). Любое перекодирование идёт строго в один поток (`-threads 1 -filter_threads 1` до `-i` и `-threads:v 1 -threads:a 1` после `-i`), с жёсткой проверкой финального размера.
- Подпроцессы (`yt-dlp`, `gallery-dl`, `ffmpeg`) на Linux запускаются с `start_new_session=True` и завершаются через `os.killpg` при таймауте и отмене.
- Альбомы Telegram отправляются группами до 10 элементов; одиночный остаток (например, 11-й файл) отправляется отдельно через `send_photo`/`send_video`.
- В Docker-образе обязательны `ffmpeg`, `deno` (JS runtime для YouTube EJS в `yt-dlp[default]`) и `gallery-dl` (фотокарусели Instagram и слайдшоу TikTok). Для YouTube используется `--extractor-args "youtube:skip=hls,translated_subs"`.

## 3. Безопасность и стиль
- Бот работает **только в личных сообщениях** и закрыт белым списком (`OWNER_USER_ID` + SQLite `allowed_users`).
- Никаких секретов в Git (`.env`, `data/`, `cookies/*.txt` в `.gitignore`, репозиторий публичный).
- Cookies для площадок монтируются read-only из `./cookies:/app/cookies:ro` (`instagram.txt`, `youtube.txt`, `tiktok.txt`, `twitter.txt`, `default.txt`) и копируются во временную папку задания (`workdir/cookies.txt`) перед передачей в `yt-dlp`.
- Перед коммитом обязательны `.venv\Scripts\ruff.exe check bot tests` и `.venv\Scripts\pytest.exe -v`.
