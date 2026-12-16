"""Bounded, in-flight-only geometry preview coalescing and cancellation."""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from backend.app.schemas.slicer import SliceRequest
from backend.app.services import geometry_preview
from backend.app.services.geometry_preview import GeometryPreviewCache, GeometryPreviewQueueFull


class _OwnedSession:
    def __init__(self, factory: _SessionFactory) -> None:
        self.factory = factory
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> _OwnedSession:
        self.entered = True
        self.factory.active_sessions += 1
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.exited = True
        self.factory.active_sessions -= 1


class _SessionFactory:
    def __init__(self) -> None:
        self.sessions: list[_OwnedSession] = []
        self.active_sessions = 0

    def __call__(self) -> _OwnedSession:
        session = _OwnedSession(self)
        self.sessions.append(session)
        return session


def _cache(*, max_pending: int = 16) -> tuple[GeometryPreviewCache, _SessionFactory]:
    factory = _SessionFactory()
    return GeometryPreviewCache(factory, max_pending=max_pending), factory


def _request(**overrides) -> SliceRequest:
    return SliceRequest(printer_preset_id=1, process_preset_id=2, filament_preset_id=3, **overrides)


def _key(
    cache: GeometryPreviewCache,
    request: SliceRequest,
    *,
    user_id: int | None = 2,
    scope_key: str = "actor:user:2;printers:all",
    model_sha256: str | None = None,
) -> str:
    return cache.key(
        source_kind="library_file",
        source_id=1,
        user_id=user_id,
        scope_key=scope_key,
        model_bytes=b"3mf bytes",
        model_sha256=model_sha256,
        model_filename="one.3mf",
        request=request,
    )


def _assert_sessions_closed(factory: _SessionFactory) -> None:
    assert factory.active_sessions == 0
    assert all(session.entered and session.exited for session in factory.sessions)


@pytest.mark.asyncio
async def test_sequential_previews_recompute_current_presets_and_printer_state():
    cache, factory = _cache()
    calls = 0

    async def compute(session: _OwnedSession) -> bytes:
        nonlocal calls
        calls += 1
        assert session.entered and not session.exited
        return f"actual slicer output {calls}".encode()

    key = _key(cache, _request())
    first, cache_hit1 = await cache.get_or_compute(key, compute)
    second, cache_hit2 = await cache.get_or_compute(key, compute)
    assert first == b"actual slicer output 1"
    assert second == b"actual slicer output 2"
    assert not cache_hit1 and not cache_hit2
    assert calls == 2
    assert cache._pending == {}
    assert len(factory.sessions) == 2
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_completed_task_is_not_joined_before_its_done_callback_releases_waiters():
    cache, _ = _cache()
    allow_finish = asyncio.Event()
    finishing = asyncio.Event()
    first_started = asyncio.Event()
    second_calls = 0

    async def first_compute(session: _OwnedSession) -> bytes:
        first_started.set()
        await allow_finish.wait()
        # Wake the racing caller before this task's done callbacks are queued.
        finishing.set()
        return b"old result"

    async def second_compute(session: _OwnedSession) -> bytes:
        nonlocal second_calls
        second_calls += 1
        return b"fresh result"

    key = _key(cache, _request())
    original = asyncio.create_task(cache.get_or_compute(key, first_compute))
    await first_started.wait()

    async def race_at_completion() -> tuple[bytes, bool]:
        await finishing.wait()
        # The original task is done, but its original waiter and discard
        # callback have not resumed yet. This must still be a fresh miss.
        return await cache.get_or_compute(key, second_compute)

    racer = asyncio.create_task(race_at_completion())
    await asyncio.sleep(0)
    allow_finish.set()
    assert (await original) == (b"old result", False)
    assert (await racer) == (b"fresh result", False)
    assert second_calls == 1
    assert cache._pending == {}


@pytest.mark.asyncio
async def test_changed_manual_edits_get_a_new_preview():
    cache, _ = _cache()
    key1 = _key(cache, _request(auto_arrange=True))
    key2 = _key(cache, _request(auto_arrange=True, object_rotations=[{"instance_index": 1, "z": 90}]))
    assert key1 != key2


def test_scope_key_is_deterministic_and_separates_none_user_api_key_scopes():
    cache, _ = _cache()
    request = _request(auto_orient=True)
    first = _key(
        cache,
        request,
        user_id=None,
        scope_key="actor:api-key:7;printers:1,2",
    )
    same = _key(
        cache,
        request,
        user_id=None,
        scope_key="actor:api-key:7;printers:1,2",
    )
    other_key = _key(
        cache,
        request,
        user_id=None,
        scope_key="actor:api-key:8;printers:1,2",
    )
    other_printers = _key(
        cache,
        request,
        user_id=None,
        scope_key="actor:api-key:7;printers:3",
    )
    assert first == same
    assert first != other_key
    assert first != other_printers
    with pytest.raises(ValueError, match="scope_key"):
        _key(cache, request, scope_key="")


