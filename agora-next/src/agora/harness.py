"""Start a harness for one session, configured from the module alone.

Everything that differs between harnesses is here. The harness gets its own
HOME, so nothing from the user's ~/.codex, ~/.claude or ~/.agents leaks in.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path
from typing import Any

from .acp import STREAM_LIMIT
from .config import HostConfig
from .module import Module

# Claude Code does not let a turn end without text: it tells the model to write something. So
# there the model writes this instead, and the wrapper takes it for no output.
SILENCE = "<nothing/>"
CLAUDE_NOTE = f"""

When you are to end a turn without writing anything, for example to wait for an answer, write
exactly `{SILENCE}` and nothing else.
"""

PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM", "TZ", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")


def _fresh_skills(module: Module, dest: Path) -> None:
    """This version's skills in place of the last one's. Others in the folder
    (the harness's own) stay."""
    dest.mkdir(parents=True, exist_ok=True)
    listing = dest.parent / "agora-skills.json"
    for old in json.loads(listing.read_text()) if listing.is_file() else []:
        shutil.rmtree(dest / old, ignore_errors=True)
    for s in module.skills:
        shutil.copytree(s, dest / s.name, symlinks=True)
    listing.write_text(json.dumps([s.name for s in module.skills]))


def _codex(module: Module, home: Path, cfg: HostConfig) -> dict[str, str]:
    d = home / ".codex"
    _fresh_skills(module, d / "skills")
    lines = ['cli_auth_credentials_store = "file"', "project_doc_max_bytes = 0"]
    if module.model:
        lines.append(f"model = {json.dumps(module.model)}")
    if module.effort:
        lines.append(f"model_reasoning_effort = {json.dumps(module.effort)}")
    if cfg.llm_url:
        lines += ['model_provider = "agora"', "", "[model_providers.agora]", 'name = "LLM gateway"',
                  f"base_url = {json.dumps(cfg.llm_url.rstrip('/') + '/v1')}", 'env_key = "AGORA_LLM_KEY"',
                  'wire_api = "responses"', "", "[shell_environment_policy]", 'exclude = ["AGORA_LLM_KEY"]']
    # the plugin catalog would be downloaded into every session's HOME (about 90 MB)
    lines += ["", "[features]", "plugins = false"]
    (d / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "AGENTS.md").write_text(module.instructions, encoding="utf-8")
    return {"CODEX_HOME": str(d), "NO_BROWSER": "1",
            "INITIAL_AGENT_MODE": "read-only" if module.permissions == "deny" else "workspace-write"}


def _claude(module: Module, home: Path, cfg: HostConfig) -> dict[str, str]:
    d = home / ".claude"
    _fresh_skills(module, d / "skills")
    (d / "CLAUDE.md").write_text(module.instructions + CLAUDE_NOTE, encoding="utf-8")
    (d / "settings.json").write_text(json.dumps({"effortLevel": module.effort} if module.effort else {}), encoding="utf-8")
    env = {"CLAUDE_CONFIG_DIR": str(d), "DISABLE_AUTOUPDATER": "1"}
    if module.model:
        env["ANTHROPIC_MODEL"] = module.model
    if cfg.llm_url:
        env["ANTHROPIC_BASE_URL"] = cfg.llm_url
    return env


PREPARE = {"codex": _codex, "claude-code": _claude}
LLM_KEY = {"codex": "AGORA_LLM_KEY", "claude-code": "ANTHROPIC_API_KEY"}
# These report usage several times in one model call, not once after each.
REPEATS_USAGE = {"claude-code"}
# Claude Code reads project settings from the workspace unless told not to.
SESSION_META: dict[str, dict[str, Any]] = {"claude-code": {"claudeCode": {"options": {"settingSources": ["user"]}}}}


async def start(module: Module, cfg: HostConfig, home: Path, cwd: str, stderr: Path) -> asyncio.subprocess.Process:
    how = cfg.harnesses.get(module.harness)
    if how is None:
        raise ValueError(f"this host has no harness {module.harness!r} (agora.yaml: harnesses)")
    if module.harness not in PREPARE:  # it would run without the module's instructions and skills
        raise ValueError(f"agora cannot set up the harness {module.harness!r}; it knows {', '.join(PREPARE)}")
    home.mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in PASSTHROUGH if k in os.environ}
    env["HOME"] = str(home)
    env.update(how.env)
    env.update(PREPARE[module.harness](module, home, cfg))
    if cfg.llm_key_env:
        if cfg.llm_key_env not in os.environ:
            raise ValueError(f"{cfg.llm_key_env} is not set (agora.yaml: llm.key_env)")
        env[LLM_KEY[module.harness]] = os.environ[cfg.llm_key_env]
    env.update(module.env)
    with open(stderr, "ab") as err:
        return await asyncio.create_subprocess_exec(
            *how.command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=err, limit=STREAM_LIMIT, start_new_session=True)


async def stop(proc: asyncio.subprocess.Process) -> None:
    """The harness and whatever it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            pass
