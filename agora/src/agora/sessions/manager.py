"""The session manager: the people of a place, their states, status, cost and death."""

from __future__ import annotations

import asyncio
import math
import secrets
import shutil
import time
from datetime import datetime
from typing import Any
from ..config import BrokerConfig
from ..federation import Federation
from ..federation import PlaceError
from ..identity import OPERATOR
from ..identity import Key
from ..identity import session_id_for
from ..identity import split_address
from ..modules import ModuleCache
from ..gateway import Gateway
from ..spec import Catalog
from ..telemetry import Telemetry
from ..runner import Runner
from ..store import StateStore
from ..store import now
from .base import BrokerError
from .base import NotFound
from .base import Forbidden
from .base import Unreachable
from .base import token_hash
from .base import Session
from .base import log
from .base import SECRET_NAME_RE
from .launch import Launching
from .mail import Mailing

class SessionManager(Launching, Mailing):
    def __init__(
        self,
        cfg: BrokerConfig,
        store: StateStore,
        catalog: Catalog,
        runner: Runner,
        federation: Federation,
        telemetry: Telemetry | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.telemetry = telemetry or Telemetry()
        gw = cfg.llm_gateway
        self.gateway = Gateway(gw.url, gw.session_url or gw.url, gw.master_key_env) if gw else None
        self.catalog = catalog
        self.runner = runner
        self.fed = federation
        self.place = federation.name
        self.sessions: dict[str, Session] = {}
        self._by_token: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self.modules = ModuleCache(cfg.state_dir / "modules")
        self._state_changed = asyncio.Event()  # replaced on every state change
        # The operator signs with the place's own key: the place vouches for it.
        self.operator = self._add(
            Session(
                id=OPERATOR,
                name=OPERATOR,
                kind="operator",
                harness=None,
                state="active",
                depth=0,
                token=secrets.token_urlsafe(24),  # never used; the place key authenticates the operator
                created_at=now(),
                key=federation.key,
            )
        )

    # --- addresses -----------------------------------------------------------
    def address(self, s: Session) -> str:
        # Callers from other places carry their full address as their id.
        return s.id if "@" in s.id else f"{s.id}@{self.place}"

    def split(self, ref: str) -> tuple[str, str | None]:
        """(ref, None) for here, (ref, place) for another place."""
        try:
            r, place = split_address(ref)
        except ValueError as e:
            raise BrokerError(str(e)) from None
        return (r, None) if place in (None, self.place) else (r, place)

    def summary(self, s: Session) -> dict[str, Any]:
        return {
            "id": s.id,
            "address": self.address(s),
            "place": self.place,
            "name": s.name,
            "kind": s.kind,
            "harness": s.harness,
            "module": f"{s.spec.id}@{s.spec.version}" if s.spec else None,
            "state": s.state,
            "parent": s.parent_id,
            "cloned_from": s.meta.get("cloned_from"),
            "depth": s.depth,
            "created_at": s.created_at,
            "ended_at": s.ended_at,
            "end_reason": s.end_reason,
        }

    # --- bookkeeping --------------------------------------------------------
    def _add(self, s: Session) -> Session:
        self.sessions[s.id] = s
        self._by_token[token_hash(s.token)] = s.id
        self.store.add_secret(f"token:{s.id}", s.token)
        self.store.upsert_session(s.row())
        return s

    def _new_person(self, **fields: Any) -> Session:
        key = Key.generate()
        return Session(id=session_id_for(key.public), key=key, token=secrets.token_urlsafe(32), created_at=now(), **fields)

    def _set_state(self, s: Session, state: str, **extra: Any) -> None:
        old, s.state = s.state, state
        t = time.monotonic()
        if old == "busy" and s.busy_since is not None:
            s.busy_seconds += t - s.busy_since
            s.busy_since = None
        if state == "busy":
            s.busy_since = t
        self.store.upsert_session(s.row())
        self.store.record("session.state", session_id=s.id, old=old, new=state, **extra)
        if state in ("idle", "failed", "terminated"):
            s.ready.set()
            self._wake_watchers(s)
        changed, self._state_changed = self._state_changed, asyncio.Event()
        changed.set()

    def _wake_watchers(self, s: Session) -> None:
        for other in self.sessions.values():
            if other.watching.get(s.id):
                other.mail.set()

    def quiet(self, s: Session) -> bool:
        """s can send nothing more for now: it has ended, or it is a managed
        person that is idle with nothing unread to start a turn."""
        if not s.live:
            return True
        return s.kind == "managed" and s.state in ("idle", "asleep") and not self.store.unread(s.id, limit=1)

    def by_token(self, token: str) -> Session:
        sid = self._by_token.get(token_hash(token))
        s = self.sessions.get(sid) if sid else None
        if not s or not s.live:
            raise Forbidden("unknown or expired session token")
        return s

    def resolve(self, ref: str, live_only: bool = True) -> Session:
        ref, place = self.split(ref)
        if place:
            raise BrokerError(f"{ref}@{place} lives in another place")
        if ref in self.sessions and (self.sessions[ref].live or not live_only):
            return self.sessions[ref]
        matches = [s for s in self.sessions.values() if s.name == ref and (s.live or not live_only)]
        if not matches:
            raise NotFound(f"no {'live ' if live_only else ''}session {ref!r} in {self.place}")
        return max(matches, key=lambda s: s.created_at)

    def _unique_name(self, wanted: str) -> str:
        wanted = wanted.replace("@", "-")  # "@" separates a name from its place
        taken = {s.name for s in self.sessions.values() if s.live}
        if wanted not in taken:
            return wanted
        n = 2
        while f"{wanted}-{n}" in taken:
            n += 1
        return f"{wanted}-{n}"

    # --- callers from other places ------------------------------------------------
    @staticmethod
    def role(caller: Session) -> str:
        """What a caller counts as for spawnableBy: operator, external or a spec id."""
        if caller.kind == "operator":
            return "operator"
        if caller.kind == "remote":
            return str(caller.meta.get("role") or "")
        if caller.kind == "external":
            return "external"
        return caller.spec.id if caller.spec else ""

    def caller_info(self, caller: Session) -> dict[str, Any]:
        return {
            "address": self.address(caller),
            "name": caller.name,
            "role": self.role(caller),
            "operator": caller.kind == "operator",
            "depth": caller.depth,
        }

    def remote_caller(self, info: dict[str, Any], place: str) -> Session:
        """Someone at a trusted place, as that place vouches for them."""
        address = str(info.get("address") or "")
        if split_address(address)[1] != place:
            raise Forbidden(f"place {place} may only speak for its own residents, not {address!r}")
        return Session(
            id=address,
            name=str(info.get("name") or address),
            kind="operator" if info.get("operator") else "remote",
            harness=None,
            state="active",
            depth=int(info.get("depth") or 0),
            token="",
            created_at=now(),
            meta={"role": info.get("role"), "place": place},
        )

    async def forward(self, caller: Session, place: str, tool: str, args: dict[str, Any], timeout: float = 120) -> Any:
        """Run a tool at another place on behalf of a caller here."""
        try:
            return await self.fed.post(
                place, "/federation/call", {"caller": self.caller_info(caller), "tool": tool, "args": args}, timeout
            )
        except PlaceError as e:
            err = NotFound(str(e)) if e.status == 404 else Forbidden(str(e)) if e.status == 403 else Unreachable(str(e))
            raise err from None

    # --- external people --------------------------------------------------------
    def register_external(self, name: str, harness: str | None, cwd: str | None, channel: bool) -> Session:
        s = self._add(
            self._new_person(
                name=self._unique_name(name or "external"),
                kind="external",
                harness=harness,
                state="active",
                depth=0,
                meta={"cwd": cwd, "channel": channel},
            )
        )
        self.store.record("session.register", session_id=s.id, name=s.name, harness=harness, cwd=cwd, channel=channel)
        return s

    # --- birth: spawn and clone ------------------------------------------------

    def list_sessions(self, module: str | None = None, state: str | None = None, include_ended: bool = False) -> list[dict[str, Any]]:
        out = []
        for s in self.sessions.values():
            if s.kind == "operator":
                continue
            if not include_ended and not s.live:
                continue
            if module and (not s.spec or s.spec.id != module):
                continue
            if state and s.state != state:
                continue
            out.append(self.summary(s))
        return out

    def cost_record(self) -> dict[str, dict[str, Any]]:
        """What sessions of each module have cost, from the sessions that ended
        here: per module, for each version and for all versions together, the
        number of sessions and the median and 90th percentile of their cost
        (USD, the session and every session it started) and of the session's
        own time in turns (seconds; waiting is not counted).
        Sessions whose own cost is unknown (no gateway) are left out."""
        rows = [r for r in self.store.session_rows() if r["kind"] == "managed"]
        kids: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if r["parent_id"]:
                kids.setdefault(r["parent_id"].split("@")[0], []).append(r)

        def tree_cost(r: dict[str, Any]) -> float:
            return (r["cost_usd"] or 0.0) + sum(tree_cost(k) for k in kids.get(r["id"], []))

        def pct(xs: list[float], p: float) -> float:
            xs = sorted(xs)
            return xs[min(len(xs) - 1, max(0, math.ceil(p * len(xs)) - 1))]

        def stats(rs: list[dict[str, Any]]) -> dict[str, Any]:
            costs = [tree_cost(r) for r in rs]
            out = {"sessions": len(rs), "cost_usd": {"median": round(pct(costs, 0.5), 4), "p90": round(pct(costs, 0.9), 4)}}
            secs = [r["busy_seconds"] for r in rs if r["busy_seconds"] is not None]
            if secs:  # time in turns (not waiting), of the sessions that recorded it
                out["busy_seconds"] = {"sessions": len(secs), "median": round(pct(secs, 0.5)), "p90": round(pct(secs, 0.9))}
            return out

        by_module: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if r["module_id"] and r["ended_at"] and r["cost_usd"] is not None:
                by_module.setdefault(r["module_id"], []).append(r)
        out = {}
        for mod, rs in by_module.items():
            versions: dict[str, list[dict[str, Any]]] = {}
            for r in rs:
                versions.setdefault(r["module_version"] or "?", []).append(r)
            out[mod] = {"all": stats(rs), "versions": {v: stats(x) for v, x in versions.items()}}
        return out

    async def refresh_cost(self, s: Session) -> None:
        """Read the session's cost from the LLM gateway (its virtual key)."""
        if not (s.llm_key and self.gateway):
            return
        try:
            s.cost_usd = await asyncio.to_thread(self.gateway.spend, s.llm_key)
        except Exception as e:  # keep the last known value
            self.store.record("session.error", session_id=s.id, stage="cost", error=repr(e))

    def status(self, ref: str) -> dict[str, Any]:
        s = self.resolve(ref, live_only=False)
        info = self.summary(s)
        info.update(
            {
                "last_text": s.last_text,
                # USD, as the LLM gateway recorded it (None: no gateway at this place)
                "cost_usd": s.cost_usd,
                "busy_seconds": round(s.busy_seconds + (time.monotonic() - s.busy_since if s.busy_since else 0), 1),
                "unread": len(self.store.unread(s.id)),
                "acp_session_id": s.acp_session_id,
                "fingerprint": s.spec.fingerprint if s.spec else None,
                "public_key": s.key.public_hex if s.key else None,
            }
        )
        end = s.ended_at or now()
        info["elapsed_seconds"] = round(
            (datetime.fromisoformat(end) - datetime.fromisoformat(s.created_at)).total_seconds(), 1
        )
        return info

    # --- death ------------------------------------------------------------
    async def give_secret(self, caller: Session, to: str, name: str, path: str) -> dict[str, Any]:
        """Copy a file from the caller's body into another session's body as
        <agora path>/secrets/<name> (e.g. a key the caller issued). The value
        never passes through a message: agora reads the file itself and redacts
        the value from every event; the record keeps who gave what to whom."""
        if caller.kind != "managed" or caller.handle is None:
            raise BrokerError("give_secret needs a session with a body (the file is read from it)")
        if not SECRET_NAME_RE.match(name):
            raise BrokerError("name: letters, digits, '.', '_' and '-' only, at most 64")
        target = self.resolve(to)
        if target.kind != "managed" or target.handle is None:
            raise BrokerError(f"{target.name} has no body to give a secret to")
        if target.state == "asleep":
            await self._wake(target)
        data = await self.runner.read_file(caller.handle, path)
        if not data or len(data) > 64 * 1024:
            raise BrokerError("the file must be non-empty and at most 64 KiB")
        text = data.decode(errors="replace")
        self.store.add_secret(name, text)
        self.store.add_secret(name, text.strip())
        dest = await self.runner.write_secret(target.handle, name, data)
        self.store.record("secret.give", session_id=caller.id, to=self.address(target), name=name, path=dest,
                          bytes=len(data))
        return {"to": self.address(target), "name": name, "path": dest}

    async def terminate(self, caller: Session, ref: str, reason: str | None = None) -> dict[str, Any]:
        s = self.resolve(ref, live_only=False)
        if caller.kind != "operator" and self.address(caller) not in (self.address(s), s.parent_id):
            raise Forbidden("only an operator, whoever made it, or the person itself may terminate it")
        if not s.live:
            return self.status(s.id)
        if s.kind == "managed":
            await self._finalize(s, "terminated", reason or f"terminated by {self.address(caller)}")
        else:
            s.ended_at = now()
            s.end_reason = reason or "unregistered"
            self._set_state(s, "terminated")
            await self._drop_mail(s, s.end_reason)
            s.mail.set()  # wake pending receives
            self.store.record("session.end", session_id=s.id, state="terminated", reason=s.end_reason)
        return self.status(s.id)

    async def _drop_mail(self, s: Session, reason: str) -> None:
        """s is ending: its unread messages will never be read. They are
        dropped and recorded; nobody is sent anything."""
        for m in self._take(s, via="dropped"):
            self.store.record("message.dropped", session_id=s.id, thread_id=m["thread_id"], message_id=m["id"], reason=reason)

    async def _finalize(self, s: Session, state: str, reason: str) -> None:
        if not s.live:
            await s.finalized.wait()
            return
        s.ended_at = now()
        s.end_reason = reason
        prev = s.state
        s.state = "stopping"
        current = asyncio.current_task()
        for t in s.tasks:
            if t is not current:
                t.cancel()
        await self._drop_mail(s, reason)
        try:
            if s.acp and prev == "busy" and s.acp_session_id:
                try:
                    await asyncio.wait_for(s.acp.cancel(s.acp_session_id), 2)
                except Exception:
                    pass
            if s.handle:
                await self.runner.stop(s.handle)
                await self.runner.destroy(s.handle)
            elif s.spec is not None and not self.cfg.keep_bundles:
                shutil.rmtree(self.cfg.state_dir / "bundles" / s.id, ignore_errors=True)
            if s.acp:
                await s.acp.close()
            if s.llm_key and self.gateway:
                await self.refresh_cost(s)  # the key's spend is gone once it is deleted
                key, s.llm_key = s.llm_key, None
                await asyncio.to_thread(self.gateway.revoke, key)
        except Exception as e:
            log.exception("cleanup of %s failed", s.id)
            self.store.record("session.error", session_id=s.id, stage="cleanup", error=repr(e))
        finally:
            s.state = prev  # let _set_state log the real transition
            self._set_state(s, state, reason=reason)
            self.store.record("session.end", session_id=s.id, state=state, reason=reason)
            self.telemetry.session_end(s.id, state, reason)
            s.mail.set()
            s.finalized.set()

    async def shutdown(self) -> None:
        live = [s for s in self.sessions.values() if s.kind == "managed" and s.live]
        await asyncio.gather(*(self._finalize(s, "terminated", "place shutdown") for s in live), return_exceptions=True)
