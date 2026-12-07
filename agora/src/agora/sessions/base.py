"""What the parts of the session manager share: errors, the Session record, constants."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from ..acp_client import AcpClient
from ..identity import Key
from ..identity import split_address
from ..spec import Spec
from ..runner import RunHandle

log = logging.getLogger("agora.sessions")

LIVE = {"preparing", "starting", "idle", "busy", "asleep", "active"}
# Seconds to wait before handing a message to another place again.
REMOTE_RETRY_DELAYS = (0.5, 2.0)
SESSION_ID_RE = re.compile(r"^(s-[0-9a-f]{16}|operator)$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class BrokerError(Exception):
    status = 400


class NotFound(BrokerError):
    status = 404


class Forbidden(BrokerError):
    status = 403


class Unreachable(BrokerError):
    status = 502


def _rand(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(8)}"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Session:
    id: str
    name: str
    kind: str  # managed | external | operator | remote (a caller from another place)
    harness: str | None
    state: str
    depth: int
    token: str
    created_at: str
    parent_id: str | None = None  # address of whoever made it
    spec: Spec | None = None
    ended_at: str | None = None
    end_reason: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    key: Key | None = None
    # managed runtime
    handle: RunHandle | None = None
    acp: AcpClient | None = None
    acp_session_id: str | None = None
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    llm_key: str | None = None  # this session's virtual key at the LLM gateway
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    finalized: asyncio.Event = field(default_factory=asyncio.Event)
    body_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # sleep and wake one at a time
    last_text: str | None = None  # what the agent wrote in its last turn (delivered to no one)
    turns: int = 0
    cost_usd: float | None = None  # from the LLM gateway (refresh_cost)
    busy_seconds: float = 0.0  # time spent in turns (busy), not waiting
    busy_since: float | None = None
    tools: frozenset[str] | None = None  # tools this person may call; None = all
    # set whenever a message is put in this mailbox, and whenever someone this
    # person is waiting on (receive from=) goes quiet
    mail: asyncio.Event = field(default_factory=asyncio.Event)
    watching: dict[str, int] = field(default_factory=dict)  # session id -> pending receive(from=) calls

    @property
    def live(self) -> bool:
        return self.state in LIVE

    def row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "harness": self.harness,
            "module_id": self.spec.id if self.spec else None,
            "module_version": self.spec.version if self.spec else None,
            "state": self.state,
            "parent_id": self.parent_id,
            "depth": self.depth,
            "token_hash": token_hash(self.token),
            "created_at": self.created_at,
            "ended_at": self.ended_at,
            "end_reason": self.end_reason,
            "meta": {**self.meta, "public_key": self.key.public_hex if self.key else None},
            "cost_usd": self.cost_usd,
            "busy_seconds": round(self.busy_seconds, 1),
        }


def format_injection(msg: dict[str, Any]) -> str:
    """The exact text a managed person receives for a message: a short header
    (who sent it, the ids needed to reply), a blank line, the body."""
    addr = msg["from_id"]
    ref, _ = split_address(addr)
    name = msg.get("from_name")
    who = f"{name} ({addr})" if name and name != ref else addr
    lines = [f"from: {who}", f"message_id: {msg['id']}", f"thread_id: {msg['thread_id']}"]
    if msg["reply_to"]:
        lines.append(f"in_reply_to: {msg['reply_to']}")
    return "\n".join(lines) + "\n\n" + msg["body"]


def public_message(row: dict[str, Any]) -> dict[str, Any]:
    """A message as receive returns it."""
    return {
        "message_id": row["id"],
        "from": row["from_id"],
        "from_name": row.get("from_name"),
        "thread_id": row["thread_id"],
        "reply_to": row["reply_to"],
        "body": row["body"],
        "sent_at": row["ts"],
    }
