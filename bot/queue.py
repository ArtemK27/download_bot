"""Concurrency limiter and guaranteed temporary directory cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path


class JobQueue:
    def __init__(self, max_concurrent: int, tmp_root: Path) -> None:
        self._sem = asyncio.Semaphore(max_concurrent)
        self._tmp_root = tmp_root
        self._waiting = 0
        self._active = 0

    @property
    def active_count(self) -> int:
        return self._active

    @property
    def waiting_count(self) -> int:
        return self._waiting

    def cleanup_stale_workdirs(self) -> int:
        """Remove any leftover temp folders from a previous crash on startup."""
        if not self._tmp_root.exists():
            self._tmp_root.mkdir(parents=True, exist_ok=True)
            return 0
        removed = 0
        for child in self._tmp_root.iterdir():
            if child.is_dir() and child.name.startswith("job_"):
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        return removed

    @contextlib.contextmanager
    def job_workdir(self) -> Iterator[Path]:
        self._tmp_root.mkdir(parents=True, exist_ok=True)
        workdir = self._tmp_root / f"job_{secrets.token_hex(6)}"
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            yield workdir
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    @contextlib.asynccontextmanager
    async def acquire(
        self,
        on_queued: Callable[[int], Awaitable[None]] | None = None,
    ) -> AsyncIterator[None]:
        if self._sem.locked():
            self._waiting += 1
            position = self._waiting
            if on_queued is not None:
                await on_queued(position)
            try:
                async with self._sem:
                    self._waiting = max(0, self._waiting - 1)
                    self._active += 1
                    try:
                        yield
                    finally:
                        self._active = max(0, self._active - 1)
            except BaseException:
                self._waiting = max(0, self._waiting - 1)
                raise
        else:
            async with self._sem:
                self._active += 1
                try:
                    yield
                finally:
                    self._active = max(0, self._active - 1)
