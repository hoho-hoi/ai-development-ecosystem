"""A module: the folder that decides what an agent is.

    execution/        what runs (the folder itself, when it has no execution/)
      module.yaml     name, description, harness, model, agents, mcps, ...
      AGENTS.md       instructions
      skills/         one folder per skill
      tools.py        `tools = [...]`: the functions published as MCP tools
      design.yaml     how it is made, and which requirements each decision is for
    requirements/     *.yaml: what it must do, and why
    evaluations/      cases.yaml and criteria.yaml: how it is tried
    VERSION           an opaque string, written by whatever deploys the folder

Only execution/ reaches the harness (its instructions and skills); the rest is for people and
the improver, through the development MCP. The wrapper only compares VERSION; it knows nothing
about git.
"""

from __future__ import annotations

import importlib.util
import itertools
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from .config import expand

log = logging.getLogger(__name__)
_serial = itertools.count(1)


@dataclass(frozen=True)
class Module:
    directory: Path  # what runs: module.yaml, AGENTS.md, skills/, tools.py
    root: Path  # the module's folder: VERSION, and requirements/ and evaluations/ if it has them
    version: str
    name: str
    harness: str
    model: str | None = None
    description: str = ""
    effort: str | None = None
    agents: dict[str, str] = field(default_factory=dict)  # name -> URL of another wrapper's public MCP
    mcps: list[dict[str, Any]] = field(default_factory=list)  # other MCP servers, as ACP takes them
    env: dict[str, str] = field(default_factory=dict)
    permissions: str = "allow"  # what to answer when the harness asks: allow | deny
    repository: dict[str, Any] = field(default_factory=dict)  # only passed on by `info`
    tools: tuple[Callable[..., Any], ...] = ()

    @property
    def instructions(self) -> str:
        f = self.directory / "AGENTS.md"
        return f.read_text(encoding="utf-8") if f.is_file() else ""

    @property
    def skills(self) -> list[Path]:
        return sorted(p.parent for p in (self.directory / "skills").glob("*/SKILL.md"))


def read_version(directory: Path) -> str:
    f = directory / "VERSION"
    return f.read_text(encoding="utf-8").strip() if f.is_file() else "unversioned"


def skill_description(skill: Path) -> str:
    """What the head of its SKILL.md says it is for; empty when it has no readable one."""
    parts = (skill / "SKILL.md").read_text(encoding="utf-8").split("---", 2)
    try:
        head = yaml.safe_load(parts[1]) if len(parts) == 3 and not parts[0].strip() else None
    except yaml.YAMLError:
        return ""
    return str(head.get("description") or "") if isinstance(head, dict) else ""


def _load_tools(directory: Path) -> tuple[Callable[..., Any], ...]:
    f = directory / "tools.py"
    if not f.is_file():
        raise ValueError("tools.py is missing: a module lists the tools it publishes there")
    spec = importlib.util.spec_from_file_location(f"agora_module_tools_{next(_serial)}", f)
    assert spec
    py = importlib.util.module_from_spec(spec)
    # compiled here, not imported through a .pyc: two deploys within a second must not share a cache
    exec(compile(f.read_text(encoding="utf-8"), str(f), "exec"), py.__dict__)
    return tuple(py.tools)


def _acp_mcp(m: dict[str, Any]) -> dict[str, Any]:
    if "url" in m:
        return {"type": "http", "name": m["name"], "url": m["url"],
                "headers": [{"name": k, "value": str(v)} for k, v in (m.get("headers") or {}).items()]}
    return {"name": m["name"], "command": m["command"], "args": [str(a) for a in m.get("args") or []],
            "env": [{"name": k, "value": str(v)} for k, v in (m.get("env") or {}).items()]}


def running_part(folder: Path) -> Path:
    return folder / "execution" if (folder / "execution" / "module.yaml").is_file() else folder


def load_module(folder: Path) -> Module:
    version, directory = read_version(folder), running_part(folder)
    raw = expand(yaml.safe_load((directory / "module.yaml").read_text(encoding="utf-8")))
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", raw.get("name", "")):
        raise ValueError(f"{raw.get('name')!r}: name must be lowercase letters, digits and '-'")
    raw["mcps"] = [_acp_mcp(m) for m in raw.get("mcps") or []]
    clash = {m["name"] for m in raw["mcps"]} & set(raw.get("agents") or {})
    if clash:
        raise ValueError(f"{raw.get('name')!r}: used in both agents and mcps: {', '.join(sorted(clash))}")
    return Module(directory=directory, root=folder, version=version, tools=_load_tools(directory), **raw)


class ModuleSource:
    """The module as last deployed whole. Read again when VERSION changes, and used from a
    copy: a deploy under way or a broken one leaves the last good one in use, all of it."""

    def __init__(self, directory: Path, copies: Path):
        self.directory, self.copies = directory, copies
        self._module = self._load()
        self._bad: str | None = None
        self.error: str | None = None

    def _load(self) -> Module:
        copy = Path(tempfile.mkdtemp(prefix=f"{self.directory.name}-", dir=self.copies))
        try:
            shutil.copytree(self.directory, copy, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            return load_module(copy)
        except Exception:
            shutil.rmtree(copy)
            raise

    def current(self) -> Module:
        version = read_version(self.directory)
        if version not in (self._module.version, self._bad):
            try:
                new = self._load()
                if new.name != self._module.name:
                    raise ValueError("a running module cannot change its name")
                self._module, self._bad, self.error = new, None, None
            except Exception as e:
                self._bad, self.error = version, f"version {version} not loaded: {e}"
                log.exception("%s: %s", self._module.name, self.error)
        return self._module
