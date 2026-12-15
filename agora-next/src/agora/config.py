"""Host config: what this machine serves and how it runs harnesses. See README."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class HarnessCommand:
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class ImproveConfig:
    url: str  # the improver's public MCP; it must have the tool `improve`
    quiet_minutes: float = 10  # a session is looked at when nothing happened in it for this long
    every_minutes: float = 10  # how often to look for such sessions


@dataclass
class HostConfig:
    modules: list[Path]
    harnesses: dict[str, HarnessCommand]
    host: str = "127.0.0.1"
    port: int = 8780
    url: str = ""  # how other wrappers reach this host
    state_dir: Path = Path("~/.agora")
    idle_minutes: float = 10
    llm_url: str | None = None
    llm_key_env: str | None = None
    improve: ImproveConfig | None = None

    def __post_init__(self) -> None:
        self.url = (self.url or f"http://{self.host}:{self.port}").rstrip("/")
        self.state_dir = self.state_dir.expanduser().resolve()


def expand(value: Any) -> Any:
    """${VAR} in strings, from the environment. A variable that is not set is an error."""
    if isinstance(value, str):
        def look(m: re.Match[str]) -> str:
            if m[1] not in os.environ:
                raise ValueError(f"the environment variable {m[1]} is not set")
            return os.environ[m[1]]
        return re.sub(r"\$\{(\w+)\}", look, value)
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return value


def load_config(path: Path) -> HostConfig:
    raw = expand(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    base = path.resolve().parent

    def rel(p: str) -> Path:
        return (base / Path(p).expanduser()).resolve()

    def arg(a: str) -> str:
        return str(rel(a)) if a.startswith(("./", "../", "~/")) else a

    harnesses = {
        name: HarnessCommand([arg(str(c)) for c in h["command"]], {k: str(v) for k, v in (h.get("env") or {}).items()})
        for name, h in (raw.pop("harnesses", None) or {}).items()
    }
    if raw.get("improve"):
        raw["improve"] = ImproveConfig(**raw["improve"])
    llm = raw.pop("llm", None) or {}
    modules = [rel(p) for p in raw.pop("modules", None) or []]
    if "state_dir" in raw:
        raw["state_dir"] = rel(raw["state_dir"])
    return HostConfig(modules=modules, harnesses=harnesses, llm_url=llm.get("url"), llm_key_env=llm.get("key_env"), **raw)
