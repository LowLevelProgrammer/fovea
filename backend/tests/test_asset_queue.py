import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.services.asset_queue import (
    PRIORITY_AGING_INTERVAL_SECONDS,
    AssetGenerationQueue,
)
from app.services.asset_service import AssetService, HOVER_PREVIEW, SEEKBAR_PREVIEW, THUMBNAIL


@pytest.mark.anyio
async def test_thumbnail_queue_priority_and_deduplication():
    queue = AssetGenerationQueue()
    video_id = uuid.uuid4()
    queue.enqueue(video_id, SEEKBAR_PREVIEW)
    queue.enqueue(video_id, SEEKBAR_PREVIEW)
    queue.enqueue(video_id, HOVER_PREVIEW)
    queue.enqueue(video_id, THUMBNAIL)

    assert queue._queue.qsize() == 3
    actual = []
    for _ in range(3):
        item = await queue._queue.get()
        actual.append((item.video_id, item.asset_type))
        queue._queue.task_done()
    assert actual == [(video_id, THUMBNAIL), (video_id, SEEKBAR_PREVIEW), (video_id, HOVER_PREVIEW)]


@pytest.mark.anyio
async def test_queue_preserves_fifo_order_within_priority():
    queue = AssetGenerationQueue()
    ids = [uuid.uuid4() for _ in range(3)]
    for video_id in ids:
        queue.enqueue(video_id, SEEKBAR_PREVIEW)

    actual = []
    for _ in ids:
        item = await queue._queue.get()
        actual.append((item.video_id, item.asset_type))
        queue._queue.task_done()

    assert actual == [(video_id, SEEKBAR_PREVIEW) for video_id in ids]


@pytest.mark.anyio
async def test_priority_aging_prevents_lower_tier_starvation():
    now = [10.0]
    queue = AssetGenerationQueue(clock=lambda: now[0])
    hover_id, thumbnail_id = uuid.uuid4(), uuid.uuid4()
    queue.enqueue(hover_id, HOVER_PREVIEW)
    queue.enqueue(thumbnail_id, THUMBNAIL)

    queue._refresh_waiting_priorities(
        now=now[0] + (2 * PRIORITY_AGING_INTERVAL_SECONDS)
    )

    selected = await queue._queue.get()
    assert (selected.video_id, selected.asset_type) == (hover_id, HOVER_PREVIEW)


@pytest.mark.anyio
async def test_background_aging_runs_and_stop_cancels_it_cleanly(monkeypatch):
    now = [0.0]
    sleep_calls = asyncio.Queue()
    advance_tick = asyncio.Event()
    aging_cancelled = asyncio.Event()
    worker_started = asyncio.Event()
    release_worker = asyncio.Event()
    queue = AssetGenerationQueue(
        clock=lambda: now[0],
        aging_sleep=lambda interval: _controlled_aging_sleep(
            interval, sleep_calls, advance_tick, aging_cancelled
        ),
    )
    blocker_id, hover_id, seekbar_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    started_jobs = []

    async def no_stale_assets():
        return []

    async def generate(video_id, asset_type):
        started_jobs.append((video_id, asset_type))
        if video_id == blocker_id:
            worker_started.set()
            await release_worker.wait()

    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr(
        "app.services.asset_queue.get_settings",
        lambda: SimpleNamespace(asset_worker_count=1),
    )

    queue.enqueue(blocker_id, THUMBNAIL)
    await queue.start()
    await worker_started.wait()
    queue.enqueue(hover_id, HOVER_PREVIEW)
    now[0] = PRIORITY_AGING_INTERVAL_SECONDS
    queue.enqueue(seekbar_id, SEEKBAR_PREVIEW)

    assert await sleep_calls.get() == PRIORITY_AGING_INTERVAL_SECONDS
    aging_task = queue._aging_task
    assert aging_task is not None and not aging_task.done()
    advance_tick.set()
    assert await sleep_calls.get() == PRIORITY_AGING_INTERVAL_SECONDS

    release_worker.set()
    await queue._queue.join()
    await queue.stop()

    assert [asset_type for _, asset_type in started_jobs] == [
        THUMBNAIL,
        HOVER_PREVIEW,
        SEEKBAR_PREVIEW,
    ]
    assert aging_task.cancelled()
    assert aging_cancelled.is_set()


async def _controlled_aging_sleep(interval, sleep_calls, advance_tick, cancelled):
    await sleep_calls.put(interval)
    try:
        await advance_tick.wait()
        advance_tick.clear()
    except asyncio.CancelledError:
        cancelled.set()
        raise


@pytest.mark.anyio
async def test_failed_asset_can_be_requeued_and_does_not_block_following_work(monkeypatch):
    queue = AssetGenerationQueue()
    failed_id, following_id = uuid.uuid4(), uuid.uuid4()
    attempts = {}
    completed = []

    async def no_stale_assets():
        return []

    async def generate(video_id, asset_type):
        attempts[video_id] = attempts.get(video_id, 0) + 1
        if video_id == failed_id and attempts[video_id] == 1:
            raise RuntimeError("transient test failure")
        completed.append((video_id, asset_type))

    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr(
        "app.services.asset_queue.get_settings",
        lambda: SimpleNamespace(asset_worker_count=1),
    )

    queue.enqueue(failed_id, THUMBNAIL)
    queue.enqueue(following_id, HOVER_PREVIEW)
    await queue.start()
    await queue._queue.join()

    assert completed == [(following_id, HOVER_PREVIEW)]
    assert (failed_id, THUMBNAIL) not in queue._queued
    queue.enqueue(failed_id, THUMBNAIL)
    await queue._queue.join()
    await queue.stop()

    assert attempts[failed_id] == 2
    assert (failed_id, THUMBNAIL) in completed


