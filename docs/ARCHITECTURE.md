# Архитектура и карта файлов `bdownload_bot`

Документ описывает устройство проекта, ответственность каждого модуля, схему SQLite и инженерные инварианты, чтобы любой разработчик или ИИ-агент мог быстро продолжить работу без повторного чтения всей кодовой базы.

---

## 1. Поток обработки запроса

```text
Telegram Update (ЛС)
  │
  ▼
PrivateAccessMiddleware (bot/access.py)
  ├─ не ЛС → игнорируется
  ├─ не в белом списке → запись в access_requests + карточка владельцу (✅/❌)
  └─ разрешённый пользователь
        │
        ├─ Админ-команды (/users, /allow, /revoke, /setreport, /status) и auth:* → bot/access.py
        ├─ /start, /help, /report → bot/handlers.py
        ├─ Кнопка под видео dl:<token>:<action> → загрузка LinkToken из SQLite → _process_download()
        └─ Сообщение со ссылкой → parse_user_message() (bot/parser.py) → _process_download()
              │
              ▼
        JobQueue.acquire() + job_workdir() (bot/queue.py)
          │  (Semaphore(1), временная папка /tmp/bdownload_jobs/job_<hex>, удаление в finally)
          ▼
        Downloader.download() (bot/downloader.py)
          ├─ 1. resolve_url() — потоковое раскрытие коротких ссылок (vm.tiktok.com, pin.it и др.)
          ├─ 2. Копия cookies из /app/cookies (ro) в workdir/cookies.txt
          ├─ 3. Маршрутизация:
          │     • audio_only → _download_audio()
          │     • TikTok /photo/ → _download_carousel(want_tiktok_audio=True)
          │     • Instagram /p/ (без модификаторов) → один проход gallery-dl, при неудаче yt-dlp
          │     • Остальное → _probe_ytdlp() (с in-memory кэшем на 5 мин)
          ├─ 4. select_quality() (bot/quality.py) — выбор формата + списка альтернативных кнопок
          ├─ 5. Скачивание через yt-dlp --load-info-json workdir/info.json (без повторного probe/Deno)
          └─ 6. Постобработка (bot/media_tools.py):
                • видео → ensure_telegram_mp4() (copy / audio_only / single-thread x264) + make_thumbnail()
                • фото карусели → normalize_photo_for_telegram() (Pillow: EXIF, WebP→JPEG, ≤ 2560px)
                • аудио → extract_audio_mp3() (192k → 128k при превышении лимита)
              │
              ▼
        build_video_caption() / build_carousel_caption() (bot/captions.py)
              │
              ▼
        Telegram send_video / send_audio / send_media_group (чанки по 10, остаток 1 → send_photo/video)
              │
              ▼
        Удаление статусного сообщения + удаление workdir в finally
```

---

## 2. Карта файлов проекта

### Пакет `bot/`

