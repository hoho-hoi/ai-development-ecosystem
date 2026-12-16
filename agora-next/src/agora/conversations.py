"""The wrapper's core: conversations of one module.

Operations: start, continue, fork. One rule: whenever a turn ends, its final
output goes to the caller that started the session (its origin), by calling
`send` on the origin's public MCP. Continuing a session never changes its
origin, so answers cannot bounce back and forth.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import harness, wire
from .acp import AcpClient
from .config import HostConfig
from .delivery import Delivery
from .module import Module, ModuleSource
from .store import Store
from .turn import Turn
from .wire import Caller

log = logging.getLogger(__name__)

CUT_OFF = "the wrapper stopped during this turn; its work may be half done"


@dataclass
class Body:
    """A running harness process that holds one conversation."""

    proc: asyncio.subprocess.Process
    acp: AcpClient
    version: str
    harness: str
    identity: Caller  # what it shows the agents it talks to
    story: str = ""  # what was said under another harness, for this one's first prompt


class Conversations:
    def __init__(self, source: ModuleSource, cfg: HostConfig):
        self.source, self.cfg = source, cfg
        self.name = source.current().name
        self.url = f"{cfg.url}/{self.name}/mcp"
        self.store = Store(cfg.state_dir / "history" / f"{self.name}.db")
        # sessions from before the harness was kept: the module has not changed its harness since
        self.store.db.execute("UPDATE sessions SET harness = ? WHERE harness IS NULL AND acp_id IS NOT NULL",
                              (source.current().harness,))
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._bodies: dict[str, Body] = {}
        self._delivery = Delivery(self.store, self._identity)

    # --- operations, for tools ---------------------------------------------------

    def start(self, caller: Caller, body: str, workspace: str | None = None, mcps: dict[str, str] | None = None) -> str:
        self._need_origin(caller)
        sid = secrets.token_hex(8)
        if workspace:
            cwd = Path(workspace).expanduser()
            if not cwd.is_absolute() or not cwd.is_dir():
                raise ValueError(f"workspace must be an existing absolute directory on this machine: {workspace}")
        else:
            cwd = self.cfg.state_dir / "workspaces" / f"{self.name}-{sid}"
            cwd.mkdir(parents=True)
        self._create(sid, caller, str(cwd), body, mcps=json.dumps(mcps or {}))
        return sid

    def continue_(self, caller: Caller, session: str, body: str) -> str:
        self.store.session(session)
        if not caller.improve:  # from now on; what the session says to others carries it too
            self.store.update_session(session, improve=0)
        self._enqueue(session, caller, body)
        return session

    def fork(self, caller: Caller, session: str, body: str) -> str:
        """A new session that remembers everything `session` does. It works in
        the same directory; its origin is whoever forked."""
        self._need_origin(caller)
        src = self.store.session(session)
        if src["state"] != "idle" or not src["acp_id"]:
            raise ValueError(f"session {session} has not finished a turn yet or is working: fork it between turns")
        sid = secrets.token_hex(8)
        shutil.copytree(self._home(session), self._home(sid), symlinks=True)
        self._create(sid, caller, src["workspace"], body, acp_id=src["acp_id"], harness=src["harness"],
                     forked_from=session, mcps=src["mcps"])
        return sid

    # --- life --------------------------------------------------------------------

    def resume(self) -> None:
        """After a restart: say which turns were cut off, go on with the rest."""
        for m in self.store.rows("SELECT * FROM inbox WHERE taken = 1"):
            s = self.store.session(m["session"])
            self.store.record(s["id"], s["turns"], "error", CUT_OFF)
            self._finish(s["id"], s["turns"], m["id"], f"[error] {CUT_OFF}")
        for m in self.store.rows("SELECT DISTINCT session FROM inbox"):
            self._ensure_worker(m["session"])
        self._delivery.resume()

    async def close(self) -> None:
        tasks = list(self._workers.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._delivery.close()
        self.store.db.close()

    # --- inside ------------------------------------------------------------------

    @staticmethod
    def _need_origin(caller: Caller) -> None:
        if not caller.url or not caller.session:
            raise ValueError(f"starting a session needs somewhere to send the answer: the headers {wire.URL} and {wire.SESSION}")

    def _dir(self, sid: str) -> Path:
        return self.cfg.state_dir / "sessions" / f"{self.name}-{sid}"

    def _home(self, sid: str) -> Path:
        return self._dir(sid) / "home"

    def _create(self, sid: str, caller: Caller, workspace: str, body: str, **more: Any) -> None:
        now = time.time()
        self._dir(sid).mkdir(parents=True, exist_ok=True)
        self.store.insert("sessions", id=sid, origin_url=caller.url, origin_session=caller.session,
                          origin_name=caller.name, workspace=workspace, version=self.source.current().version,
                          state="idle", created=now, updated=now, first_request=body, improve=int(caller.improve), **more)
        self._enqueue(sid, caller, body)

    def _enqueue(self, sid: str, caller: Caller, body: str) -> None:
        self.store.insert("inbox", session=sid, sender=caller.name, sender_session=caller.session, body=body)
        self._ensure_worker(sid)

    def _ensure_worker(self, sid: str) -> None:
        self._wake.setdefault(sid, asyncio.Event()).set()
        if sid not in self._workers:
            self._workers[sid] = asyncio.create_task(self._work(sid))

    def _next(self, sid: str) -> dict[str, Any] | None:
        return self.store.one("SELECT * FROM inbox WHERE session = ? ORDER BY id LIMIT 1", sid)

    async def _work(self, sid: str) -> None:
        """One session's turns, in order. The harness stops after a quiet while
        and resumes with the next message."""
        wake = self._wake[sid]
        try:
            while True:
                wake.clear()
                while msg := self._next(sid):
                    await self._turn(sid, msg)
                try:
                    await asyncio.wait_for(wake.wait(), self.cfg.idle_minutes * 60)
                except TimeoutError:
                    await self._stop_body(sid)
                    if not self._next(sid):
                        return
        finally:
            await self._stop_body(sid)  # nothing to wait for on the normal way out
            self._workers.pop(sid, None)
            self._wake.pop(sid, None)

    async def _turn(self, sid: str, msg: dict[str, Any]) -> None:
        number = self.store.session(sid)["turns"] + 1
        self.store.db.execute("UPDATE inbox SET taken = 1 WHERE id = ?", (msg["id"],))
        self.store.update_session(sid, state="working", turns=number)
        self.store.record(sid, number, "message", msg["body"],
                          {"from": msg["sender"], "from_session": msg["sender_session"]})
        turn = Turn(self.store, sid, number)
        usage: dict[str, int] = {}
        try:
            body = await self._ready_body(sid)
            turn.repeats_usage = body.harness in harness.REPEATS_USAGE
            body.acp.on_update = turn.update
            sender = f"From: {msg['sender'] or 'unknown'} (session {msg['sender_session'] or 'none'})"
            reason, usage = await body.acp.prompt(self.store.session(sid)["acp_id"], f"{body.story}{sender}\n\n{msg['body']}")
            if body.story:  # only now does this harness know it all
                self.store.update_session(sid, harness=body.harness)
                body.story = ""
            output = turn.final.strip()
            if output == harness.SILENCE:
                output = ""
            if reason != "end_turn":
                output = f"{output}\n\n[stopped: {reason}]".strip()
            turn.end(usage)
        except Exception as e:
            log.exception("%s/%s: turn %d failed", self.name, sid, number)
            turn.end(usage)
            self.store.record(sid, number, "error", str(e) or repr(e))
            output = f"[error] {str(e) or repr(e)}"
            await self._stop_body(sid)
        self._finish(sid, number, msg["id"], output)

    async def _ready_body(self, sid: str) -> Body:
        """The session's harness, running the module as deployed now."""
        module = self.source.current()
        s = self.store.session(sid)
        me = self._identity(s)
        body = self._bodies.get(sid)
        if body and (body.version, body.identity) == (module.version, me) and body.proc.returncode is None:
            return body
        await self._stop_body(sid)
        proc = await harness.start(module, self.cfg, self._home(sid), s["workspace"], self._dir(sid) / "stderr.log")
        acp = AcpClient(proc, allow=module.permissions != "deny")
        body = self._bodies[sid] = Body(proc, acp, module.version, module.harness, me)
        await acp.initialize()
        mcps = self._mcps(module, me, json.loads(s["mcps"]))
        if any(m.get("type") == "http" for m in mcps) and not (acp.capabilities.get("mcpCapabilities") or {}).get("http"):
            raise ValueError(f"harness {module.harness} cannot use HTTP MCP servers")
        meta = harness.SESSION_META.get(module.harness)
        acp_id = s["acp_id"]
        if acp_id and s["harness"] != module.harness:  # one harness cannot read another's memory
            body.story = self._story(s)
            acp_id = None
        if acp_id:
            await acp.load_session(acp_id, s["workspace"], mcps, meta)
        else:
            acp_id = await acp.new_session(s["workspace"], mcps, meta)
        self.store.update_session(sid, version=module.version, model=module.model, acp_id=acp_id)
        if not body.story:
            self.store.update_session(sid, harness=module.harness)
        return body

    def _story(self, s: dict[str, Any]) -> str:
        """What was said before this turn, also in the sessions this one was forked from."""
        said = "SELECT * FROM entries WHERE session = ? AND kind IN ('message', 'output') AND "
        rows = self.store.rows(said + "turn < ? ORDER BY id", s["id"], s["turns"])
        while s["forked_from"]:
            rows = self.store.rows(said + "ts < ? ORDER BY id", s["forked_from"], s["created"]) + rows
            s = self.store.session(s["forked_from"])
        lines = [f"[{'you' if r['kind'] == 'output' else json.loads(r['data'])['from'] or 'unknown'}]\n{r['text']}" for r in rows]
        return ("You take over this conversation. What was said until now, without the work in between "
                "(the files are in the working directory):\n\n" + "\n\n".join(lines) + "\n\n[end of what was said]\n\n")

    async def _stop_body(self, sid: str) -> None:
        if body := self._bodies.pop(sid, None):
            body.acp.close()
            await harness.stop(body.proc)

    def _identity(self, s: dict[str, Any]) -> Caller:
        return Caller(self.url, s["id"], self.name, bool(s["improve"]))

    @staticmethod
    def _mcps(module: Module, me: Caller, more: dict[str, str]) -> list[dict[str, Any]]:
        """Other wrappers get this session's return address. Other MCP servers do not."""
        headers = [{"name": k, "value": v} for k, v in me.headers().items()]
        return ([{"type": "http", "name": n, "url": u, "headers": headers} for n, u in module.agents.items()]
                + [{"type": "http", "name": n, "url": u, "headers": []} for n, u in more.items()]
                + module.mcps)

    def _finish(self, sid: str, turn: int, message: int, output: str) -> None:
        self.store.db.execute("BEGIN")
        self.store.db.execute("DELETE FROM inbox WHERE id = ?", (message,))
        self.store.update_session(sid, state="idle", last_output=output)
        if output:
            self.store.record(sid, turn, "output", output)
            self.store.insert("outbox", session=sid, turn=turn, body=output)
        self.store.db.execute("COMMIT")
        if output:
            self._delivery.wake(sid)
