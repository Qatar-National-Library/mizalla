"""Shared multi-threaded runner and rate limiter for bulk sending services.

Designed specifically for SQLite safety: worker threads only perform CPU/network
work (template rendering and HTTP calls) and push result records onto a queue.
The single coordinator thread drains the queue and commits batches to SQLite,
eliminating per-recipient commit overhead and ``database is locked`` errors.
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")
R = TypeVar("R")

DEFAULT_CHUNK_SIZE = 1000
DEFAULT_BATCH_SIZE = 100
DEFAULT_FLUSH_INTERVAL = 2.0


def compute_worker_count(
    total_recipients: int,
    max_threads: int,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> int:
    """Scale worker thread count smoothly with list size.

    Small lists (<= chunk_size) stay single-threaded; large lists scale up to
    ``max_threads`` without needing a separate threshold code path.
    """
    if total_recipients <= 0 or max_threads <= 1:
        return 1
    effective_chunk = max(1, chunk_size)
    needed = math.ceil(total_recipients / effective_chunk)
    return max(1, min(int(max_threads), needed))


class RateLimiter:
    """Thread-safe pacer limiting calls across all workers to ``max_per_second``.

    A value of ``<= 0`` disables pacing (no-op). Each caller reserves its next
    time slot under the lock and sleeps *outside* the lock so threads do not
    serialise while waiting.
    """

    def __init__(
        self,
        max_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_per_second = float(max_per_second or 0.0)
        self._interval = (1.0 / self.max_per_second) if self.max_per_second > 0 else 0.0
        self._clock = clock
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def acquire(self) -> None:
        if self._interval <= 0.0:
            return
        with self._lock:
            now = self._clock()
            if now >= self._next_slot:
                self._next_slot = now + self._interval
                wait = 0.0
            else:
                wait = self._next_slot - now
                self._next_slot += self._interval
        if wait > 0.0:
            self._sleep(wait)


def run_parallel_sends(
    items: Sequence[T],
    worker_fn: Callable[[int, T], R | None],
    *,
    on_batch: Callable[[list[R]], None],
    is_cancelled: Callable[[], bool] | None = None,
    max_workers: int = 1,
    batch_size: int = DEFAULT_BATCH_SIZE,
    flush_interval: float = DEFAULT_FLUSH_INTERVAL,
) -> None:
    """Process ``items`` with up to ``max_workers`` threads and flush results in batches.

    ``worker_fn(idx, item)`` must NOT touch SQLAlchemy's ``db.session``; it runs
    on background threads and returns a plain result payload (or ``None`` to
    skip). ``on_batch(results)`` always runs on the calling coordinator thread.
    """
    total = len(items)
    if total == 0:
        return

    effective_workers = max(1, min(int(max_workers), total))
    effective_batch_size = max(1, int(batch_size))

    # Fast single-threaded path: no worker threads spawned, still batches DB writes.
    if effective_workers == 1:
        batch: list[R] = []
        last_flush = time.monotonic()
        for idx, item in enumerate(items):
            if is_cancelled and is_cancelled():
                break
            try:
                res = worker_fn(idx, item)
            except Exception:
                logger.exception("Bulk runner worker_fn failed for index %d", idx)
                continue
            if res is not None:
                batch.append(res)
            now = time.monotonic()
            if batch and (len(batch) >= effective_batch_size or (now - last_flush) >= flush_interval):
                on_batch(batch)
                batch = []
                last_flush = now
        if batch:
            on_batch(batch)
        return

    # Multi-threaded path: workers pull indices lazily and push results to a queue.
    cursor = [0]
    cursor_lock = threading.Lock()
    result_q: queue.Queue[R] = queue.Queue()

    def _worker() -> None:
        while True:
            if is_cancelled and is_cancelled():
                return
            with cursor_lock:
                if cursor[0] >= total:
                    return
                idx = cursor[0]
                cursor[0] += 1
            try:
                res = worker_fn(idx, items[idx])
            except Exception:
                logger.exception("Bulk runner worker_fn failed for index %d", idx)
                continue
            if res is not None:
                result_q.put(res)

    threads = [
        threading.Thread(target=_worker, name=f"bulk-worker-{i}", daemon=True)
        for i in range(effective_workers)
    ]
    for t in threads:
        t.start()

    batch = []
    last_flush = time.monotonic()
    while True:
        any_alive = any(t.is_alive() for t in threads)
        try:
            res = result_q.get(timeout=0.05)
            batch.append(res)
            # Opportunistically drain already-queued items up to batch_size.
            while len(batch) < effective_batch_size:
                try:
                    batch.append(result_q.get_nowait())
                except queue.Empty:
                    break
        except queue.Empty:
            if not any_alive:
                break

        now = time.monotonic()
        if batch and (len(batch) >= effective_batch_size or (now - last_flush) >= flush_interval):
            on_batch(batch)
            batch = []
            last_flush = now

    for t in threads:
        t.join()

    # Drain anything pushed right as the last worker exited.
    while True:
        try:
            batch.append(result_q.get_nowait())
        except queue.Empty:
            break
    if batch:
        on_batch(batch)
