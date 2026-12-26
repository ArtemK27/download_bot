"""Typed application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MIB = 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got {raw!r}") from exc


def _env_int_tuple(name: str) -> tuple[int, ...]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return ()
    result: list[int] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            uid = int(item)
        except ValueError as exc:
            raise ValueError(f"Invalid user ID in {name}: {item!r}") from exc
        if uid > 0 and uid not in result:
            result.append(uid)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    owner_user_id: int
    allowed_user_ids: tuple[int, ...] = ()
    data_dir: Path = Path("/app/data")
    cookies_dir: Path = Path("/app/cookies")
    tmp_dir: Path = Path("/tmp/bdownload_jobs")
    max_duration_sec: int = 300
    max_trim_duration_sec: int = 120
    auto_720p_max_mb: float = 10.0
    hard_max_mb: float = 30.0
    manual_1080p_max_mb: float = 25.0
    manual_1080p_max_duration_sec: int = 30
    audio_max_mb: float = 30.0
    audio_max_duration_sec: int = 900
    max_concurrent_jobs: int = 1
    download_timeout_sec: int = 180
    link_token_ttl_hours: int = 24
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not self.bot_token.strip():
            raise ValueError("BOT_TOKEN must be set")
        if self.owner_user_id <= 0:
            raise ValueError("OWNER_USER_ID must be a positive Telegram user ID")
        if not (0 < self.auto_720p_max_mb <= self.hard_max_mb <= 49.0):
            raise ValueError(
                "Limits must satisfy 0 < AUTO_720P_MAX_MB <= HARD_MAX_MB <= 49.0"
            )
        if not (0 < self.manual_1080p_max_mb <= 49.0):
            raise ValueError("MANUAL_1080P_MAX_MB must be in (0, 49.0]")
        if not (0 < self.audio_max_mb <= 49.0):
            raise ValueError("AUDIO_MAX_MB must be in (0, 49.0]")
        if self.max_duration_sec <= 0 or self.max_trim_duration_sec <= 0:
            raise ValueError("Duration limits must be positive")
        if self.manual_1080p_max_duration_sec <= 0 or self.audio_max_duration_sec <= 0:
            raise ValueError("Duration limits must be positive")
        if self.max_concurrent_jobs <= 0:
            raise ValueError("MAX_CONCURRENT_JOBS must be >= 1")
        if self.download_timeout_sec <= 0:
            raise ValueError("DOWNLOAD_TIMEOUT_SEC must be > 0")
        if self.link_token_ttl_hours <= 0:
            raise ValueError("LINK_TOKEN_TTL_HOURS must be > 0")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"

    @property
    def auto_720p_max_bytes(self) -> int:
        return int(self.auto_720p_max_mb * MIB)

    @property
    def hard_max_bytes(self) -> int:
        return int(self.hard_max_mb * MIB)

    @property
    def manual_1080p_max_bytes(self) -> int:
        return int(self.manual_1080p_max_mb * MIB)

    @property
    def audio_max_bytes(self) -> int:
        return int(self.audio_max_mb * MIB)


def load_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    owner_user_id = _env_int("OWNER_USER_ID", 0)
    return Settings(
        bot_token=bot_token,
        owner_user_id=owner_user_id,
        allowed_user_ids=_env_int_tuple("ALLOWED_USER_IDS"),
        data_dir=Path(os.getenv("DATA_DIR", "/app/data")),
        cookies_dir=Path(os.getenv("COOKIES_DIR", "/app/cookies")),
        tmp_dir=Path(os.getenv("TMP_DIR", "/tmp/bdownload_jobs")),
        max_duration_sec=_env_int("MAX_DURATION_SEC", 300),
        max_trim_duration_sec=_env_int("MAX_TRIM_DURATION_SEC", 120),
        auto_720p_max_mb=_env_float("AUTO_720P_MAX_MB", 10.0),
        hard_max_mb=_env_float("HARD_MAX_MB", 30.0),
        manual_1080p_max_mb=_env_float("MANUAL_1080P_MAX_MB", 25.0),
        manual_1080p_max_duration_sec=_env_int("MANUAL_1080P_MAX_DURATION_SEC", 30),
        audio_max_mb=_env_float("AUDIO_MAX_MB", 30.0),
        audio_max_duration_sec=_env_int("AUDIO_MAX_DURATION_SEC", 900),
        max_concurrent_jobs=_env_int("MAX_CONCURRENT_JOBS", 1),
        download_timeout_sec=_env_int("DOWNLOAD_TIMEOUT_SEC", 180),
        link_token_ttl_hours=_env_int("LINK_TOKEN_TTL_HOURS", 24),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
