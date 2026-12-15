"""How wrappers talk to each other: an MCP tool call, with headers that say who calls.

The calling wrapper adds the headers; its LLM never sees them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

URL, SESSION, NAME, IMPROVE = "Agora-Url", "Agora-Session", "Agora-Name", "Agora-Improve"


@dataclass(frozen=True)
class Caller:
    """Who calls, and so where an answer goes: `send` with `session` on the MCP at `url`."""

    url: str = ""
    session: str = ""
    name: str = ""
    improve: bool = True  # whether the improver may look at what comes of this call

    @classmethod
    def from_headers(cls, h: Mapping[str, str]) -> Caller:
        return cls(h.get(URL, ""), h.get(SESSION, ""), h.get(NAME, ""), h.get(IMPROVE, "") != "off")

    def headers(self) -> dict[str, str]:
        return {URL: self.url, SESSION: self.session, NAME: self.name, **({} if self.improve else {IMPROVE: "off"})}


@asynccontextmanager
async def connect(url: str, headers: dict[str, str]) -> AsyncIterator[ClientSession]:
    async with create_mcp_http_client(headers=headers) as http, streamable_http_client(url, http_client=http) as (r, w, _):
        async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=60)) as client:
            await client.initialize()
            yield client


async def call(url: str, caller: Caller, tool: str, **args: Any) -> None:
    """Call a tool whose result does not matter. Raises RuntimeError when it did not work."""
    try:
        async with connect(url, caller.headers()) as client:
            result = await client.call_tool(tool, args)
    except Exception as e:
        while isinstance(e, BaseExceptionGroup):
            e = e.exceptions[0]
        raise RuntimeError(str(e) or repr(e)) from e
    if result.isError:
        raise RuntimeError("; ".join(getattr(c, "text", "") for c in result.content))
