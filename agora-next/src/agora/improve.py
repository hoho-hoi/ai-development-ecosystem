"""Self-improvement: hands sessions that went quiet to the improver, an agent like any other.

It calls the tool `improve` on the improver's public MCP. The improver reads the sessions over
the module's development MCP; what it reports comes to an MCP server of this class's own
(`send`, as with every caller), and is kept with the sessions it looked at.

All of that runs with improvement off, so improving never sets off more improving.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from .config import ImproveConfig
from .store import Store
from .wire import Caller, call

log = logging.getLogger(__name__)


class Improvement:
    def __init__(self, name: str, store: Store, cfg: ImproveConfig, url: str, dev_url: str):
        self.name, self.store, self.cfg, self.url, self.dev_url = name, store, cfg, url, dev_url
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def send(self, body: str, session: str) -> dict[str, str]:
        """Report on an improvement. session: the one the request came from."""
        asked = self.store.one("SELECT * FROM improvements WHERE id = ?", session)
        if asked is None:
            raise ValueError(f"no improvement {session!r} here")
        for sid, turns in json.loads(asked["sessions"]).items():
            self.store.record(sid, turns, "improvement", body, touch=False)
        return {"session": session}

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.every_minutes * 60)
            try:
                await self._ask()
            except RuntimeError as e:
                log.warning("%s: asking the improver failed, trying again later: %s", self.name, e)
            except Exception:
                log.exception("%s: asking the improver failed", self.name)

    async def _ask(self) -> None:
        rows = self.store.rows("SELECT id, turns FROM sessions WHERE improve = 1 AND state = 'idle' "
                               "AND turns > improved_turns AND updated < ? ORDER BY updated",
                               time.time() - self.cfg.quiet_minutes * 60)
        if not rows:
            return
        turns = {r["id"]: r["turns"] for r in rows}
        iid = secrets.token_hex(8)
        self.store.insert("improvements", id=iid, sessions=json.dumps(turns), created=time.time())
        try:
            await call(self.cfg.url, Caller(self.url, iid, self.name, improve=False), "improve",
                       module=self.name, dev_url=self.dev_url, sessions=list(turns))
        except RuntimeError:
            self.store.db.execute("DELETE FROM improvements WHERE id = ?", (iid,))
            raise
        self.store.db.executemany("UPDATE sessions SET improved_turns = ? WHERE id = ?",
                                  [(n, sid) for sid, n in turns.items()])
