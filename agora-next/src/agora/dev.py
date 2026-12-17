"""The development MCP: what a viewer and an improver need to look at a module and its sessions.

Only what is not in the module's files: what runs (info), how it is reached and what it reaches
as loaded (get_interface), and what it did (list_sessions, get_session, search_sessions). The
files themselves (instructions, skills, requirements, design, evaluations) are read from the
repository at the commit `info` gives.
"""

from __future__ import annotations

import inspect
import json
import platform
from datetime import datetime
from typing import Any, Callable

from .conversations import Conversations

HEAD = 200  # characters of a request or an output in a list


def _time(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _head(text: str) -> str:
    return text if len(text) <= HEAD else text[:HEAD] + "…"


# the messages its origin sent it (others may have, and what it started answers)
_SESSIONS = """SELECT *, (SELECT count(*) FROM entries e WHERE e.session = s.id AND e.kind = 'message'
  AND json_extract(e.data, '$.from_session') = s.origin_session) AS requests FROM sessions s"""


def _summary(s: dict[str, Any]) -> dict[str, Any]:
    return {"session": s["id"], "state": s["state"], "started": _time(s["created"]), "updated": _time(s["updated"]),
            "origin": s["origin_name"], "origin_session": s["origin_session"], "requests": s["requests"], "turns": s["turns"],
            "first_request": _head(s["first_request"]), "last_output": _head(s["last_output"]),
            "improved": bool(s["improve"]) and s["improved_turns"] >= s["turns"] > 0,
            "workspace": s["workspace"], "forked_from": s["forked_from"], "version": s["version"], "model": s["model"],
            "work_seconds": round(s["work_seconds"], 1), "model_calls": s["model_calls"], "input_tokens": s["input_tokens"],
            "cached_tokens": s["cached_tokens"], "output_tokens": s["output_tokens"]}


def dev_tools(c: Conversations, schema: Callable[[Callable[..., Any]], dict[str, Any]]) -> list[Callable[..., Any]]:
    """`schema` gives a published tool's input schema."""

    def info() -> dict[str, Any]:
        """What runs: this module, its version, where it runs, and where its files are: repository
        (url, branch, path: the module's folder) at commit (the version), as CD placed them. The
        names of its tools, skills and agents only: get_interface has the tools and agents."""
        m = c.source.current()
        return {"name": m.name, "description": m.description, "machine": platform.node(), "url": c.url,
                "version": m.version, "repository": {**m.repository, "commit": m.version} if m.repository else None, "harness": m.harness, "model": m.model, "effort": m.effort,
                "load_error": c.source.error, "tools": [t.__name__ for t in m.tools],
                "skills": [s.name for s in m.skills], "agents": sorted(m.agents)}

    def get_interface() -> dict[str, Any]:
        """How others reach this module and what it reaches. tools: what its public MCP publishes
        (/<module>/mcp), with each one's input schema. agents: the other agents it may ask (name,
        URL of their public MCP). mcps: other MCP servers its sessions have (name, URL or command)."""
        m = c.source.current()
        return {"url": c.url,
                "tools": [{"name": t.__name__, "description": inspect.getdoc(t) or "", "input_schema": schema(t)} for t in m.tools],
                "agents": [{"name": n, "url": u} for n, u in sorted(m.agents.items())],
                "mcps": [{"name": x["name"], **({"url": x["url"]} if "url" in x else {"command": [x["command"], *x["args"]]})}
                         for x in m.mcps]}

    def list_sessions(state: str | None = None, origin: str | None = None, since: str | None = None,
                      until: str | None = None, version: str | None = None, origin_sessions: list[str] | None = None,
                      improved: bool | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Sessions, the last updated first.

        state: idle or working. origin: the name of whoever started it. since / until: ISO 8601,
        compared with the last update. version: the module version it last ran with. origin_sessions:
        started from one of these. improved: whether the improver has seen all its turns."""
        where, args = ["1 = 1"], []
        for column, value in (("state", state), ("origin_name", origin), ("version", version)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        if origin_sessions is not None:
            where.append(f"origin_session IN ({', '.join('?' * len(origin_sessions))})")
            args += origin_sessions
        if improved is not None:
            where.append(f"(improve = 1 AND turns > 0 AND improved_turns >= turns) = {int(improved)}")
        for op, value in ((">=", since), ("<=", until)):
            if value is not None:
                where.append(f"updated {op} ?")
                args.append(datetime.fromisoformat(value).timestamp())
        cond = " AND ".join(where)
        total = c.store.rows(f"SELECT count(*) AS n FROM sessions WHERE {cond}", *args)[0]["n"]
        rows = c.store.rows(f"{_SESSIONS} WHERE {cond} ORDER BY updated DESC LIMIT ? OFFSET ?",
                            *args, limit, offset)
        return {"total": total, "sessions": [_summary(s) for s in rows]}

    def get_session(session: str, from_turn: int = 1, to_turn: int | None = None, details: bool = False,
                    ) -> dict[str, Any]:
        """A session, turn by turn. Tool calls are one line each; details=true adds their inputs
        and results. Read a long session in parts with from_turn and to_turn."""
        c.store.session(session)  # raises when there is none
        s = c.store.one(f"{_SESSIONS} WHERE id = ?", session)
        assert s
        rows = c.store.rows("SELECT * FROM entries WHERE session = ? AND turn BETWEEN ? AND ? ORDER BY id",
                            session, from_turn, s["turns"] if to_turn is None else to_turn)
        entries = []
        for r in rows:
            e = {"turn": r["turn"], "time": _time(r["ts"]), "kind": r["kind"], "text": r["text"]}
            if r["data"] and (details or r["kind"] == "message"):
                e["data"] = json.loads(r["data"])
            entries.append(e)
        return {**_summary(s), "entries": entries}

    def search_sessions(query: str, limit: int = 20) -> dict[str, Any]:
        """Find text in what was said and done in all sessions, newest first."""
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = c.store.rows("SELECT * FROM entries WHERE text LIKE ? ESCAPE '\\' OR "
                            "(kind = 'tool' AND data LIKE ? ESCAPE '\\') ORDER BY id DESC LIMIT ?", like, like, limit)
        hits = []
        for r in rows:
            text = r["text"] if query.lower() in r["text"].lower() else r["data"] or ""
            at = max(text.lower().find(query.lower()), 0)
            hits.append({"session": r["session"], "turn": r["turn"], "kind": r["kind"], "time": _time(r["ts"]),
                         "text": text[max(at - 100, 0): at + len(query) + 100]})
        return {"hits": hits}

    return [info, get_interface, list_sessions, get_session, search_sessions]
