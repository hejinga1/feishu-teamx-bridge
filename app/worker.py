"""Single-process background worker.

One worker replica is supported for the internal edition. Network operations run
concurrently so a slow TeamX employee does not block unrelated tasks.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from .config import Settings
from .database import session
from .service import BridgeService

logger = logging.getLogger(__name__)


class BridgeWorker:
    def __init__(self, settings: Settings, service: BridgeService):
        self.settings = settings
        self.service = service
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()

    async def run(self) -> None:
        logger.info("Bridge worker started")
        try:
            while not self._stop.is_set():
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Worker tick failed")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.settings.worker_poll_seconds)
                except TimeoutError:
                    pass
        finally:
            logger.info("Bridge worker stopped")

    def stop(self) -> None:
        self._stop.set()

    async def tick(self) -> None:
        async with self._lock:
            with session(self.settings) as conn:
                now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                received = [
                    row["id"] for row in conn.execute(
                        "SELECT id FROM tasks WHERE status = 'received' ORDER BY created_at LIMIT 20"
                    ).fetchall()
                ]
                due_retries = [
                    row["id"] for row in conn.execute(
                        "SELECT id FROM tasks WHERE status = 'retry_wait' AND next_retry_at <= ? "
                        "ORDER BY next_retry_at LIMIT 10", (now,)
                    ).fetchall()
                ]
                running = [
                    row["id"] for row in conn.execute(
                        "SELECT id FROM tasks WHERE status = 'running' ORDER BY updated_at LIMIT 50"
                    ).fetchall()
                ]
            await asyncio.gather(
                *(self.service.process_received(task_id) for task_id in received + due_retries),
                *(self.service.poll_task(task_id) for task_id in running),
                return_exceptions=False,
            )
