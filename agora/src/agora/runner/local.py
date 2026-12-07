"""LocalRunner: runs the adapter as a plain child process on the host.

There is NO isolation: the agent can read anything the broker user can. It
exists for development and tests, and must be enabled explicitly in the
broker config. HOME, cwd and the harness config dir still point inside the
session bundle, so the host's ~/.claude / ~/.codex are not picked up.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

from ..spec import MODULE_DOCKERFILE, Spec
from . import STREAM_LIMIT, RunHandle, Runner


PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM", "TZ", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")
if os.name == "nt":
    # Windows programs cannot start without these (node aborts in its crypto setup
    # without SYSTEMROOT; shells need COMSPEC and PATHEXT).
    PASSTHROUGH += ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "PROGRAMDATA",
                    "PROGRAMFILES", "PROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")


class LocalRunner(Runner):
    name = "local"
    can_resume = True

    def __init__(self, broker_url: str, keep_bundles: bool = False):
        self.broker_url = broker_url
        self.keep_bundles = keep_bundles
        self._launches: dict[str, tuple[list[str], dict[str, str]]] = {}  # bundle -> (argv, env), for resume

    def runtime_paths(self, bundle: Path) -> tuple[str, str]:
        return str(bundle / "workspace"), str(bundle / "home" / ".agora")

    async def start(self, session_id: str, spec: Spec, bundle: Path, env: dict[str, str], stderr_path: Path,
                    secrets: dict[str, str] | None = None) -> RunHandle:
        if (spec.module.directory / MODULE_DOCKERFILE).is_file():
            # The module's environment is an image layer; this runner has none.
            raise RuntimeError(f"module {spec.id} has a {MODULE_DOCKERFILE}: it needs the docker runner")
        workspace, agora = self.runtime_paths(bundle)
        if spec.workspace.path is not None:  # a directory to work in directly
            workspace = spec.workspace.path
        home = bundle / "home"
        # The bundle's agora/ dir becomes $HOME/.agora, mirroring the container layout.
        (home).mkdir(exist_ok=True)
        if (bundle / "agora").exists():
            (bundle / "agora").rename(Path(agora))
        child_env = {k: os.environ[k] for k in PASSTHROUGH if k in os.environ}
        child_env.update({"HOME": str(home), "TMPDIR": str(bundle / "tmp")})
        (bundle / "tmp").mkdir(exist_ok=True)
        child_env.update(spec.runtime.secret_values())
        child_env.update(secrets or {})
        child_env.update(env)
        self._launches[str(bundle)] = (list(spec.runtime.adapter), child_env)
        proc = await self._exec_adapter(list(spec.runtime.adapter), workspace, child_env, stderr_path)
        return RunHandle(
            process=proc,
            workspace_path=workspace,
            agora_path=agora,
            broker_url=self.broker_url,
            info={"runner": self.name, "pid": proc.pid, "bundle": str(bundle),
                  **({"workspace_dir": spec.workspace.path} if spec.workspace.path is not None else {}),
                  "harness": f"{spec.runtime.harness}@{spec.runtime.version} (local: {' '.join(spec.runtime.adapter)})"},
        )

    @staticmethod
    async def _exec_adapter(argv: list[str], cwd: str, env: dict[str, str], stderr_path: Path) -> asyncio.subprocess.Process:
        stderr = open(stderr_path, "ab")
        try:
            return await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=stderr, limit=STREAM_LIMIT, start_new_session=True,
            )
        finally:
            stderr.close()

    async def resume(self, handle: RunHandle, stderr_path: Path) -> RunHandle:
        argv, env = self._launches[handle.info["bundle"]]
        proc = await self._exec_adapter(argv, handle.workspace_path, env, stderr_path)
        return RunHandle(process=proc, workspace_path=handle.workspace_path, agora_path=handle.agora_path,
                         broker_url=handle.broker_url, info={**handle.info, "pid": proc.pid})

    async def collect(self, handle: RunHandle, record_subdir: str, dest: Path) -> bool:
        src = Path(handle.agora_path) / record_subdir
        if not src.exists():
            return False
        shutil.copytree(src, dest, dirs_exist_ok=True)
        return True

    async def snapshot_workspace(self, handle: RunHandle, dest: Path, subpath: str = "") -> None:
        shutil.copytree(Path(handle.workspace_path) / subpath, dest, symlinks=True)

    async def read_file(self, handle: RunHandle, path: str) -> bytes:
        return (Path(handle.workspace_path) / path).read_bytes()  # an absolute path stays as it is

    async def write_secret(self, handle: RunHandle, name: str, data: bytes) -> str:
        d = Path(handle.agora_path) / "secrets"
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = d / name
        f.touch(mode=0o600)
        f.write_bytes(data)
        return str(f)

    async def destroy(self, handle: RunHandle) -> None:
        if not self.keep_bundles:
            shutil.rmtree(handle.info["bundle"], ignore_errors=True)
