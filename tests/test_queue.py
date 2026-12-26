"""Tests for bot.queue waiting counter and workdir cleanup."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from bot.queue import JobQueue


async def test_queue_waiting_counter_on_error_and_cancel(tmp_path: Path) -> None:
    q = JobQueue(max_concurrent=1, tmp_root=tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    queued_positions: list[int] = []

    async def holder() -> None:
        async with q.acquire():
            started.set()
            await release.wait()

    async def waiter_fails_inside_job() -> None:
        async def on_q(pos: int) -> None:
            queued_positions.append(pos)

        async with q.acquire(on_queued=on_q):
            raise RuntimeError("boom inside job")

    async def waiter_cancelled() -> None:
        async with q.acquire():
            pass

    t1 = asyncio.create_task(holder())
    await started.wait()

    t2 = asyncio.create_task(waiter_fails_inside_job())
    await asyncio.sleep(0.02)
    assert q.waiting_count == 1
    assert queued_positions == [1]

    t3 = asyncio.create_task(waiter_cancelled())
    await asyncio.sleep(0.02)
    assert q.waiting_count == 2

    t3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t3
    assert q.waiting_count == 1

    release.set()
    await t1
    with pytest.raises(RuntimeError, match="boom"):
        await t2

    assert q.waiting_count == 0
    assert q.active_count == 0


def test_job_workdir_cleans_up_on_exception(tmp_path: Path) -> None:
    q = JobQueue(max_concurrent=1, tmp_root=tmp_path)
    created: Path | None = None
    with pytest.raises(ValueError):
        with q.job_workdir() as wd:
            created = wd
            (wd / "temp.mp4").write_bytes(b"123")
            raise ValueError("fail")
    assert created is not None
    assert not created.exists()
