# GEMINI.md — Быстрый контекст проекта `bdownload_bot`

Локальная рабочая папка: `d:\My creation\programming\Antigravity\zOTHER\bDowload_bot`  
GitHub-репозиторий (публичный): `https://github.com/ArtemK27/download_bot`  
Docker-образ: `ghcr.io/artemk27/download_bot:latest`  
Telegram-бот: `@chernokiv27_bot` (только ЛС, закрыт белым списком)

## Куда смотреть первым делом

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — полная карта всех файлов (`bot/`, `tests/`, Docker/CI), поток обработки запроса, схема SQLite и инженерные «грабли».
- **[AGENTS.md](AGENTS.md)** — обязательные инженерные правила и политика качества.
- **[docs/DEPLOY.md](docs/DEPLOY.md)** — деплой, обновление, cookies, `/report` и диагностика на VPS.
- **[README.md](README.md)** — команды бота, модификаторы и локальный запуск.

## Окружение и деплой

- **Локально (Windows 11, PowerShell 5.1):**
  - Python 3.13 управляется через `uv` и виртуальное окружение `.venv` (не глобальный `python`).
  - Проверки перед коммитом:
    ```powershell
    .venv\Scripts\ruff.exe check bot tests
    .venv\Scripts\pytest.exe -v
    ```
- **VPS (`ssh vps`, хост `ak1976.duckdns.org`, Хельсинки):**
  - Ресурсы: 1 vCPU (AMD Ryzen 9 3900), 961 МБ RAM + 512 МБ swap, ~3.4 ГБ свободного диска.
  - Каталог бота: **`/home/aleksey/download_bot`** (работает без `sudo`, пользователь `aleksey` в группе `docker`).
  - Контейнер: `bdownload_bot` (`mem_limit: 384m`, `cpus: "0.75"`).
  - Соседние проекты `/home/docker/balans_v2` (`balans_prod`, `balans_caddy`) и `/home/docker/balans_bot` **не трогать**.
  - Образ собирается **только в GitHub Actions**, на VPS выполняется `git pull --ff-only && docker compose pull && docker compose up -d`.

## Безопасность

- Репозиторий **публичный**: никогда не коммить `.env`, `BOT_TOKEN`, GitHub PAT, `data/`, `cookies/*.txt` и личные числовые ID.
- При добавлении/удалении модулей или изменении контрактов обязательно обновляй [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [AGENTS.md](AGENTS.md) и этот файл.
