"""In-flight-only geometry preview coalescing."""

from __future__ import annotations

import asyncio

import pytest

from backend.app.schemas.slicer import SliceRequest
from backend.app.services.geometry_preview import GeometryPreviewCache


def _request(**overrides) -> SliceRequest:
    return SliceRequest(printer_preset_id=1, process_preset_id=2, filament_preset_id=3, **overrides)


def _key(cache: GeometryPreviewCache, request: SliceRequest) -> str:
    return cache.key(
        source_kind="library_file",
        source_id=1,
        user_id=2,
        model_bytes=b"3mf bytes",
        model_filename="one.3mf",
        request=request,
    )


@pytest.mark.asyncio
async def test_sequential_previews_recompute_current_presets_and_printer_state():
    cache = GeometryPreviewCache()
    calls = 0

    async def compute() -> bytes:
        nonlocal calls
        calls += 1
        return f"actual slicer output {calls}".encode()

    key = _key(cache, _request())
    first, miss1 = await cache.get_or_compute(key, compute)
    second, miss2 = await cache.get_or_compute(key, compute)
    assert first == b"actual slicer output 1"
    assert second == b"actual slicer output 2"
    assert not miss1 and not miss2
    assert calls == 2
    assert cache._pending == {}


@pytest.mark.asyncio
async def test_changed_manual_edits_get_a_new_preview():
    cache = GeometryPreviewCache()
    key1 = _key(cache, _request(auto_arrange=True))
    key2 = _key(cache, _request(auto_arrange=True, object_rotations=[{"instance_index": 1, "z": 90}]))
    assert key1 != key2


@pytest.mark.asyncio
async def test_concurrent_identical_previews_coalesce():
    cache = GeometryPreviewCache()
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def compute() -> bytes:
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


@pytest.mark.asyncio
async def test_large_geometry_is_shared_in_flight_then_released():
    cache = GeometryPreviewCache()
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def compute() -> bytes:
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
