import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum
from uuid import UUID

from app.core.config import get_settings
from app.services.asset_service import AssetService, HOVER_PREVIEW, SEEKBAR_PREVIEW, THUMBNAIL

logger = logging.getLogger(__name__)


class AssetPriority(IntEnum):
    """Asset scheduling tiers. Smaller values are selected first."""

    THUMBNAIL = 0
    SEEKBAR_PREVIEW = 1
    HOVER_PREVIEW = 2


ASSET_PRIORITIES = {
    THUMBNAIL: AssetPriority.THUMBNAIL,
    SEEKBAR_PREVIEW: AssetPriority.SEEKBAR_PREVIEW,
    HOVER_PREVIEW: AssetPriority.HOVER_PREVIEW,
}
PRIORITY_AGING_INTERVAL_SECONDS = 60.0


@dataclass(slots=True)
class QueuedAsset:
    video_id: UUID
    asset_type: str
    base_priority: int
    sequence: int
    enqueued_at: float
    effective_priority: int


class AgingPriorityQueue:
    """A small event-backed queue that owns priority and completion bookkeeping."""

    def __init__(self) -> None:
        self._waiting: dict[int, QueuedAsset] = {}
        self._item_ready = asyncio.Event()
        self._all_done = asyncio.Event()
        self._all_done.set()
        self._unfinished_tasks = 0

    def put_nowait(self, item: QueuedAsset) -> None:
        if item.sequence in self._waiting:
            raise ValueError(f"Duplicate asset queue sequence: {item.sequence}")
        self._waiting[item.sequence] = item
        self._unfinished_tasks += 1
        self._all_done.clear()
        self._item_ready.set()

    async def get(self) -> QueuedAsset:
        while True:
            if self._waiting:
                item = min(
                    self._waiting.values(),
                    key=lambda queued: (queued.effective_priority, queued.sequence),
                )
                del self._waiting[item.sequence]
                if not self._waiting:
                    self._item_ready.clear()
                return item
            self._item_ready.clear()
            await self._item_ready.wait()

    def refresh_priorities(self, now: float) -> None:
        """Recalculate keys for waiting jobs after a priority-aging tick."""
        for item in self._waiting.values():
            age_steps = max(
                0,
                int((now - item.enqueued_at) // PRIORITY_AGING_INTERVAL_SECONDS),
            )
            item.effective_priority = max(
                int(AssetPriority.THUMBNAIL), item.base_priority - age_steps
            )
        if self._waiting:
            self._item_ready.set()

    def task_done(self) -> None:
        if self._unfinished_tasks <= 0:
            raise ValueError("task_done() called too many times")
        self._unfinished_tasks -= 1
        if self._unfinished_tasks == 0:
            self._all_done.set()

    async def join(self) -> None:
        if self._unfinished_tasks:
            await self._all_done.wait()

    def qsize(self) -> int:
        return len(self._waiting)

    def empty(self) -> bool:
        return not self._waiting


class AssetGenerationQueue:
    """Bounded, deduplicated in-process queue for generated asset work."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        aging_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._queue = AgingPriorityQueue()
        self._queued: set[tuple[UUID, str]] = set()
        self._tasks: list[asyncio.Task] = []
        self._aging_task: asyncio.Task | None = None
        self._sequence = itertools.count()
        self._lifecycle_lock = asyncio.Lock()
        self._clock = clock
        self._aging_sleep = aging_sleep

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._tasks:
                return
            for video_id in await AssetService.mark_stale_thumbnails_pending():
                self.enqueue(video_id, THUMBNAIL)
            for video_id in await AssetService.mark_stale_previews_pending():
                self.enqueue(video_id, SEEKBAR_PREVIEW)
            for video_id in await AssetService.mark_stale_hover_previews_pending():
                self.enqueue(video_id, HOVER_PREVIEW)
            self._tasks = [
                asyncio.create_task(self._worker(index))
                for index in range(max(1, min(2, get_settings().asset_worker_count)))
            ]
            self._aging_task = asyncio.create_task(self._age_waiting_jobs())

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            aging_task = self._aging_task
            self._aging_task = None
            if aging_task is not None:
                aging_task.cancel()
            for task in self._tasks:
                task.cancel()
            if aging_task is not None:
                try:
                    await aging_task
                except asyncio.CancelledError:
                    pass
            for task in self._tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._tasks = []
            self._queued.clear()
            self._queue = AgingPriorityQueue()
            self._sequence = itertools.count()

    def enqueue(self, video_id: UUID, asset_type: str = THUMBNAIL) -> None:
        task = (video_id, asset_type)
        if task not in self._queued:
            try:
                priority = ASSET_PRIORITIES[asset_type]
            except KeyError as exc:
                raise ValueError(f"Unsupported generated asset type: {asset_type}") from exc
            self._queued.add(task)
            self._queue.put_nowait(
                QueuedAsset(
                    video_id=video_id,
                    asset_type=asset_type,
                    base_priority=int(priority),
                    sequence=next(self._sequence),
                    enqueued_at=self._clock(),
                    effective_priority=int(priority),
                )
            )

    def _refresh_waiting_priorities(self, now: float | None = None) -> None:
        """Age waiting jobs so sustained high-tier arrivals cannot starve them."""
        self._queue.refresh_priorities(self._clock() if now is None else now)

    async def _age_waiting_jobs(self) -> None:
        while True:
            await self._aging_sleep(PRIORITY_AGING_INTERVAL_SECONDS)
            self._refresh_waiting_priorities()

    async def _worker(self, worker_id: int) -> None:
        while True:
            item = await self._queue.get()
            try:
                await AssetService.generate_asset(item.video_id, item.asset_type)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Asset worker %s failed for video %s", worker_id, item.video_id
                )
            finally:
                self._queued.discard((item.video_id, item.asset_type))
                self._queue.task_done()


asset_queue = AssetGenerationQueue()
