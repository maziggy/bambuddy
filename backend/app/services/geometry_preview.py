"""Bounded, disconnect-aware, in-flight geometry-preview coalescing.

No completed slicer output is retained. Resolved presets, sidecar configuration
and target-printer state can change while the source and request JSON stay
identical. Only an identical computation that is still queued or running is
shared, so a later call resolves those current inputs afresh.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.schemas.slicer import SliceRequest

PreviewSessionFactory = Callable[[], AsyncSession]
GeometryPreviewCompute = Callable[[AsyncSession], Awaitable[bytes]]
DEFAULT_MAX_PENDING_PREVIEWS = 16


class GeometryPreviewQueueFull(RuntimeError):
    """The bounded number of distinct queued/running previews is exhausted."""


def read_geometry_preview_source(path: Path) -> tuple[bytes, str]:
    """Read the current source and its SHA-256 in one blocking worker operation.

    Routes must call this through ``asyncio.to_thread``. Returning the bytes and
    digest together keeps the cache key tied to the exact source sent to the
    slicer, rather than to a potentially stale database content hash.
    """
    model_bytes = path.read_bytes()
    return model_bytes, hashlib.sha256(model_bytes).hexdigest()


@dataclass(eq=False)
class _PendingPreview:
    task: asyncio.Task[bytes]
    waiters: int = 0


class GeometryPreviewCache:
    """Serialize slicer runs and coalesce only identical in-flight requests.

    ``session_factory`` must create a new session for each invocation. The
    runner enters and exits that session itself, only after the job acquires
    the single-run gate. ``compute`` therefore receives an owned session and
    must never close over a request-scoped SQLAlchemy session. Routes authorize
    every caller before calling ``get_or_compute``, and capture owner/user IDs
    and immutable printer-scope values before queueing rather than reading them lazily from
    request ORM objects inside ``compute``.

    At most ``max_pending`` distinct keys, including the running key, are
    tracked. Extra waiters on an existing key coalesce without consuming a new
    slot; a new key over the limit raises :class:`GeometryPreviewQueueFull`.

    The boolean returned by :meth:`get_or_compute` is the existing ``cache_hit``
    convention: ``False`` means this call created a new run (a miss), while
    ``True`` means it joined a run already queued or in flight. Finished results
    are never served as hits.
    """

    def __init__(
        self,
        session_factory: PreviewSessionFactory,
        *,
        max_pending: int = DEFAULT_MAX_PENDING_PREVIEWS,
    ) -> None:
        if max_pending < 1:
            raise ValueError("max_pending must be at least 1")
        self._session_factory = session_factory
        self._max_pending = max_pending
        self._pending: dict[str, _PendingPreview] = {}
        # The shared sidecar handles one expensive slicer invocation at a time.
        # Queued tasks are still tracked in _pending and count toward its bound.
        self._run_gate = asyncio.Semaphore(1)

    @staticmethod
    def key(
        *,
        source_kind: str,
        source_id: int,
        user_id: int | None,
        scope_key: str,
        model_bytes: bytes,
        model_sha256: str | None = None,
        model_filename: str,
        request: SliceRequest,
    ) -> str:
        """Key identical source/request/scope pairs; routes authorize each call.

        ``scope_key`` is a caller-provided deterministic, stable, non-secret
        description of the authorization and selected-printer scope. It must
        distinguish scopes that may resolve different accessible presets or
        printers, especially API-key callers whose ``user_id`` is ``None``.
        Never use a raw access token as this value.

        ``model_sha256`` may supply the digest already computed with the source
        read in a worker thread. It must be the SHA-256 of ``model_bytes``. When
        omitted, this synchronous API retains its original hashing behaviour.
        """
        if not scope_key:
            raise ValueError("scope_key must be a non-empty stable scope identifier")
        digest = model_sha256 if model_sha256 is not None else hashlib.sha256(model_bytes).hexdigest()
        return "|".join(
            (
                source_kind,
                str(source_id),
                str(user_id),
                scope_key,
                digest,
                model_filename,
                request.model_dump_json(exclude_defaults=True, exclude_none=True),
            )
        )

    async def _execute(self, compute: GeometryPreviewCompute) -> bytes:
        # Do not even open a database session while waiting behind another run.
        # Cancelling this task while queued therefore cannot start compute.
        async with self._run_gate, self._session_factory() as owned_session:
            return await compute(owned_session)

    async def get_or_compute(self, key: str, compute: GeometryPreviewCompute) -> tuple[bytes, bool]:
        """Wait for a preview, sharing work and propagating disconnect cancellation.

        The caller's task waits behind ``shield`` only so one disconnected
        caller does not cancel the shared task directly. A ``finally`` block
        drops that caller's waiter reference: the last departure removes a
        queued job and cancels its task, or cancels the active compute/session
        when nobody still needs its result. A departing waiter never cancels
        work while another waiter remains.
        """
        job = self._pending.get(key)
        if job is not None and job.task.done():
            # Task callbacks normally remove completed jobs, but another ready
            # callback can run first. Never serve that completed task as a hit.
            del self._pending[key]
            job = None
        shared = job is not None
        if job is None:
            if len(self._pending) >= self._max_pending:
                raise GeometryPreviewQueueFull(
                    f"Geometry preview queue is full ({self._max_pending} distinct pending previews); retry later"
                )

            job = _PendingPreview(asyncio.create_task(self._execute(compute)))
            self._pending[key] = job

            def discard(completed: asyncio.Task[bytes]) -> None:
                # Mark exceptions retrieved even if every waiter disconnects at
                # the same time the task fails. Awaiters still receive them.
                if not completed.cancelled():
                    completed.exception()
                if self._pending.get(key) is job:
                    # A completed task is not a result cache. In particular, a
                    # request arriving now starts fresh instead of joining it.
                    del self._pending[key]

            job.task.add_done_callback(discard)

        job.waiters += 1
        try:
            return await asyncio.shield(job.task), shared
        finally:
            job.waiters -= 1
            if job.waiters == 0:
                if self._pending.get(key) is job:
                    del self._pending[key]
                if not job.task.done():
                    job.task.cancel()

    def clear(self) -> None:
        """Synchronously forget and cancel all jobs (used by test fixtures).

        Existing waiters are woken with ``CancelledError`` as their shared
        tasks finish cancellation. If nothing was in flight, also replace the
        gate so a global cache can safely be reused by tests on a new event
        loop. With active jobs the original gate is retained until cancellation
        and session cleanup complete, preserving serialization.
        """
        jobs = tuple(self._pending.values())
        self._pending.clear()
        for job in jobs:
            job.task.cancel()
        if all(job.task.done() for job in jobs):
            self._run_gate = asyncio.Semaphore(1)


def _new_session() -> AsyncSession:
    # Resolve lazily so importing this service does not initialize the engine,
    # and database reinitialization installs its replacement session factory.
    from backend.app.core.database import async_session

    return async_session()


geometry_preview_cache = GeometryPreviewCache(_new_session)
