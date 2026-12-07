"""Runners turn a prepared session bundle into a running ACP agent process.

A bundle is a host directory with two parts:
    workspace/  the stripped checkout the agent works in
    agora/         the per-session harness config (see harness.py)

The runner decides where those live at runtime and gives back the agent's
stdio streams for the ACP connection.
"""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..spec import Spec

STREAM_LIMIT = 64 * 1024 * 1024  # ACP frames can carry whole files


@dataclass
class RunHandle:
    process: asyncio.subprocess.Process
    workspace_path: str  # cwd for ACP session/new, as seen by the agent
    agora_path: str  # per-session harness config dir, as seen by the agent
    broker_url: str  # the place's URL as reachable from the agent (its MCP endpoint is /mcp)
    info: dict[str, Any] = field(default_factory=dict)

    @property
    def reader(self) -> asyncio.StreamReader:
        assert self.process.stdout is not None
        return self.process.stdout

    @property
    def writer(self) -> asyncio.StreamWriter:
        assert self.process.stdin is not None
        return self.process.stdin  # type: ignore[return-value]


class Runner(abc.ABC):
    contained = False  # whether each session runs isolated (a container), with only what it is given
    name: str = "runner"
    broker_url: str = ""
    can_resume: bool = False  # a stopped body can be started again (resume)

    @abc.abstractmethod
    def runtime_paths(self, bundle: Path) -> tuple[str, str]:
        """(workspace path, agora path) as the agent will see them."""

    @abc.abstractmethod
    async def start(
        self,
        session_id: str,
        spec: Spec,
        bundle: Path,
        env: dict[str, str],
        stderr_path: Path,
        secrets: dict[str, str] | None = None,
    ) -> RunHandle:
        ...

    async def stop(self, handle: RunHandle, timeout: float = 10) -> None:
        proc = handle.process
        if proc.returncode is None and proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def resume(self, handle: RunHandle, stderr_path: Path) -> RunHandle:
        """Start a body stopped with stop() again, as it was left (files and
        all); the agent process is new."""
        raise NotImplementedError(f"the {self.name} runner cannot resume a stopped body")

    @abc.abstractmethod
    async def collect(self, handle: RunHandle, record_subdir: str, dest: Path) -> bool:
        """Copy the harness's own session records out before destruction."""

    @abc.abstractmethod
    async def snapshot_workspace(self, handle: RunHandle, dest: Path, subpath: str = "") -> None:
        """Copy the session's workspace as it is now (or one directory of it)
        into dest: for clone, and for running a module from a workspace."""

    @abc.abstractmethod
    async def read_file(self, handle: RunHandle, path: str) -> bytes:
        """A file in the session's body (absolute as the agent sees it, or
        relative to its workspace), read as the agent user."""

    @abc.abstractmethod
    async def write_secret(self, handle: RunHandle, name: str, data: bytes) -> str:
        """Put `data` in the session's body as <agora path>/secrets/<name>,
        readable by the agent user only. Returns the path as the agent sees it."""

    @abc.abstractmethod
    async def destroy(self, handle: RunHandle) -> None:
        ...

    async def cleanup_orphans(self) -> list[str]:
        """Remove what a previous run of this broker left behind."""
        return []