| Файл | Назначение | Ключевые сущности |
|---|---|---|
| `bot/main.py` | Точка входа: инициализация БД, очистка осиротевших `job_*`, регистрация роутеров и slash-команд, polling и фоновый heartbeat (`/tmp/bot_heartbeat` раз в 15 с + очистка `link_tokens` раз в час). | `run()`, `_maintenance_loop()` |
| `bot/config.py` | Типизированная конфигурация из `.env` с валидацией всех лимитов и путей. | `Settings`, `load_settings()`, `MIB` |
| `bot/db.py` | Асинхронный слой SQLite (WAL, `busy_timeout=5000`, `asyncio.Lock` на запись). | `BotDatabase`, `AllowedUser`, `LinkToken` |
| `bot/parser.py` | Чистый парсер сообщений пользователя: извлечение URL, таймкодов (`3-10`, `1:05-1:20`), качества (`360`–`1080`) и флагов `mp3`/`audio`/`аудио`. Без сети. | `ParsedRequest`, `TimeRange`, `parse_user_message()` |
| `bot/quality.py` | Чистый движок выбора формата и альтернативных кнопок по длительности, кодекам и размеру. Без сети. | `RawFormat`, `QualityCandidate`, `select_quality()`, `build_tier_candidates()` |
| `bot/captions.py` | Извлечение описания/названия/хэштегов (TikTok/IG/Shorts/YouTube), экранирование HTML, обрезка под лимит 1024 символа и отдельная строка качества/веса `📹 720p · 6.4 МБ` для сообщения над видео. | `extract_caption_text()`, `build_video_caption()`, `format_video_meta_line()`, `build_carousel_caption()` |
| `bot/cookies.py` | Подбор файла cookies по домену (`youtube.txt`, `instagram.txt`, `tiktok.txt`, `twitter.txt`, `default.txt`). | `CookieStore` |
| `bot/queue.py` | Ограничитель конкурентности (`asyncio.Semaphore`), подсчёт очереди и контекстный менеджер временного каталога с гарантированным удалением. | `JobQueue` |
| `bot/media_tools.py` | Обёртки над `ffmpeg`, `ffprobe` и `Pillow`: метаданные с учётом `rotation`, быстрый remux, audio-only transcode, однопоточное сжатие `libx264`, превью ≤ 200 КБ, нормализация фото. | `MediaMeta`, `probe_media()`, `ensure_telegram_mp4()`, `make_thumbnail()`, `normalize_photo_for_telegram()`, `extract_audio_mp3()` |
| `bot/downloader.py` | Оркестратор `yt-dlp` и `gallery-dl`: раскрытие коротких ссылок, кэш метаданных, `--load-info-json`, нарезка `--download-sections`, карусели, маппинг ошибок на русский, логирование таймингов. *(~910 строк — первый кандидат на разделение на `ytdlp_runner.py` и `carousel.py`, если логика площадок будет расти.)* | `Downloader`, `VideoResult`, `AudioResult`, `CarouselResult`, `DownloadError`, `classify_ytdlp_error()` |
| `bot/access.py` | Middleware доступа (только ЛС + белый список), приём заявок с кнопками `✅ Одобрить`/`❌ Отклонить`, админ-команды (`/users`, `/allow`, `/revoke`, `/setreport`, `/status`). | `PrivateAccessMiddleware`, `build_admin_router()` |
| `bot/handlers.py` | Пользовательские хендлеры: `/start`, `/help`, `/report`, обработка ссылок, отправка видео/аудио/альбомов и callback-кнопок `dl:<token>:<action>`. | `build_download_router()`, `chunk_carousel_items()`, `REPORT_CAPTION` |

### Тесты `tests/`

| Файл | Что проверяет |
|---|---|
| `tests/test_parser.py` | Таймкоды, модификаторы качества/аудио, комбинации, некорректные диапазоны, числа внутри URL. |
| `tests/test_quality.py` | Авто 720p ≤ 10 МБ → 480p → 360p, вертикальные 720×1280, запрет авто-1080p, ручной 1080p (≤ 30 с, ≤ 25 МБ), 360p против 144p/240p, `vcodec=None` в Instagram, приоритет потоков со звуком, короткие нарезки из часовых видео. |
| `tests/test_captions.py` | Подписи для TikTok/Instagram/YouTube, фильтрация ссылок/хэштегов, HTML-экранирование, лимит 1024 символа, плашка качества и нарезки. |
| `tests/test_db.py` | Белый список, сохранение `/revoke` после рестарта, атомарность `decide_request`, `bot_settings`, TTL `link_tokens`. |
| `tests/test_queue.py` | Счётчик ожидающих при штатной работе, ошибке внутри задания и отмене ожидания; очистка `job_workdir`. |
| `tests/test_cookies.py` | Маппинг доменов на файлы cookies, игнорирование пустых файлов, fallback на `default.txt`. |
| `tests/test_downloader_logic.py` | Маршрутизация URL, классификация ошибок `yt-dlp`, сохранение порядка смешанных каруселей, чанкинг альбомов из 11 элементов. |

### Инфраструктура и документация

| Файл | Назначение |
|---|---|
| `Dockerfile` | Multi-stage образ `python:3.13-slim`: `ffmpeg`, бинарник `deno` (`denoland/deno:bin`), `yt-dlp[default]`, `gallery-dl`, `Pillow`, `HEALTHCHECK` по `/tmp/bot_heartbeat`. |
| `compose.yaml` | Прод-стек для VPS (`/home/aleksey/download_bot`): образ из GHCR, `mem_limit: 512m`, `cpus: "0.75"`, тома `./data` и `./cookies:ro`, ротация логов `5m × 3`. |
| `.github/workflows/build.yml` | CI/CD: `ruff` + `pytest` → сборка и публикация `ghcr.io/artemk27/download_bot:latest` (на `push`, `workflow_dispatch` и по понедельникам в `04:00 UTC` для обновления `yt-dlp`). |
| `pyproject.toml` | Зависимости Python 3.13, настройки `pytest` (`asyncio_mode = "auto"`) и `ruff` (`line-length = 100`). |
| `.env.example` | Шаблон всех переменных окружения с дефолтными лимитами. |
| `AGENTS.md` / `GEMINI.md` | Инженерные правила и быстрый контекст для ИИ-агентов. |
| `docs/DEPLOY.md` | Установка, обновление, cookies, `/report`, диагностика на VPS и памятка для ИИ-агента. |