@pytest.mark.anyio
async def test_stop_cancels_workers_and_discards_unstarted_jobs(monkeypatch):
    queue = AssetGenerationQueue()
    started = asyncio.Event()
    active_id, waiting_id = uuid.uuid4(), uuid.uuid4()

    async def no_stale_assets():
        return []

    async def generate(video_id, _asset_type):
        if video_id == active_id:
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr(
        "app.services.asset_queue.get_settings",
        lambda: SimpleNamespace(asset_worker_count=1),
    )

    queue.enqueue(active_id, THUMBNAIL)
    queue.enqueue(waiting_id, HOVER_PREVIEW)
    await queue.start()
    await started.wait()
    await queue.stop()

    assert queue._queued == set()
    assert queue._queue.empty()
    assert queue._tasks == []


@pytest.mark.anyio
async def test_worker_count_is_capped_at_two(monkeypatch):
    queue = AssetGenerationQueue()
    active = 0
    peak = 0

    async def no_stale_assets():
        return []

    async def generate(_video_id, _asset_type):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr("app.services.asset_queue.get_settings", lambda: SimpleNamespace(asset_worker_count=5))
    for _ in range(6):
        queue.enqueue(uuid.uuid4(), THUMBNAIL)

    await queue.start()
    await queue._queue.join()
    await queue.stop()
    assert peak == 2


@pytest.mark.anyio
async def test_idle_workers_wake_for_new_jobs_without_lost_wakeups(monkeypatch):
    queue = AssetGenerationQueue()
    both_waiting = asyncio.Event()
    both_started = asyncio.Event()
    release = asyncio.Event()
    waiting_workers = 0
    original_get = queue._queue.get
    started = []
    video_ids = {uuid.uuid4(), uuid.uuid4()}

    async def tracked_get():
        nonlocal waiting_workers
        waiting_workers += 1
        if waiting_workers == 2:
            both_waiting.set()
        try:
            return await original_get()
        finally:
            waiting_workers -= 1

    async def no_stale_assets():
        return []

    async def generate(video_id, _asset_type):
        started.append(video_id)
        if len(started) == 2:
            both_started.set()
        await release.wait()

    queue._queue.get = tracked_get
    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr(
        "app.services.asset_queue.get_settings",
        lambda: SimpleNamespace(asset_worker_count=2),
    )

    await queue.start()
    await both_waiting.wait()
    for video_id in video_ids:
        queue.enqueue(video_id, THUMBNAIL)
    await both_started.wait()
    assert set(started) == video_ids

    release.set()
    await queue._queue.join()
    await queue.stop()


@pytest.mark.anyio
async def test_pending_priority_order_is_preserved_with_two_workers(monkeypatch):
    queue = AssetGenerationQueue()
    blocker_ids = {uuid.uuid4(), uuid.uuid4()}
    thumbnail_ids = [uuid.uuid4(), uuid.uuid4()]
    hover_ids = [uuid.uuid4(), uuid.uuid4()]
    blocked = asyncio.Event()
    release = asyncio.Event()
    started_jobs = []

    async def no_stale_assets():
        return []

    async def generate(video_id, asset_type):
        started_jobs.append((video_id, asset_type))
        if video_id in blocker_ids:
            if sum(1 for started_id, _ in started_jobs if started_id in blocker_ids) == 2:
                blocked.set()
            await release.wait()

    monkeypatch.setattr(AssetService, "mark_stale_thumbnails_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "mark_stale_hover_previews_pending", no_stale_assets)
    monkeypatch.setattr(AssetService, "generate_asset", generate)
    monkeypatch.setattr(
        "app.services.asset_queue.get_settings",
        lambda: SimpleNamespace(asset_worker_count=2),
    )

    for video_id in blocker_ids:
        queue.enqueue(video_id, HOVER_PREVIEW)
    await queue.start()
    await blocked.wait()
    for video_id in hover_ids:
        queue.enqueue(video_id, HOVER_PREVIEW)
    for video_id in thumbnail_ids:
        queue.enqueue(video_id, THUMBNAIL)

    release.set()
    await queue._queue.join()
    await queue.stop()

    assert [asset_type for _, asset_type in started_jobs[2:4]] == [THUMBNAIL, THUMBNAIL]
    assert {video_id for video_id, _ in started_jobs[2:4]} == set(thumbnail_ids)


@pytest.mark.anyio
async def test_hover_asset_job_dispatches_to_hover_generator(monkeypatch):
    video_id = uuid.uuid4()
    generated = []

    async def generate_hover(video):
        generated.append(video)

    monkeypatch.setattr(AssetService, "generate_hover_preview", generate_hover)

    await AssetService.generate_asset(video_id, HOVER_PREVIEW)

    assert generated == [video_id]
