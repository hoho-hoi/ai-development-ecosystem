"""ACP client over a harness's stdio (newline-delimited JSON-RPC)."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Callable

from . import __version__

log = logging.getLogger(__name__)
STREAM_LIMIT = 64 * 1024 * 1024  # one frame can carry a whole file


class AcpError(Exception):
    pass


class AcpClient:
    def __init__(self, proc: asyncio.subprocess.Process, *, allow: bool):
        self._proc, self._allow = proc, allow
        self.on_update: Callable[[dict[str, Any]], None] = lambda u: None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.capabilities: dict[str, Any] = {}
        self._reader = asyncio.create_task(self._read())

    async def _write(self, frame: dict[str, Any]) -> None:
        assert self._proc.stdin
        self._proc.stdin.write((json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False) + "\n").encode())
        await self._proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        if self._reader.done():
            raise AcpError("the harness has stopped")
        rid = next(self._ids)
        fut = self._pending[rid] = asyncio.get_running_loop().create_future()
        try:
            await self._write({"id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout)
        except (ConnectionError, TimeoutError) as e:
            raise AcpError(f"{method}: {e or 'timed out'}") from e
        finally:
            self._pending.pop(rid, None)

    async def _read(self) -> None:
        assert self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue  # not a frame (a stray log line)
                if "method" in frame:
                    await self._incoming(frame)
                elif (fut := self._pending.get(frame.get("id"))) and not fut.done():
                    if "error" in frame:
                        err = frame["error"] or {}
                        fut.set_exception(AcpError(f"{err.get('message')} {err.get('data') or ''}".strip()))
                    else:
                        fut.set_result(frame.get("result"))
        except Exception:
            log.exception("reading from the harness failed")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AcpError("the harness stopped"))

    async def _incoming(self, frame: dict[str, Any]) -> None:
        method, params = frame["method"], frame.get("params") or {}
        if "id" not in frame:
            if method == "session/update":
                try:
                    self.on_update(params.get("update") or {})
                except Exception:
                    log.exception("recording an update failed")
        elif method == "session/request_permission":
            await self._write({"id": frame["id"], "result": {"outcome": self._decide(params.get("options") or [])}})
        else:
            await self._write({"id": frame["id"], "error": {"code": -32601, "message": f"not supported: {method}"}})

    def _decide(self, options: list[dict[str, Any]]) -> dict[str, Any]:
        for kind in ("allow_once", "allow_always") if self._allow else ("reject_once", "reject_always"):
            for o in options:
                if o.get("kind") == kind:
                    return {"outcome": "selected", "optionId": o["optionId"]}
        return {"outcome": "cancelled"}

    async def initialize(self) -> None:
        r = await self.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "agora", "version": __version__},
        }, timeout=120)
        self.capabilities = r.get("agentCapabilities") or {}

    async def new_session(self, cwd: str, mcps: list[dict[str, Any]], meta: dict[str, Any] | None) -> str:
        r = await self.request("session/new", {"cwd": cwd, "mcpServers": mcps, **({"_meta": meta} if meta else {})}, 300)
        return r["sessionId"]

    async def load_session(self, sid: str, cwd: str, mcps: list[dict[str, Any]], meta: dict[str, Any] | None) -> None:
        if not self.capabilities.get("loadSession"):
            raise AcpError("this harness cannot resume a conversation (no loadSession)")
        await self.request("session/load", {"sessionId": sid, "cwd": cwd, "mcpServers": mcps,
                                            **({"_meta": meta} if meta else {})}, 300)

    async def prompt(self, sid: str, text: str) -> tuple[str, dict[str, int]]:
        """One turn: (why it stopped, the tokens it used)."""
        r = await self.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]})
        return (r or {}).get("stopReason", "end_turn"), (r or {}).get("usage") or {}

    def close(self) -> None:
        self._reader.cancel()
