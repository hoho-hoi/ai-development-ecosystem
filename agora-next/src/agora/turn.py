"""One turn, as the harness reports it: history entries, the final output, what it used."""

from __future__ import annotations

import time
from typing import Any

from .store import Store


class Turn:
    def __init__(self, store: Store, sid: str, number: int):
        self.store, self.sid, self.number = store, sid, number
        self.final = ""  # the text after the last tool call
        self._kind, self._buffer = "", ""
        self._calls: dict[str, tuple[int, dict[str, Any]]] = {}
        self._model_calls = 0
        self.repeats_usage = False  # whether usage also comes when the model wrote nothing new
        self._wrote = False
        self._started = time.monotonic()

    def update(self, u: dict[str, Any]) -> None:
        """An ACP session/update."""
        what = u.get("sessionUpdate")
        if what in ("agent_message_chunk", "agent_thought_chunk", "tool_call"):
            self._wrote = True
        if what in ("agent_message_chunk", "agent_thought_chunk"):
            kind = "text" if what == "agent_message_chunk" else "thought"
            text = (u.get("content") or {}).get("text") or ""
            if kind != self._kind:
                self.flush()
                self._kind = kind
            self._buffer += text
            if kind == "text":
                self.final += text
        elif what in ("tool_call", "tool_call_update"):
            self.flush()
            self.final = ""
            self._tool(u)
        elif what == "usage_update":  # comes after each model call
            if self._wrote or not self.repeats_usage:
                self._model_calls += 1
            self._wrote = False

    def _tool(self, u: dict[str, Any]) -> None:
        cid = u.get("toolCallId") or ""
        entry, data = self._calls.get(cid) or (self.store.record(self.sid, self.number, "tool", ""), {})
        data = {**data, **{k: v for k, v in u.items() if k not in ("sessionUpdate", "_meta") and v is not None}}
        if more := ((u.get("_meta") or {}).get("terminal_output_delta") or {}).get("data"):
            data["output"] = data.get("output", "") + more  # a command's output comes in pieces
        self._calls[cid] = (entry, data)
        title = data.get("title") or data.get("kind") or "tool"
        self.store.rewrite(entry, f"{title} [{data.get('status') or 'pending'}]", data)

    def flush(self) -> None:
        if self._buffer:
            self.store.record(self.sid, self.number, self._kind, self._buffer)
        self._kind, self._buffer = "", ""

    def end(self, usage: dict[str, int]) -> None:
        """usage: the turn's tokens, as ACP's prompt result has them."""
        self.flush()
        cached = usage.get("cachedReadTokens") or 0
        self.store.db.execute(
            "UPDATE sessions SET model_calls = model_calls + ?, input_tokens = input_tokens + ?, "
            "cached_tokens = cached_tokens + ?, output_tokens = output_tokens + ?, work_seconds = work_seconds + ? WHERE id = ?",
            (self._model_calls, (usage.get("inputTokens") or 0) + cached, cached, usage.get("outputTokens") or 0,
             time.monotonic() - self._started, self.sid))
