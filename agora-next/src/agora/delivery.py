"""Hands final outputs to whoever started the session, in order, until they arrive."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from .store import Store
from .wire import Caller, call

log = logging.getLogger(__name__)
WAITS = (1, 5, 30, 120) + (600,) * 143  # seconds between attempts: a day in all


class Delivery:
    def __init__(self, store: Store, identity: Callable[[dict[str, Any]], Caller]):
        self.store, self.identity = store, identity
        self._tasks: dict[str, asyncio.Task[None]] = {}  # one per session, so its answers keep their order

    def resume(self) -> None:
        for o in self.store.rows("SELECT DISTINCT session FROM outbox"):
            self.wake(o["session"])

    def wake(self, sid: str) -> None:
        """There is something in the outbox for this session."""
        if sid not in self._tasks:
            self._tasks[sid] = asyncio.create_task(self._run(sid))

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, sid: str) -> None:
        try:
            while out := self.store.one("SELECT * FROM outbox WHERE session = ? ORDER BY id LIMIT 1", sid):
                await self._hand_over(sid, out)
                self.store.db.execute("DELETE FROM outbox WHERE id = ?", (out["id"],))
        finally:
            del self._tasks[sid]

    async def _hand_over(self, sid: str, out: dict[str, Any]) -> None:
        for wait in (*WAITS, None):
            s = self.store.session(sid)
            try:
                return await call(s["origin_url"], self.identity(s), "send", body=out["body"], session=s["origin_session"])
            except RuntimeError as e:
                log.warning("%s: handing the answer to %s failed: %s", sid, s["origin_url"], e)
                if wait is None:
                    self.store.record(sid, out["turn"], "error", f"the answer did not reach {s['origin_name']}: {e}")
                else:
                    await asyncio.sleep(wait)
