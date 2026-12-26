"""Caption extraction and formatting for Telegram videos and carousels."""

from __future__ import annotations

import html
import re
from urllib.parse import urlparse

from bot.config import MIB
from bot.parser import TimeRange

TELEGRAM_CAPTION_LIMIT = 1000
MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

SHORTFORM_HOSTS: tuple[str, ...] = (
    "tiktok.com",
    "instagram.com",
    "instagr.am",
    "x.com",
    "twitter.com",
    "reddit.com",
)


def _is_shortform_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    if any(host == h or host.endswith(f".{h}") for h in SHORTFORM_HOSTS):
        return True
    if ("youtube.com" in host or host == "youtu.be") and "/shorts/" in path:
        return True
    return False


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    lines = [line.rstrip() for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    cleaned = "\n".join(lines).strip()
    return MULTI_NEWLINE_RE.sub("\n\n", cleaned)


def extract_caption_text(title: str | None, description: str | None, url: str) -> str:
    clean_title = _clean_text(title)
    clean_desc = _clean_text(description)

    if _is_shortform_url(url):
        return clean_desc or clean_title

    if clean_title and clean_desc:
        if clean_desc.lower() == clean_title.lower():
            return clean_title
        return f"{clean_title}\n\n{clean_desc}"
    return clean_title or clean_desc


def _truncate_html_safe(plain_text: str, max_html_len: int) -> str:
    if max_html_len <= 1:
        return ""
    escaped = html.escape(plain_text)
    if len(escaped) <= max_html_len:
        return escaped

    budget = max_html_len - 1
    lo, hi = 0, len(plain_text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(html.escape(plain_text[:mid])) <= budget:
            lo = mid
        else:
            hi = mid - 1
    trimmed = plain_text[:lo].rstrip(" ,;:\n-")
    if " " in trimmed and lo < len(plain_text):
        word_safe = trimmed.rsplit(" ", 1)[0].rstrip(" ,;:\n-")
        if len(word_safe) >= int(len(trimmed) * 0.6):
            trimmed = word_safe
    return f"{html.escape(trimmed)}…" if trimmed else ""


def format_video_meta_line(
    chosen_height: int,
    size_bytes: int,
    trim: TimeRange | None = None,
) -> str:
    size_mb = size_bytes / MIB
    line = f"📹 <b>{chosen_height}p</b> · {size_mb:.1f} МБ"
    if trim is not None:
        line = f"{line} · ✂️ {trim.format_label()}"
    return line


def build_video_caption(
    title: str | None,
    description: str | None,
    url: str,
) -> str | None:
    """Build Telegram HTML caption containing only video description/title/hashtags."""
    body_plain = extract_caption_text(title, description, url)
    if not body_plain:
        return None
    body_html = _truncate_html_safe(body_plain, TELEGRAM_CAPTION_LIMIT)
    return body_html or None


def build_carousel_caption(
    title: str | None,
    description: str | None,
    url: str,
) -> str | None:
    body_plain = extract_caption_text(title, description, url)
    if not body_plain:
        return None
    body_html = _truncate_html_safe(body_plain, 950)
    return body_html or None
