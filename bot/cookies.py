"""Per-domain Netscape cookie file resolver."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

DOMAIN_COOKIE_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (("youtube.com", "youtu.be"), "youtube.txt"),
    (("instagram.com", "instagr.am"), "instagram.txt"),
    (("tiktok.com",), "tiktok.txt"),
    (("x.com", "twitter.com"), "twitter.txt"),
)


class CookieStore:
    def __init__(self, cookies_dir: Path) -> None:
        self._dir = cookies_dir

    @property
    def cookies_dir(self) -> Path:
        return self._dir

    def _valid_file(self, filename: str) -> Path | None:
        path = self._dir / filename
        if path.is_file() and path.stat().st_size > 0:
            return path
        return None

    def expected_filename_for_url(self, url: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        for suffixes, filename in DOMAIN_COOKIE_MAP:
            for suffix in suffixes:
                if host == suffix or host.endswith(f".{suffix}"):
                    return filename
        return "default.txt"

    def resolve_for_url(self, url: str) -> Path | None:
        if not self._dir.is_dir():
            return None
        preferred = self.expected_filename_for_url(url)
        found = self._valid_file(preferred)
        if found is not None:
            return found
        if preferred != "default.txt":
            return self._valid_file("default.txt")
        return None

    def list_available(self) -> list[str]:
        if not self._dir.is_dir():
            return []
        return sorted(
            p.name
            for p in self._dir.iterdir()
            if p.is_file() and p.suffix == ".txt" and p.stat().st_size > 0
        )
