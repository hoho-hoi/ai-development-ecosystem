"""What a module's tools.py works with, and ready-made tools to list there.

A tool is a plain function. Its first argument is the Context; the others, with
their types, become the MCP tool's arguments, and its docstring the description.
`send` is no different from a module's own tools.
"""

from __future__ import annotations

from pathlib import Path

from .conversations import Conversations
from .module import Module
from .wire import Caller


class Context:
    """One call of a tool."""

    def __init__(self, conversations: Conversations, caller: Caller):
        self._c = conversations
        self.caller = caller

    @property
    def module(self) -> Module:
        return self._c.source.current()

    def start(self, body: str, workspace: str | Path | None = None, mcps: dict[str, str] | None = None) -> dict[str, str]:
        """Start a session. Its final output goes to the caller. `mcps` (name -> URL) are
        HTTP MCP servers for this session alone, besides the module's own."""
        return {"session": self._c.start(self.caller, body, str(workspace) if workspace else None, mcps)}

    def continue_(self, session: str, body: str) -> dict[str, str]:
        """Say something in a session that exists. Its answers still go to whoever started it."""
        return {"session": self._c.continue_(self.caller, session, body)}

    def fork(self, session: str, body: str) -> dict[str, str]:
        """Start a session that remembers what `session` does."""
        return {"session": self._c.fork(self.caller, session, body)}


def send(ctx: Context, body: str, session: str | None = None, workspace: str | None = None) -> dict[str, str]:
    """Send a message to this agent. Without `session` it starts a new session; with it, that
    session goes on. Returns the session at once. The answer is not in this result: end your turn,
    and it arrives as your next message. A question from the agent arrives the same way; answer it
    with send and its session.

    workspace: an absolute directory on the agent's machine to work in (new sessions only). By
    default the session gets an empty directory of its own."""
    if session is None:
        return ctx.start(body, workspace)
    if workspace:
        raise ValueError("workspace is only for a new session")
    return ctx.continue_(session, body)


def fork(ctx: Context, session: str, body: str) -> dict[str, str]:
    """Start a new session that remembers everything `session` does so far, with `body` as its
    next message. The original is not affected. The answer arrives as with send."""
    return ctx.fork(session, body)