def test_precomputed_source_digest_preserves_key_identity_without_rehashing(monkeypatch):
    cache, _ = _cache()
    request = _request(auto_orient=True)
    model_sha256 = hashlib.sha256(b"3mf bytes").hexdigest()
    original_key = _key(cache, request)

    def unexpected_hash(model_bytes: bytes):
        raise AssertionError("precomputed digest must not be hashed again on the caller thread")

    monkeypatch.setattr(geometry_preview.hashlib, "sha256", unexpected_hash)
    assert _key(cache, request, model_sha256=model_sha256) == original_key


@pytest.mark.asyncio
async def test_concurrent_identical_previews_coalesce():
    cache, factory = _cache()
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def compute(session: _OwnedSession) -> bytes:
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return b"one expensive preview"

    key = _key(cache, _request(auto_orient=True))
    first = asyncio.create_task(cache.get_or_compute(key, compute))
    await started.wait()
    second = asyncio.create_task(cache.get_or_compute(key, compute))
    await asyncio.sleep(0)
    finish.set()
    assert (await first) == (b"one expensive preview", False)
    assert (await second) == (b"one expensive preview", True)
    assert calls == 1
    assert len(factory.sessions) == 1
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_large_geometry_is_shared_in_flight_then_released():
    cache, _ = _cache()
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def compute(session: _OwnedSession) -> bytes:
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return b"x" * (32 * 1024 * 1024 + 1)

    key = _key(cache, _request())
    first = asyncio.create_task(cache.get_or_compute(key, compute))
    await started.wait()
    second = asyncio.create_task(cache.get_or_compute(key, compute))
    await asyncio.sleep(0)
    finish.set()
    assert len((await first)[0]) == len((await second)[0]) == 32 * 1024 * 1024 + 1
    assert cache._pending == {}
    assert calls == 1


@pytest.mark.asyncio
async def test_different_authorization_scopes_never_coalesce():
    cache, _ = _cache()
    first_started = asyncio.Event()
    finish_first = asyncio.Event()
    calls: list[str] = []

    async def compute_first(session: _OwnedSession) -> bytes:
        calls.append("first")
        first_started.set()
        await finish_first.wait()
        return b"first scope"

    async def compute_second(session: _OwnedSession) -> bytes:
        calls.append("second")
        return b"second scope"

    request = _request()
    first_key = _key(cache, request, user_id=None, scope_key="api-key:7;printers:1")
    second_key = _key(cache, request, user_id=None, scope_key="api-key:8;printers:1")
    first = asyncio.create_task(cache.get_or_compute(first_key, compute_first))
    await first_started.wait()
    second = asyncio.create_task(cache.get_or_compute(second_key, compute_second))
    await asyncio.sleep(0)
    assert calls == ["first"]
    finish_first.set()
    assert (await first) == (b"first scope", False)
    assert (await second) == (b"second scope", False)
    assert calls == ["first", "second"]


@pytest.mark.asyncio
async def test_distinct_pending_keys_execute_serially_in_submission_order():
    cache, factory = _cache()
    labels = ("one", "two", "three")
    started = {label: asyncio.Event() for label in labels}
    finish = {label: asyncio.Event() for label in labels}
    calls: list[str] = []
    active = 0
    max_active = 0

    def computation(label: str):
        async def compute(session: _OwnedSession) -> bytes:
            nonlocal active, max_active
            calls.append(label)
            active += 1
            max_active = max(max_active, active)
            started[label].set()
            try:
                await finish[label].wait()
            finally:
                active -= 1
            return label.encode()

        return compute

    tasks = [asyncio.create_task(cache.get_or_compute(f"key:{label}", computation(label))) for label in labels]
    await started["one"].wait()
    await asyncio.sleep(0)
    assert calls == ["one"]
    assert len(cache._pending) == 3
    assert len(factory.sessions) == 1

    finish["one"].set()
    await started["two"].wait()
    assert calls == ["one", "two"]
    assert len(factory.sessions) == 2
    assert factory.sessions[0].exited

    finish["two"].set()
    await started["three"].wait()
    assert calls == ["one", "two", "three"]
    finish["three"].set()

    assert await asyncio.gather(*tasks) == [(label.encode(), False) for label in labels]
    assert max_active == 1
    assert cache._pending == {}
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_first_waiter_cancellation_does_not_cancel_shared_running_compute():
    cache, _ = _cache()
    started = asyncio.Event()
    finish = asyncio.Event()
    compute_cancelled = asyncio.Event()
    calls = 0

    async def compute(session: _OwnedSession) -> bytes:
        nonlocal calls
        calls += 1
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            compute_cancelled.set()
            raise
        return b"shared result"

    key = _key(cache, _request())
    first = asyncio.create_task(cache.get_or_compute(key, compute))
    await started.wait()
    second = asyncio.create_task(cache.get_or_compute(key, compute))
    await asyncio.sleep(0)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.sleep(0)
    assert not compute_cancelled.is_set()
    assert not second.done()

    finish.set()
    assert (await second) == (b"shared result", True)
    assert calls == 1
    assert cache._pending == {}


