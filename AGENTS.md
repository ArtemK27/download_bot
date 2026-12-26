# AGENTS.md — Инженерные правила проекта `bdownload_bot`

## 1. Назначение и ограничения VPS
- Персональный Telegram-бот для быстрого скачивания видео, аудио (MP3) и фотокаруселей (YouTube, Shorts, TikTok, Instagram Reels/Posts, X, Reddit и др.).
- Целевой VPS (`ak1976.duckdns.org`): **1 vCPU (AMD Ryzen 9 3900), 1 ГБ RAM (+ 512 МБ swap), ~4 ГБ свободного диска**.
- **Не собирать Docker-образ на VPS.** Сборка и тесты идут в GitHub Actions → `ghcr.io/artemk27/download_bot:latest`. На VPS выполняется только `docker compose pull && docker compose up -d`.
- **Изоляция:** бот живёт в `/home/aleksey/download_bot` с лимитами `mem_limit: 384m` и `cpus: "0.75"`. Существующие `/home/docker/balans_v2` и `/home/docker/balans_bot` не трогать.
- **Никакого `tmpfs` в `compose.yaml`** — при 1 ГБ RAM временные файлы должны лежать на диске и удаляться сразу в `finally` (`JobQueue.job_workdir`).
- **Нулевое кэширование видео:** медиафайлы на диске не хранятся; SQLite (`data/bot.db`, WAL) держит белый список пользователей, заявки на доступ, настройки (`/report` `file_id`) и короткие `link_tokens` (TTL 24 ч). Для ускорения `yt-dlp` использует `--cache-dir /app/data/ytdlp_cache` (только JS-скрипты плеера) и `--load-info-json` внутри задания.

## 2. Политика качества и медиа
- По умолчанию (авто): **720p**, если ≤ `AUTO_720P_MAX_MB` (10 МБ), иначе **480p** (≤ `HARD_MAX_MB` = 30 МБ), иначе **360p**. **1080p** никогда не выбирается автоматически — только вручную (кнопкой или припиской `1080`) для роликов ≤ 30 сек и ≤ 25 МБ.
- Лимит длительности: 5 мин для целого видео, 2 мин для вырезаемого фрагмента (можно резать даже из часовых видео через `--download-sections`), 15 мин для MP3.
- Вертикальное видео (9:16): каноническое разрешение считается через `min(width, height)` (`720x1280` = 720p), а `ffprobe` учитывает `rotate`/`rotation`, чтобы видео не сплющивалось в Telegram.
- Предпочтение отдаётся нативному H.264 (`avc1`) + AAC (`mp4a`) с быстрым ремуксом (`-c copy -movflags +faststart`). Любое перекодирование идёт строго в `-threads 1`.
- В Docker-образе обязательны `ffmpeg`, `deno` (JS runtime для YouTube EJS в `yt-dlp[default]`) и `gallery-dl` (фотокарусели Instagram и слайдшоу TikTok).

## 3. Безопасность и стиль
- Бот работает **только в личных сообщениях** и закрыт белым списком (`OWNER_USER_ID` + SQLite `allowed_users`).
- Никаких секретов в Git (`.env`, `data/`, `cookies/*.txt` в `.gitignore`).
- Cookies для площадок (при необходимости) монтируются read-only из `./cookies:/app/cookies:ro` (`instagram.txt`, `youtube.txt`, `tiktok.txt`, `twitter.txt`, `default.txt`).
- Перед коммитом обязательны `ruff check bot tests` и `pytest -v`.
