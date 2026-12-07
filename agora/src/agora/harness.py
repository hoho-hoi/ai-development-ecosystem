"""Per-harness configuration for a session.

Each session gets its own harness config directory, built from the module
alone, so nothing from the host's ~/.claude, ~/.codex or the project leaks in.
`host_dir` is where the files are written on the host; `runtime_dir` is the
path the same directory has inside the session (container or local run).
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from .modules import ResolvedModule
from .spec import Spec

# Codex code mode: how long a running cell runs before it goes back to the model
CODEX_EXEC_YIELD_MS = 600_000  # receive waits at most 600 s
# Codex picks short yields itself and then polls; each poll is a model request
# carrying the whole conversation. Told to every Codex session with instructions.
CODEX_WAITING = """

## Waiting (Codex code mode)

Every time a running cell hands control back to you is one more model request that
carries this whole conversation. So when you wait for something slow (a reply with
`receive`, a long command), wait in one long stretch instead of polling: start the cell
with `// @exec: {"yield_time_ms": 600000}`, give `receive` its longest `wait` (600),
and if you still have to call `wait`, pass `"yield_time_ms": 600000`. A cell returns as
soon as its result is in, so a long yield costs nothing when the result comes quickly.
"""


def _copy_skills(skill_dirs: list[Path], dest: Path) -> list[str]:
    names = []
    for src in skill_dirs:
        if not (src / "SKILL.md").is_file():
            raise ValueError(f"bundled skill {src} has no SKILL.md")
        # Keep symlinks as links: following them could copy host files into the session.
        shutil.copytree(src, dest / src.name, symlinks=True)
        names.append(src.name)
    return names


BRIDGE_SERVER = "agora"  # MCP server name of the place in every session
OPENCODE_AGENT = "agora"  # the one agent of an OpenCode session


def prepare_harness_config(
    spec: Spec,
    host_dir: Path,
    runtime_dir: str,
    instructions: str | None,
    skill_dirs: list[Path],
    llm_url: str | None = None,
    contained: bool = False,
) -> dict[str, str]:
    """Write the harness config under host_dir and return the env vars that
    point the harness at it. `instructions` and `skill_dirs` come from the
    module; `llm_url` is the LLM gateway when the session reaches its model
    through it; `contained` says the runner already isolates the session (a
    container), so a harness's own sandbox is not needed."""
    rt = spec.runtime
    env: dict[str, str] = {"AGORA_MODEL": rt.model}

    if rt.harness == "claude-code":
        d = host_dir / "claude"
        (d / "skills").mkdir(parents=True)
        if instructions is not None:
            (d / "CLAUDE.md").write_text(instructions, encoding="utf-8")
        _copy_skills(skill_dirs, d / "skills")
        settings: dict[str, object] = {}
        perms: dict[str, list[str]] = {}
        # The agora tools the module gets are allowed outright: they are how
        # the agent talks, so turning built-in tools off must not block them.
        allow = list(rt.permissions.allowed_tools) + [f"mcp__{BRIDGE_SERVER}__{t}" for t in rt.broker_tools]
        if allow:
            perms["allow"] = allow
        if rt.permissions.denied_tools:
            perms["deny"] = rt.permissions.denied_tools
        if perms:
            settings["permissions"] = perms
        (d / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
        env.update(
            {
                "CLAUDE_CONFIG_DIR": f"{runtime_dir}/claude",
                "ANTHROPIC_MODEL": rt.model,
                "DISABLE_AUTOUPDATER": "1",
            }
        )
    elif rt.harness == "codex":
        d = host_dir / "codex"
        (d / "skills").mkdir(parents=True)
        lines = [
            f"model = {json.dumps(rt.model)}",
            # Credentials live in $CODEX_HOME/auth.json, never an OS keyring.
            'cli_auth_credentials_store = "file"',
        ]
        if rt.permissions.mode == "deny":
            lines.append('web_search = "disabled"')
        if rt.effort:
            lines.append(f"model_reasoning_effort = {json.dumps(rt.effort)}")
        if llm_url:
            # The model through the gateway (Responses API), with this session's
            # key; the key stays out of the shell tool's environment.
            lines += [
                'model_provider = "agora"',
                "",
                "[model_providers.agora]",
                'name = "agora LLM gateway"',
                f"base_url = {json.dumps(llm_url.rstrip('/') + '/v1')}",
                'env_key = "AGORA_LLM_KEY"',
                'wire_api = "responses"',
                "",
                "[shell_environment_policy]",
                'exclude = ["AGORA_LLM_KEY", "AGORA_LLM_URL"]',
            ]
        if instructions is not None:
            (d / "AGENTS.md").write_text(instructions.rstrip() + "\n" + CODEX_WAITING, encoding="utf-8")  # $CODEX_HOME/AGENTS.md
        # No AGENTS.md from the workspace (project docs); the module's own,
        # above, is read from CODEX_HOME and is not a project doc.
        tables = lines.index("[model_providers.agora]") - 1 if "[model_providers.agora]" in lines else len(lines)
        lines.insert(tables, "project_doc_max_bytes = 0")
        # Code mode hands a running cell back to the model after a short yield, and
        # every wait for it is a model request carrying the whole context. A cell
        # waiting on agora (receive, up to 600 s) or a long command yields only then.
        lines += ["", "[features.code_mode]", f"default_exec_yield_time_ms = {CODEX_EXEC_YIELD_MS}"]
        _copy_skills(skill_dirs, d / "skills")
        (d / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        env["CODEX_HOME"] = f"{runtime_dir}/codex"
        # codex-acp: no browser login offered; approvals go to the broker
        # (read-only without built-in tools, workspace writes otherwise), not to
        # Codex's own auto reviewer.
        env["NO_BROWSER"] = "1"
        # In agora's container Codex's own sandbox cannot start (bubblewrap makes no
        # namespaces there) and the container already bounds what it reaches: full
        # access inside it. Run directly on a machine (local runner), Codex sandboxes.
        if rt.permissions.mode == "deny":
            env["INITIAL_AGENT_MODE"] = "read-only"
        else:
            env["INITIAL_AGENT_MODE"] = "agent-full-access" if contained else "workspace-write"
    elif rt.harness == "opencode":
        # OpenCode V2 (`opencode acp`). The whole config comes from the module:
        # one agent built from the module's instructions, the module's skills,
        # and private XDG dirs so no host or project config, auth or session
        # store is read. Tool permissions are asked over ACP and answered by
        # the broker from runtime.permissions, as for the other harnesses.
        d = host_dir / "opencode"
        (d / "skills").mkdir(parents=True)
        _copy_skills(skill_dirs, d / "skills")
        root = f"{runtime_dir}/opencode"
        agent: dict[str, object] = {"mode": "all", "model": rt.model}
        if instructions is not None:
            agent["system"] = instructions
        config = {
            "$schema": "https://opencode.ai/config.json",
            "model": rt.model,
            "default_agent": OPENCODE_AGENT,
            "agents": {OPENCODE_AGENT: agent},
            "skills": [f"{root}/skills"],
            "share": "disabled",
            "update": "disable",
            "compaction": {"auto": False},
        }
        (d / "opencode.json").write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
        env.update(
            {
                "OPENCODE_CONFIG": f"{root}/opencode.json",
                "OPENCODE_CONFIG_DIR": root,
                "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
                "OPENCODE_CONFIG_PROJECT_DISABLE": "true",
                "OPENCODE_DISABLE_CLAUDE_CODE": "true",
                "OPENCODE_DISABLE_AUTOUPDATE": "true",
                "XDG_CONFIG_HOME": f"{root}/xdg/config",
                "XDG_DATA_HOME": f"{root}/xdg/data",
                "XDG_STATE_HOME": f"{root}/xdg/state",
                "XDG_CACHE_HOME": f"{root}/xdg/cache",
            }
        )
    elif rt.harness == "pi":
        # agora-pi (images/pi/agora-pi.mjs) builds each conversation with pi's
        # SDK from these files and variables alone; it reads no pi settings,
        # skills or instruction files of its own. MCP servers come over ACP.
        d = host_dir / "pi"
        (d / "skills").mkdir(parents=True)
        _copy_skills(skill_dirs, d / "skills")
        root = f"{runtime_dir}/pi"
        if instructions is not None:
            (d / "AGENTS.md").write_text(instructions, encoding="utf-8")
            env["AGORA_INSTRUCTIONS_FILE"] = f"{root}/AGENTS.md"
        env.update(
            {
                "AGORA_PI_MODEL": harness_model_id(spec),
                "AGORA_SKILLS_DIR": f"{root}/skills",
                "AGORA_PI_SESSIONS_DIR": f"{root}/sessions",  # kept with the body, for resuming
                "AGORA_BUILTIN_TOOLS": "1" if rt.builtin_tools else "0",
                "PI_OFFLINE": "1",
                "PI_SKIP_VERSION_CHECK": "1",
                "PI_TELEMETRY": "0",
            }
        )
    else:
        # gemini / custom: files are staged, wiring them in is up to the image.
        d = host_dir / rt.harness
        (d / "skills").mkdir(parents=True)
        if instructions is not None:
            (d / "INSTRUCTIONS.md").write_text(instructions, encoding="utf-8")
            env["AGORA_INSTRUCTIONS_FILE"] = f"{runtime_dir}/{rt.harness}/INSTRUCTIONS.md"
        _copy_skills(skill_dirs, d / "skills")
        env["AGORA_SKILLS_DIR"] = f"{runtime_dir}/{rt.harness}/skills"

    env.update(rt.env)
    return env


def _pi_model(model: str) -> tuple[str, str]:
    """A module names a model as `claude-haiku-5-5` (or `provider/id`); pi
    names it `provider/id`."""
    if "/" in model:
        provider, _, model_id = model.partition("/")
        return provider, model_id
    return "anthropic", model


def session_meta(spec: Spec) -> dict[str, object] | None:
    """The harness's own options for ACP session/new and session/load, so it
    reads no project-level instructions or settings from the workspace.

    Claude Code (claude-agent-acp) reads user, project and local settings by
    default; "user" alone is CLAUDE_CONFIG_DIR, which agora writes from the
    module. The workspace's CLAUDE.md, .claude and .mcp.json are not read.
    Codex and OpenCode are configured through their files and environment
    (prepare_harness_config); agora-pi reads only what it is given."""
    if spec.runtime.harness == "claude-code":
        return {"claudeCode": {"options": {"settingSources": ["user"]}}}
    return None


def harness_model_id(spec: Spec) -> str:
    """The module's model as the harness reports it over ACP."""
    if spec.runtime.harness == "pi":
        return "/".join(_pi_model(spec.runtime.model))
    return spec.runtime.model


@dataclass
class Definition:
    """What the agent is: its module's instructions, skills and files."""

    instructions: str | None
    skill_dirs: list[Path]
    manifest: dict | None = None  # the module's source, plugin.json and file hashes
    module: ResolvedModule | None = None


def resolve_definition(spec: Spec) -> Definition:
    mod = spec.module
    return Definition(mod.instructions_text(), mod.skill_dirs(), mod.manifest(), mod)


# Files in a harness dir that hold credentials: never collected into history.
CREDENTIAL_FILES = {"codex": ("auth.json",)}


def harness_record_dir(spec: Spec) -> str:
    """Subdirectory (under the session's agora dir) that holds the harness's own
    session records, collected into history when the session ends."""
    return {"claude-code": "claude", "codex": "codex", "opencode": "opencode"}.get(
        spec.runtime.harness, spec.runtime.harness
    )
