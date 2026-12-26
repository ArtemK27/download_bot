"""Pure message parser for URLs, trim timecodes, quality flags, and audio mode."""

from __future__ import annotations

import re
from dataclasses import dataclass

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
TRAILING_URL_PUNCT = ".,);>]\"'"

TIMECODE_TOKEN_PATTERN = r"(?:\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2}|\d+)(?:\.\d+)?"
RANGE_RE = re.compile(
    rf"(?<!\S)({TIMECODE_TOKEN_PATTERN})\s*[-–—]\s*({TIMECODE_TOKEN_PATTERN})(?!\S)"
)
COLON_TIMECODE_RE = re.compile(r"^(?:\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})(?:\.\d+)?$")

QUALITY_TOKENS: dict[str, int] = {
    "360": 360,
    "360p": 360,
    "480": 480,
    "480p": 480,
    "720": 720,
    "720p": 720,
    "1080": 1080,
    "1080p": 1080,
}

AUDIO_TOKENS: frozenset[str] = frozenset({"mp3", "audio", "аудио", "музыка"})


class ParseError(ValueError):
    """Raised when user modifiers (e.g. trim range) are syntactically invalid."""


def format_seconds(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


@dataclass(frozen=True, slots=True)
class TimeRange:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def format_label(self) -> str:
        return f"{format_seconds(self.start)}-{format_seconds(self.end)}"


@dataclass(frozen=True, slots=True)
class ParsedRequest:
    url: str
    trim: TimeRange | None = None
    requested_height: int | None = None
    audio_only: bool = False


def parse_timecode(text: str) -> float:
    raw = text.strip()
    if not raw:
        raise ParseError("Пустой таймкод.")
    parts = raw.split(":")
    try:
        if len(parts) == 1:
            value = float(parts[0])
            if value < 0:
                raise ParseError("Таймкод не может быть отрицательным.")
            return value
        if len(parts) == 2:
            minutes = int(parts[0])
            seconds = float(parts[1])
            if minutes < 0 or seconds < 0 or seconds >= 60:
                raise ParseError(f"Неверный таймкод: {raw} (секунды должны быть меньше 60).")
            return minutes * 60 + seconds
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
            if hours < 0 or minutes < 0 or minutes >= 60 or seconds < 0 or seconds >= 60:
                raise ParseError(f"Неверный таймкод: {raw}.")
            return hours * 3600 + minutes * 60 + seconds
    except ValueError as exc:
        raise ParseError(f"Не удалось разобрать таймкод: {raw}.") from exc
    raise ParseError(f"Не удалось разобрать таймкод: {raw}.")


def _build_time_range(start_raw: str, end_raw: str) -> TimeRange:
    start = parse_timecode(start_raw)
    end = parse_timecode(end_raw)
    if end <= start:
        raise ParseError(
            "Неверный таймкод: конец должен быть больше начала (пример: 0:03-0:10)."
        )
    return TimeRange(start=start, end=end)


def parse_user_message(text: str) -> ParsedRequest | None:
    if not text:
        return None
    url_match = URL_RE.search(text)
    if url_match is None:
        return None

    raw_url = url_match.group(0)
    url = raw_url.rstrip(TRAILING_URL_PUNCT)
    if not url:
        return None

    remainder = f"{text[:url_match.start()]} {text[url_match.end():]}".strip()
    trim: TimeRange | None = None
    requested_height: int | None = None
    audio_only = False

    range_match = RANGE_RE.search(remainder)
    if range_match is not None:
        trim = _build_time_range(range_match.group(1), range_match.group(2))
        remainder = f"{remainder[:range_match.start()]} {remainder[range_match.end():]}".strip()

    tokens = [tok.strip(".,;()[]") for tok in remainder.split() if tok.strip(".,;()[]")]
    colon_times: list[str] = []

    for tok in tokens:
        low = tok.lower()
        if low in AUDIO_TOKENS:
            audio_only = True
            continue
        if low in QUALITY_TOKENS:
            requested_height = QUALITY_TOKENS[low]
            continue
        if trim is None and COLON_TIMECODE_RE.match(tok):
            colon_times.append(tok)

    if trim is None and len(colon_times) >= 2:
        trim = _build_time_range(colon_times[0], colon_times[1])

    return ParsedRequest(
        url=url,
        trim=trim,
        requested_height=requested_height,
        audio_only=audio_only,
    )
