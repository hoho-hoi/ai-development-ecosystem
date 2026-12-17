"""HTTP: every module of this host in one process, each with its MCP servers.

    /<module>/mcp       the tools its tools.py lists
    /<module>/dev/mcp   what the module is, and its history

With `improve` in agora.yaml also /<module>/improvement/mcp, where the improver reports.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import shutil
import typing
from collections.abc import AsyncIterator
from typing import Any, Callable
from urllib.parse import urlsplit

from mcp import types
from mcp.server.fastmcp.tools import Tool
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from .config import HostConfig
from .conversations import Conversations
from .dev import dev_tools
from .improve import Improvement
from .module import ModuleSource
from .tools import Context
from .wire import Caller


def _bind(fn: Callable[..., Any], ctx: Context) -> Callable[..., Any]:
    """The tool without its Context argument, as MCP callers see it."""
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn)
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in list(sig.parameters.values())[1:]]

    async def call(**kwargs: Any) -> Any:
        result = fn(ctx, **kwargs)
        return await result if inspect.isawaitable(result) else result

    call.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    call.__annotations__ = {p.name: p.annotation for p in params}
    return call


def _mcp_server(name: str, instructions: str, tools: Callable[[Caller], list[Tool]]) -> Server:
    """Tools are looked up on every request, so a newly deployed version shows at once."""
    server: Server = Server(name, instructions=instructions)

    def now() -> list[Tool]:
        return tools(Caller.from_headers(server.request_context.request.headers))  # type: ignore[union-attr]

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [types.Tool(name=t.name, description=t.description, inputSchema=t.parameters) for t in now()]

    @server.call_tool(validate_input=False)  # Tool.run validates
    async def call_tool(tool: str, arguments: dict[str, Any]) -> list[types.TextContent]:
        found = next((t for t in now() if t.name == tool), None)
        if found is None:
            raise ValueError(f"no tool {tool!r}")
        result = await found.run(arguments)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return [types.TextContent(type="text", text=text)]

    return server


class _Endpoint:
    """An ASGI app for an exact path (Route calls plain functions differently)."""

    def __init__(self, manager: StreamableHTTPSessionManager):
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.manager.handle_request(scope, receive, send)


def build_app(cfg: HostConfig) -> Starlette:
    security = TransportSecuritySettings(allowed_hosts=sorted(
        {urlsplit(cfg.url).netloc, f"{cfg.host}:{cfg.port}", f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}"}))
    routes: list[Route] = []
    managers: list[StreamableHTTPSessionManager] = []
    hosted: dict[str, Conversations] = {}
    improvements: list[Improvement] = []
    copies = cfg.state_dir / "modules"  # of the modules, as this process uses them
    shutil.rmtree(copies, ignore_errors=True)
    copies.mkdir(parents=True)

    def serve(path: str, server: Server) -> None:
        m = StreamableHTTPSessionManager(server, json_response=True, stateless=True, security_settings=security)
        managers.append(m)
        routes.append(Route(path, endpoint=_Endpoint(m)))

    def host(directory: Any) -> None:
        source = ModuleSource(directory, copies)
        c = Conversations(source, cfg)
        if c.name in hosted:
            raise ValueError(f"two modules are named {c.name!r}")
        hosted[c.name] = c

        def public(caller: Caller) -> list[Tool]:
            ctx = Context(c, caller)
            return [Tool.from_function(_bind(f, ctx), name=f.__name__, description=inspect.getdoc(f) or "")
                    for f in source.current().tools]

        def schema(f: Callable[..., Any]) -> dict[str, Any]:
            return Tool.from_function(_bind(f, None), name=f.__name__).parameters  # type: ignore[arg-type]

        dev = [Tool.from_function(f, description=inspect.getdoc(f)) for f in dev_tools(c, schema)]
        serve(f"/{c.name}/mcp", _mcp_server(c.name, source.current().description, public))
        serve(f"/{c.name}/dev/mcp", _mcp_server(f"{c.name}-dev", f"Sessions of the agent {c.name}.", lambda _: dev))
        if cfg.improve and cfg.improve.url != c.url:  # the improver itself is not improved
            base = f"{cfg.url}/{c.name}"
            i = Improvement(c.name, c.store, cfg.improve, f"{base}/improvement/mcp", f"{base}/dev/mcp")
            improvements.append(i)
            report = [Tool.from_function(i.send)]
            serve(f"/{c.name}/improvement/mcp", _mcp_server(f"{c.name}-improvement", "Takes the improver's reports.", lambda _: report))

    for directory in cfg.modules:
        host(directory)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            for m in managers:
                await stack.enter_async_context(m.run())
            for c in hosted.values():
                c.resume()
            for i in improvements:
                i.start()
            try:
                yield
            finally:
                for i in improvements:
                    await i.close()
                for c in hosted.values():
                    await c.close()

    return Starlette(routes=routes, lifespan=lifespan)
