"""In-flight geometry-preview coalescing shared by library and archive routes.

No completed slicer output is retained. Resolved presets, sidecar configuration
and target-printer state can change while the source and request JSON stay
identical. Only the expensive computation in progress is shared, so a later
call always resolves those current inputs rather than returning an older answer.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable

from backend.app.schemas.slicer import SliceRequest


class GeometryPreviewCache:
    """Coalesce concurrent identical slicer runs, never persist their results."""

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Task[bytes]] = {}

    @staticmethod
    def key(
        *,
        source_kind: str,
        source_id: int,
        user_id: int | None,
        model_bytes: bytes,
        model_filename: str,
        request: SliceRequest,
    ) -> str:
        """Key identical source/request pairs; routes still authorize each call."""
        digest = hashlib.sha256(model_bytes).hexdigest()
        return "|".join(
            (
                source_kind,
                str(source_id),
                str(user_id),
                digest,
                model_filename,
                request.model_dump_json(exclude_defaults=True, exclude_none=True),
            )
        )

    async def get_or_compute(self, key: str, compute: Callable[[], Awaitable[bytes]]) -> tuple[bytes, bool]:
        """Share only in-flight work; ``True`` reports joining an existing run."""
        pending = self._pending.get(key)
        shared = pending is not None
        if pending is None:

            async def run() -> bytes:
                return await compute()

            pending = asyncio.create_task(run())
            self._pending[key] = pending

            def discard(completed: asyncio.Task[bytes]) -> None:
                if self._pending.get(key) is completed:
                    del self._pending[key]

            pending.add_done_callback(discard)

        # One disconnected HTTP client must not cancel a run shared with others.
        return await asyncio.shield(pending), shared

    def clear(self) -> None:
        self._pending.clear()


geometry_preview_cache = GeometryPreviewCache()
