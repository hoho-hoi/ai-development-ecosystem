"""Birth, cloning and the body's life: spawn, launch, connect, sleep and wake, turns."""

from __future__ import annotations

import asyncio
import os
import posixpath
import shutil
import urllib.parse
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any
from ..acp_client import AcpClient
from ..harness import BRIDGE_SERVER
from ..harness import CREDENTIAL_FILES
from ..harness import harness_model_id
from ..harness import harness_record_dir
from ..harness import prepare_harness_config
from ..harness import resolve_definition
from ..harness import session_meta
from ..jsonrpc import ConnectionClosed
from ..jsonrpc import RpcError
from ..gateway import HARNESS_ENV
from ..gateway import uses_gateway
from ..modules import check_relative
from ..spec import Spec
from ..spec import Workspace
from ..workspace import shared_workspace
from .base import BrokerError
from .base import NotFound
from .base import Forbidden
from .base import _rand
from .base import Session
from .base import format_injection
from .base import log

class Launching:
    """Part of SessionManager: how a person is born and lives."""

    def _check_spawn_policy(self, caller: Session, spec: Spec) -> None:
        if caller.kind == "operator":
            return
        allowed = spec.spawnable_by
        who = self.role(caller)
        if "*" not in allowed and who not in allowed:
            raise Forbidden(f"{caller.name} ({who}) may not spawn spec {spec.id!r}; spawnableBy={allowed}")

    def _check_capacity(self, spec: Spec) -> None:
        # asleep sessions have no running body and do not count
        live = [s for s in self.sessions.values() if s.kind == "managed" and s.live and s.state != "asleep"]
        if len(live) >= self.cfg.max_sessions:
            raise Forbidden(f"place limit reached: {self.cfg.max_sessions} running managed sessions")
        same = [s for s in live if s.spec and s.spec.id == spec.id]
        if len(same) >= spec.limits.max_concurrent:
            raise Forbidden(f"spec {spec.id!r} limit reached: {spec.limits.max_concurrent} running sessions")

    async def _born(self, caller: Session, spec: Spec, name: str | None, meta: dict[str, Any]) -> Session:
        async with self._lock:
            self._check_spawn_policy(caller, spec)
            self._check_capacity(spec)
            return self._add(
                self._new_person(
                    name=self._unique_name(name or spec.id),
                    kind="managed",
                    harness=spec.runtime.harness,
                    state="preparing",
                    depth=caller.depth + 1,
                    parent_id=self.address(caller),
                    spec=spec,
                    meta=meta,
                    tools=frozenset(spec.runtime.broker_tools),
                )
            )

    async def _wait_ready(self, s: Session, wait: bool, wait_timeout: float) -> None:
        if wait:
            try:
                await asyncio.wait_for(s.ready.wait(), wait_timeout)
            except asyncio.TimeoutError:
                pass

    async def spawn(
        self,
        caller: Session,
        module: str,
        task: str | None = None,
        workspace: dict[str, Any] | None = None,
        name: str | None = None,
        wait: bool = True,
        wait_timeout: float = 600,
        place: str | None = None,
        module_ref: str | None = None,
        module_path: str | None = None,
        module_workspace_path: str | None = None,
    ) -> dict[str, Any]:
        if module_workspace_path and (module or module_ref or module_path or (place and place != self.place)):
            raise BrokerError("module_workspace_path names the module by itself: no module, module_ref, "
                              "module_path or place with it")
        if not module and not module_workspace_path:
            raise BrokerError("spawn needs a module (or module_workspace_path)")
        if place and place != self.place:
            # The directory is one on that place's host, named as the caller there would see it.
            if not (workspace or {}).get("path"):
                raise BrokerError(f"spawn at {place} needs workspace.path: a directory on {place}'s host")
            # Born elsewhere; the task is then an ordinary signed message from the caller.
            args = {"module": module, "workspace": workspace, "name": name, "wait": wait,
                    "wait_timeout": wait_timeout, "module_ref": module_ref, "module_path": module_path}
            st = await self.forward(caller, place, "spawn", {k: v for k, v in args.items() if v is not None},
                                    timeout=wait_timeout + 60)
            task_message_id = None
            if task:
                task_message_id = (await self.send(caller, st["address"], task))["message_id"]
            return {**st, "task_message_id": task_message_id}
        try:
            ws = Workspace.model_validate(workspace or {})
        except Exception as e:
            raise BrokerError(f"bad workspace: {e}") from None
        if ws.path is not None:
            ws = ws.model_copy(update={"path": self._workspace_dir(caller, ws.path)})
        elif caller.kind == "managed" and caller.meta.get("workspace_dir"):
            ws = Workspace(path=caller.meta["workspace_dir"])  # by default, where the caller works
        else:
            raise BrokerError("spawn needs a workspace: {\"path\": <a directory on this place's host>} "
                              "(a session that leaves it out works where its caller works)")
        try:
            if module_workspace_path:
                spec = await self._workspace_module(caller, module_workspace_path, ws)
            else:
                spec = await asyncio.to_thread(self.catalog.get, module, module_ref=module_ref,
                                               module_path=module_path, workspace=ws)
        except KeyError as e:
            raise NotFound(str(e)) from None
        except ValueError as e:  # SpecError, ModuleError
            raise BrokerError(str(e)) from None
        s = await self._born(caller, spec, name, {"workspace_dir": ws.path})
        self.store.record(
            "session.spawn",
            session_id=s.id,
            caller=self.address(caller),
            spec=spec.resolved_dump(),
            fingerprint=spec.fingerprint,
            task=task,
            module_ref_override=module_ref,
            module_path_override=module_path,
            module_workspace_path=module_workspace_path,
            runner=self.runner.name,
            public_key=s.key.public_hex if s.key else None,
        )
        self._trace_start(s, caller)
        s.tasks.append(asyncio.create_task(self._launch(s)))
        task_message_id = None
        if task:
            task_message_id = (await self.send(caller, s.id, task))["message_id"]
        await self._wait_ready(s, wait, wait_timeout)
        return {**self.status(s.id), "task_message_id": task_message_id}

    def _workspace_dir(self, caller: Session, path: str) -> str:
        """The host directory a spawn's workspace.path names. A session names
        its own workspace or a directory inside it, as it sees it; it can only
        pass on a directory it works in directly. Anyone else (the operator, a
        registered session on the host) names a host path."""
        if caller.kind == "managed":
            own = caller.meta.get("workspace_dir")
            if not own or caller.handle is None:
                raise BrokerError("workspace.path: you have no directory of your own to pass on "
                                  "(started before v0.29.0); the operator can give a host path")
            seen = PurePosixPath(caller.handle.workspace_path)
            p = PurePosixPath(posixpath.normpath(str(seen / path)))  # an absolute path stays as it is
            if not p.is_relative_to(seen):
                raise BrokerError(f"workspace.path must be your workspace ({seen}) or inside it")
            root = Path(own).resolve()
            host = (root / p.relative_to(seen)).resolve()
            if not host.is_relative_to(root):
                raise BrokerError(f"workspace.path must be your workspace ({seen}) or inside it")
        else:
            host = Path(path).expanduser()
            if not host.is_absolute():
                raise BrokerError("workspace.path must be an absolute path on this place's host")
            host = host.resolve()
        if not host.is_dir():
            raise BrokerError(f"workspace.path: {path} is not a directory")
        return str(host)

    async def _workspace_module(self, caller: Session, path: str, ws: Workspace) -> Spec:
        """A custom module: the module at `path` in the caller's own workspace,
        as it is now (e.g. one the caller is writing). The caller must be a
        session with a workspace; the copy runs like any module."""
        if caller.kind != "managed" or caller.handle is None:
            raise BrokerError("module_workspace_path needs a session with a workspace")
        if path.startswith("/"):  # as the caller sees it, e.g. /workspace/x
            root = PurePosixPath(caller.handle.workspace_path)
            if not PurePosixPath(path).is_relative_to(root):
                raise BrokerError(f"module_workspace_path must be inside your workspace ({root})")
            path = str(PurePosixPath(path).relative_to(root))
        check_relative(path, "module_workspace_path")
        dest = self.cfg.state_dir / "custom-modules" / _rand("w")
        await self.runner.snapshot_workspace(caller.handle, dest, subpath=path)
        origin = {"workspace_of": self.address(caller), "path": path}
        return await asyncio.to_thread(self.catalog.from_directory, dest, origin, workspace=ws)

    def _trace_start(self, s: Session, caller: Session) -> None:
        assert s.spec is not None
        rt = s.spec.runtime
        self.telemetry.session_start(s.id, caller.id, {
            "gen_ai.agent.name": s.spec.id, "gen_ai.agent.id": self.address(s), "gen_ai.request.model": rt.model,
            "agora.module.version": s.spec.version, "agora.fingerprint": s.spec.fingerprint,
            "agora.harness": f"{rt.harness}@{rt.version}", "agora.parent": s.parent_id, "agora.place": self.place,
        })

    async def clone(
        self, caller: Session, ref: str, name: str | None = None, wait: bool = True, wait_timeout: float = 600
    ) -> dict[str, Any]:
        """A new person with the source's memories so far: its workspace as it
        is now and its harness's conversation records, resumed in a new body
        (ACP session/load). New key, address and mailbox."""
        src = self.resolve(ref)
        if src.kind != "managed" or not src.spec or not src.handle:
            raise BrokerError(f"{src.name} has no body to clone (state {src.state})")
        spec = src.spec
        s = await self._born(
            caller, spec, name or f"{src.name}-clone",
            {"cloned_from": self.address(src), "workspace_dir": src.meta.get("workspace_dir")},
        )
        bundle = self.cfg.state_dir / "bundles" / s.id
        seed = bundle.parent / f"{s.id}.seed"
        try:
            bundle.mkdir(parents=True)
            if spec.workspace.path is None:  # a shared directory is shared by the copy too
                await self.runner.snapshot_workspace(src.handle, bundle / "workspace")
            await self.runner.collect(src.handle, harness_record_dir(spec), seed)
            for cred in CREDENTIAL_FILES.get(spec.runtime.harness, ()):
                for f in seed.rglob(cred) if seed.exists() else ():
                    f.unlink()
        except Exception as e:
            self.store.record("session.error", session_id=s.id, stage="clone", error=repr(e))
            await self._finalize(s, "failed", f"clone failed: {e}")
            return self.status(s.id)
        load = src.acp_session_id if spec.runtime.session_mode == "persistent" else None
        self.store.record(
            "session.clone",
            session_id=s.id,
            caller=self.address(caller),
            source=self.address(src),
            source_state=src.state,
            source_conversation=src.acp_session_id,
            fingerprint=spec.fingerprint,
            public_key=s.key.public_hex if s.key else None,
        )
        self._trace_start(s, caller)
        s.tasks.append(asyncio.create_task(self._launch(s, seed=seed, load=load)))
        await self._wait_ready(s, wait, wait_timeout)
        return self.status(s.id)

    async def _launch(self, s: Session, seed: Path | None = None, load: str | None = None) -> None:
        """Make the body: workspace, harness config, container, ACP. A clone
        brings its workspace already in the bundle and its harness records in
        `seed`, and resumes the conversation `load`."""
        assert s.spec is not None
        spec = s.spec
        bundle = self.cfg.state_dir / "bundles" / s.id
        stderr_path = self.cfg.history_dir / "sessions" / s.id / "agent.stderr.log"
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if seed is None:
                bundle.mkdir(parents=True)
                if spec.workspace.path is None:
                    raise RuntimeError("no workspace directory")
                manifest = await asyncio.to_thread(shared_workspace, spec.workspace.path)
                self.store.record("session.workspace", session_id=s.id, **manifest)
            else:
                self.store.record("session.workspace", session_id=s.id, cloned_from=s.meta.get("cloned_from"))
            ws_path, agora_path = self.runner.runtime_paths(bundle)
            (bundle / "agora").mkdir()
            definition = resolve_definition(spec)
            module_mcp: list[dict[str, Any]] = []
            if definition.module:
                assert definition.manifest is not None
                self.store.record("session.module", session_id=s.id, **definition.manifest)
                # The whole module goes into the session, so its MCP servers can run from it.
                await asyncio.to_thread(
                    shutil.copytree, definition.module.directory, bundle / "agora" / "module", symlinks=True
                )
                module_mcp = definition.module.mcp_servers(f"{agora_path}/module")
            via_gateway = bool(self.gateway) and uses_gateway(spec.runtime.harness)
            env = prepare_harness_config(
                spec, bundle / "agora", agora_path, definition.instructions, definition.skill_dirs,
                llm_url=self.gateway.session_url if via_gateway else None,
                contained=getattr(self.runner, "contained", False),
            )
            if seed is not None and seed.exists():
                # The source's records, but this body's own config (instructions, settings, skills).
                target = bundle / "agora" / harness_record_dir(spec)
                fresh = set(os.listdir(target))
                shutil.copytree(
                    seed, target, dirs_exist_ok=True, symlinks=True,
                    ignore=lambda d, names: [n for n in names if Path(d) == seed and n in fresh],
                )
                shutil.rmtree(seed, ignore_errors=True)
            self.store.record("session.harness_env", session_id=s.id, env=env, secrets=spec.runtime.secret_env)
            for name, value in spec.runtime.secret_values().items():
                self.store.add_secret(name, value)
            if s.state != "preparing":  # terminated while preparing
                return
            self._set_state(s, "starting")
            extra_secrets: dict[str, str] = {}
            if via_gateway:
                url_var, key_var = HARNESS_ENV[spec.runtime.harness]
                meta = {"agora_session": self.address(s), "module": spec.id, "module_version": spec.version,
                        "fingerprint": spec.fingerprint, "place": self.place}
                s.llm_key = await asyncio.to_thread(self.gateway.mint, s.id, meta)
                self.store.add_secret("llm_key", s.llm_key)
                env[url_var] = self.gateway.session_url
                extra_secrets[key_var] = s.llm_key
                self.store.record("session.llm_key", session_id=s.id, gateway=self.gateway.session_url, metadata=meta)
            if spec.network.proxy:  # the place and the gateway are reached directly, not through the proxy
                direct = ["host.docker.internal", urllib.parse.urlsplit(self.runner.broker_url).hostname or ""]
                if via_gateway:
                    direct.append(urllib.parse.urlsplit(self.gateway.session_url).hostname or "")
                env["NO_PROXY"] = env["no_proxy"] = ",".join(h for h in direct if h)
            s.handle = await self.runner.start(s.id, spec, bundle, env, stderr_path, secrets=extra_secrets)
            self.store.record("session.process", session_id=s.id, **s.handle.info)
            s.tasks.append(asyncio.create_task(self._watch_process(s)))
            await self._connect(s, module_mcp, load)
            if s.state != "starting":
                return
            self._set_state(s, "idle", acp_session_id=s.acp_session_id)
            s.tasks.append(asyncio.create_task(self._worker(s)))
        except BrokerError as e:  # a condition to fix, not a bug
            log.warning("launch of %s refused: %s", s.id, e)
            self.store.record("session.error", session_id=s.id, stage="launch", error=str(e))
            await self._finalize(s, "failed", f"launch failed: {e}")
        except Exception as e:
            log.exception("launch of %s failed", s.id)
            self.store.record("session.error", session_id=s.id, stage="launch", error=repr(e))
            await self._finalize(s, "failed", f"launch failed: {e}")

    def _acp(self, s: Session) -> AcpClient:
        assert s.handle is not None and s.spec is not None

        def on_permission(params: dict[str, Any], outcome: dict[str, Any]) -> None:
            self.store.record("acp.permission", session_id=s.id, request=params, outcome=outcome)

        return AcpClient(s.handle.reader, s.handle.writer, permissions=s.spec.runtime.permissions,
                         on_permission=on_permission)

    async def _connect(self, s: Session, module_mcp: list[dict[str, Any]], load: str | None) -> None:
        """ACP over the body's stdio: agora's tools and the module's MCP
        servers, then a new conversation (or `load`, resumed)."""
        assert s.handle is not None and s.spec is not None
        spec = s.spec
        s.acp = self._acp(s)
        await s.acp.initialize()
        mcp_servers: list[dict[str, Any]] = []
        if spec.runtime.broker_tools:
            caps = (s.acp.agent_info.get("agentCapabilities") or {}).get("mcpCapabilities") or {}
            if not caps.get("http"):
                raise BrokerError("this harness cannot reach agora: its ACP adapter takes no HTTP MCP servers")
            # agora's tools: this place's MCP endpoint, with the session's token.
            # Which tools the session gets is decided by the place, from the token.
            mcp_servers.append(
                {
                    "type": "http",
                    "name": BRIDGE_SERVER,
                    "url": f"{s.handle.broker_url}/mcp",
                    "headers": [{"name": "Authorization", "value": f"Bearer {s.token}"}],
                }
            )
        names = [m["name"] for m in mcp_servers]
        clash = sorted({m["name"] for m in module_mcp} & set(names))
        if clash:
            raise BrokerError(f"the module's MCP servers clash with agora's: {', '.join(clash)}")
        mcp_servers += module_mcp
        s.mcp_servers = mcp_servers
        await self._open_conversation(s, load)

    async def _open_conversation(self, s: Session, load: str | None) -> None:
        assert s.acp is not None and s.handle is not None and s.spec is not None
        spec = s.spec
        if load:
            if not (s.acp.agent_info.get("agentCapabilities") or {}).get("loadSession"):
                raise BrokerError("this harness cannot resume a conversation (no ACP loadSession)")
            await s.acp.load_session(load, s.handle.workspace_path, s.mcp_servers, meta=session_meta(spec))
            s.acp_session_id = load
        else:
            s.acp_session_id, choice = await s.acp.new_session(
                s.handle.workspace_path, s.mcp_servers, model=harness_model_id(spec), meta=session_meta(spec)
            )
            if choice:
                self.store.record("session.model", session_id=s.id, **choice)

    async def _fresh_conversation(self, s: Session) -> None:
        """per_message mode: close the previous ACP session when the agent
        supports it, then open a new one in the same process."""
        assert s.acp is not None and s.handle is not None
        old = s.acp_session_id
        caps = (s.acp.agent_info.get("agentCapabilities") or {}).get("sessionCapabilities") or {}
        if old and caps.get("close") is not None:
            try:
                await s.acp.peer.request("session/close", {"sessionId": old}, timeout=10)
            except Exception as e:
                self.store.record("session.error", session_id=s.id, stage="session_close", error=repr(e))
        assert s.spec is not None
        s.acp_session_id, _ = await s.acp.new_session(
            s.handle.workspace_path, s.mcp_servers, model=harness_model_id(s.spec), meta=session_meta(s.spec)
        )
        self.store.record("session.conversation", session_id=s.id, acp_session_id=s.acp_session_id, previous=old)

    async def _watch_process(self, s: Session) -> None:
        assert s.handle is not None
        proc = s.handle.process
        code = await proc.wait()
        if s.live and s.state != "asleep" and s.handle is not None and s.handle.process is proc:
            await self._finalize(s, "failed", f"agent process exited with code {code}")

    async def _worker(self, s: Session) -> None:
        """Turn loop: ending a turn is an unbounded receive of the oldest
        unread message, which becomes the next prompt. Idle for
        idle_stop_minutes with nothing unread, the person goes to sleep."""
        idle = self.cfg.idle_stop_minutes
        wait = idle * 60 if idle and self.runner.can_resume else None
        while s.live:
            got = await self._wait_mail(s, lambda: self._take(s, limit=1, via="turn"), wait)
            if not s.live:
                return
            if not got:
                if s.state == "idle" and await self._sleep(s):
                    return
                continue
            if not await self._turn(s, got[0]):
                return

    async def _sleep(self, s: Session) -> bool:
        """Stop the body of an idle person; its files and its conversation
        stay. False if a message came first."""
        assert s.handle is not None
        async with s.body_lock:
            if s.state != "idle" or self.store.unread(s.id, limit=1):
                return False
            self._set_state(s, "asleep")
            self.store.record("session.sleep", session_id=s.id, idle_minutes=self.cfg.idle_stop_minutes)
            current = asyncio.current_task()
            for t in s.tasks:
                if t is not current:
                    t.cancel()
            s.tasks = [t for t in s.tasks if t is current]
            try:
                await self.refresh_cost(s)
                if s.acp:
                    await s.acp.close()
                    s.acp = None
                await self.runner.stop(s.handle)
            except Exception as e:
                log.exception("putting %s to sleep failed", s.id)
                self.store.record("session.error", session_id=s.id, stage="sleep", error=repr(e))
        return True

    async def _wake(self, s: Session) -> None:
        """Start the body of an asleep person again and go on with its
        conversation (when the harness can resume one; else a new one)."""
        assert s.spec is not None
        async with s.body_lock:
            if s.state != "asleep" or s.handle is None:
                return
            self._set_state(s, "starting")
            self.store.record("session.wake", session_id=s.id)
            stderr_path = self.cfg.history_dir / "sessions" / s.id / "agent.stderr.log"
            try:
                s.handle = await self.runner.resume(s.handle, stderr_path)
                s.tasks.append(asyncio.create_task(self._watch_process(s)))
                s.acp = self._acp(s)
                await s.acp.initialize()
                load = s.acp_session_id if s.spec.runtime.session_mode == "persistent" else None
                try:
                    await self._open_conversation(s, load)
                except (BrokerError, RpcError) as e:  # e.g. nothing was said yet, so nothing was saved
                    self.store.record("session.error", session_id=s.id, stage="resume", error=str(e))
                    await self._open_conversation(s, None)
                if s.state != "starting":
                    return
                self._set_state(s, "idle", acp_session_id=s.acp_session_id)
                s.tasks.append(asyncio.create_task(self._worker(s)))
            except Exception as e:
                log.exception("waking %s failed", s.id)
                self.store.record("session.error", session_id=s.id, stage="wake", error=repr(e))
                asyncio.create_task(self._finalize(s, "failed", f"wake failed: {e}"))

    async def _turn(self, s: Session, msg: dict[str, Any]) -> bool:
        assert s.acp is not None and s.acp_session_id is not None and s.spec is not None
        text = format_injection(msg)
        self._set_state(s, "busy", message_id=msg["id"])
        self.store.record(
            "message.inject", session_id=s.id, thread_id=msg["thread_id"], message_id=msg["id"], via="turn", text=text
        )
        try:
            if s.spec.runtime.session_mode == "per_message" and s.turns > 0:
                await self._fresh_conversation(s)
            s.turns += 1
            self.telemetry.turn_start(s.id, text, {"agora.message_id": msg["id"], "agora.thread_id": msg["thread_id"],
                                                   "agora.from": msg.get("from_id") or msg.get("from")})
            # The turn's traceparent goes with the prompt, for the harness to send
            # with its LLM calls so that they nest under this turn.
            tp = self.telemetry.traceparent(s.id)
            stop_reason, agent_text, final = await s.acp.prompt(s.acp_session_id, text,
                                                                meta={"traceparent": tp} if tp else None)
            self.telemetry.turn_end(s.id, agent_text, {"agora.stop_reason": stop_reason})
        except (ConnectionClosed, RpcError) as e:
            self.store.record("session.error", session_id=s.id, stage="prompt", error=repr(e))
            await self._finalize(s, "failed", f"prompt failed: {e}")
            return False
        s.last_text = final
        self.store.record(
            "turn.end",
            session_id=s.id,
            thread_id=msg["thread_id"],
            message_id=msg["id"],
            stop_reason=stop_reason,
            text=agent_text,
        )
        if not s.live:
            return False
        self._set_state(s, "idle")
        await self._send_final(s, msg, final)
        return True

    async def _send_final(self, s: Session, msg: dict[str, Any], final: str) -> None:
        """The turn's final answer (its text after the last tool call) goes to the
        session's caller, as a message from the session. Nothing when it is empty.
        Always upwards, so two sessions never answer each other's answers forever."""
        if not final.strip() or not s.parent_id:
            return
        from_caller = (msg.get("from_id") or msg.get("from") or "").split("@")[0] == s.parent_id.split("@")[0]
        try:
            await self.send(s, s.parent_id, final.strip(), reply_to=msg["id"] if from_caller else None)
        except Exception as e:  # the caller may be gone; the answer stays in the record (turn.end)
            self.store.record("session.error", session_id=s.id, stage="final", error=repr(e))

    # --- mail -------------------------------------------------------------------