---

## 3. Схема базы данных SQLite (`data/bot.db`)

Режим: `WAL`, `busy_timeout=5000`, все записи сериализованы через `asyncio.Lock`. Медиафайлы в БД не хранятся.

- **`allowed_users`** (`user_id PK`, `username`, `full_name`, `added_at`, `added_by`) — белый список доступа.
- **`access_requests`** (`user_id PK`, `username`, `full_name`, `status`, `requested_at`, `decided_at`) — заявки посторонних (`pending` / `approved` / `rejected`). Кулдаун 24 ч против спама; решение через `decide_request()` атомарно обновляет только `pending`.
- **`link_tokens`** (`token PK`, `user_id`, `url`, `trim_start`, `trim_end`, `created_at`) — 8-символьные hex-токены для inline-кнопок `dl:<token>:<action>` (автоочистка по `LINK_TOKEN_TTL_HOURS=24`).
- **`bot_settings`** (`key PK`, `value`) — служебные ключи: `initial_allowed_seeded` (чтобы `/revoke` не откатывался при перезапуске), `report_file_id` и `report_file_sig` (для мгновенной отправки `/report`).

---

## 4. Инженерные инварианты и «грабли»

Не нарушай эти пункты при дальнейших правках:

1. **Read-only cookies:** том `./cookies:/app/cookies:ro` монтируется только на чтение, но `yt-dlp` при выходе перезаписывает файл из `--cookies`. Поэтому `Downloader._prepare_cookie_copy()` всегда копирует файл в `workdir/cookies.txt`.
2. **Ограничение потоков `ffmpeg`:** на 1 vCPU и 384 МБ RAM `-threads 1` перед `-i` ограничивает только декодер. Для `libx264` и `aac` обязательно передавать `-filter_threads 1` до `-i` и `-threads:v 1 -threads:a 1` после `-i` (а для `--download-sections` — `--downloader-args "ffmpeg_o:-threads 1"`).
3. **Завершение дочерних процессов:** `yt-dlp` порождает дочерние `ffmpeg` и `deno`. На Linux процессы запускаются с `start_new_session=True` и убиваются группой (`os.killpg`) и по таймауту, и при `asyncio.CancelledError`.
4. **Никакого `tmpfs`:** на VPS 961 МБ RAM; временные загрузки живут на диске (`/tmp/bdownload_jobs/job_*`) и удаляются в `finally`.
5. **YouTube EJS и скорость:** в образе обязательны `deno` + `yt-dlp[default]`. Для исключения двойного прогона Deno первый probe сохраняется в `workdir/info.json` и скачивание идёт через `--load-info-json`; JS-скрипты плеера кэшируются в `/app/data/ytdlp_cache`, а `--extractor-args "youtube:skip=hls,translated_subs"` убирает лишнюю загрузку `.m3u8` и автосубтитров. Лимит `mem_limit: 512m` предотвращает сброс кучи V8 (Deno) в swap.
6. **Вертикальное видео (9:16):** каноническое разрешение в `quality.py` считается через `min(width, height)` (`720×1280` = 720p), а `ffprobe` в `media_tools.py` учитывает `tags.rotate` и `side_data_list.rotation`, меняя местами `width`/`height` при повороте на 90°/270°.
7. **Telegram MediaGroup:** `send_media_group` принимает строго от 2 до 10 элементов. Если в карусели 11 файлов (`10 + 1`), одиночный остаток отправляется через `send_photo`/`send_video`.
8. **Жёсткие лимиты размера:** Telegram Bot API ограничивает загрузку 50 МБ; политика бота ограничивает авторежим 10 МБ для 720p / 30 МБ максимум и 25 МБ для ручного 1080p (≤ 30 с). Проверка размера выполняется строго после любого пути `ffmpeg`.
