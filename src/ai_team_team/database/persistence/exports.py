"""Bounded checkpoint writes with ownership scoped to an export destination."""

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .lease import WriterLease
from .store import DatabaseStore


@dataclass
class ExportQueue:
    path: str
    lease: WriterLease
    store: DatabaseStore | None
    idle: Future[None] = field(default_factory=Future)
    pending: tuple[dict[str, Any], Future[Any]] | None = None
    releasing: bool = False


@dataclass(frozen=True)
class ExportDrain:
    idle: Future[None]


class CheckpointExporter:
    """Each target retains one running and one coalescible pending snapshot."""

    def __init__(self, merge: Callable):
        self._lock = threading.RLock()
        self._queues: dict[str, ExportQueue] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="att-checkpoint-export")
        self._merge = merge

    def submit(self, path, snapshot, *, lease=None, store=None) -> Future[Any] | ExportDrain:
        with self._lock:
            queue = self._queues.get(path)
            if queue is not None:
                if queue.releasing:
                    # The completed queue has stopped accepting writes. A
                    # later caller may retry after ownership is released.
                    return ExportDrain(queue.idle)
                if queue.pending is None:
                    queue.pending = snapshot, Future()
                else:
                    earlier, completion = queue.pending
                    # A later complete copy supersedes an earlier sample,
                    # including countdown projections from the same live row.
                    queue.pending = (snapshot if snapshot["full"] else self._merge(earlier, snapshot)), completion
                return queue.pending[1]
            queue = ExportQueue(path, lease or WriterLease(path), store)
            completion = Future()
            self._queues[path] = queue
            try:
                self._executor.submit(self._run, queue, snapshot, completion)
            except BaseException:
                self._queues.pop(path)
                if lease is None:
                    queue.lease.close()
                raise
            return completion

    def idle_future(self, path) -> Future[None] | None:
        with self._lock:
            queue = self._queues.get(path)
            return queue.idle if queue is not None else None

    def _run(self, queue, snapshot, completion):
        from .store.reconciliation import reconcile_publication

        prepared = False
        while True:
            error = result = None
            try:
                if queue.store is None:
                    queue.store = DatabaseStore(queue.path)
                if not prepared:
                    reconcile_publication(queue.store, allow_foreign_journal=True)
                    prepared = True
                result = queue.store.write(snapshot)
            except BaseException as exc:
                error = exc

            with self._lock:
                pending, queue.pending = queue.pending, None
                queue.releasing = pending is None
            if pending is None:
                try:
                    try:
                        if queue.store is not None:
                            queue.store.close()
                    finally:
                        queue.lease.close()
                except BaseException as exc:
                    error = error or exc
                with self._lock:
                    self._queues.pop(queue.path)
                    queue.idle.set_result(None)
            if error is None:
                completion.set_result(result)
            else:
                completion.set_exception(error)
            if pending is None:
                return
            snapshot, completion = pending

    async def close(self):
        await asyncio.to_thread(self._executor.shutdown, wait=True)