@pytest.mark.asyncio
async def test_last_queued_waiter_cancels_before_session_or_compute_starts():
    cache, factory = _cache()
    running_started = asyncio.Event()
    finish_running = asyncio.Event()
    queued_started = asyncio.Event()

    async def running_compute(session: _OwnedSession) -> bytes:
        running_started.set()
        await finish_running.wait()
        return b"running"

    async def queued_compute(session: _OwnedSession) -> bytes:
        queued_started.set()
        return b"must not run"

    running = asyncio.create_task(cache.get_or_compute("running", running_compute))
    await running_started.wait()
    queued = asyncio.create_task(cache.get_or_compute("queued", queued_compute))
    await asyncio.sleep(0)
    assert len(cache._pending) == 2
    assert len(factory.sessions) == 1

    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert "queued" not in cache._pending
    finish_running.set()
    assert (await running) == (b"running", False)
    await asyncio.sleep(0)

    assert not queued_started.is_set()
    assert len(factory.sessions) == 1
    assert cache._pending == {}
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_last_waiter_cancels_running_compute_and_closes_owned_session():
    cache, factory = _cache()
    started = asyncio.Event()
    compute_cancelled = asyncio.Event()

    async def compute(session: _OwnedSession) -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            compute_cancelled.set()
            raise

    waiter = asyncio.create_task(cache.get_or_compute("cancel-me", compute))
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.wait_for(compute_cancelled.wait(), timeout=1)
    assert cache._pending == {}

    async def next_compute(session: _OwnedSession) -> bytes:
        return b"next job"

    assert (await cache.get_or_compute("next", next_compute)) == (b"next job", False)
    assert len(factory.sessions) == 2
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_pending_limit_rejects_new_keys_and_errors_release_slot_for_all_waiters():
    cache, factory = _cache(max_pending=1)
    started = asyncio.Event()
    fail = asyncio.Event()

    async def failing_compute(session: _OwnedSession) -> bytes:
        started.set()
        await fail.wait()
        raise RuntimeError("slicer failed")

    first = asyncio.create_task(cache.get_or_compute("shared", failing_compute))
    await started.wait()
    joined = asyncio.create_task(cache.get_or_compute("shared", failing_compute))
    await asyncio.sleep(0)

    with pytest.raises(GeometryPreviewQueueFull, match="1 distinct pending"):
        await cache.get_or_compute("overflow", failing_compute)
    assert set(cache._pending) == {"shared"}

    fail.set()
    for waiter in (first, joined):
        # The exception, rather than a bytes result/cache flag, reaches every waiter.
        with pytest.raises(RuntimeError, match="slicer failed"):
            await waiter
    assert cache._pending == {}
    _assert_sessions_closed(factory)

    async def succeeding_compute(session: _OwnedSession) -> bytes:
        return b"capacity released"

    assert (await cache.get_or_compute("after-error", succeeding_compute)) == (b"capacity released", False)
    assert len(factory.sessions) == 2
    _assert_sessions_closed(factory)


@pytest.mark.asyncio
async def test_synchronous_clear_cancels_jobs_and_cache_can_be_reused():
    cache, factory = _cache()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def compute(session: _OwnedSession) -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    waiter = asyncio.create_task(cache.get_or_compute("old", compute))
    await started.wait()
    cache.clear()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    assert cache._pending == {}

    async def next_compute(session: _OwnedSession) -> bytes:
        return b"fresh"

    assert (await cache.get_or_compute("fresh", next_compute)) == (b"fresh", False)
    _assert_sessions_closed(factory)


def test_constructor_rejects_an_unbounded_or_zero_pending_limit():
    with pytest.raises(ValueError, match="at least 1"):
        GeometryPreviewCache(_SessionFactory(), max_pending=0)
