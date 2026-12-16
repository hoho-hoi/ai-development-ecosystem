"""A tiny ACP agent (stdlib only). It does what the message body says:

    CALL <server> <tool> <json>   call that MCP tool, then answer "called: <result>"
    SLEEP <seconds>               wait, then answer
    MEMORY                        answer with every body so far (kept in $HOME, so it survives load)
    NOTHING                       answer what Claude Code is told to write when it has nothing to say
    ENV                           answer with instructions, skills, cwd and MCP server names
    CRASH                         exit
    anything else                 answer "echo: <body>"
"""

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

MEMORY = Path.home() / "memory.json"
mcps = []


def out(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


def update(**u):
    out(method="session/update", params={"sessionId": "conv", "update": u})


def say(text):
    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})


def call(server, tool, args):
    s = next(m for m in mcps if m["name"] == server)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               **{h["name"]: h["value"] for h in s["headers"]}}
    req = urllib.request.Request(s["url"], method="POST", headers=headers, data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["result"]["content"][0]["text"]


def answer(body):
    if body.startswith("CALL "):
        _, server, tool, args = body.split(" ", 3)
        say("I will call it.")
        update(sessionUpdate="tool_call", toolCallId="t1", title=f"{server}.{tool}", status="in_progress",
               rawInput=json.loads(args))
        result = call(server, tool, json.loads(args))
        for piece in ("out", "put"):
            update(sessionUpdate="tool_call_update", toolCallId="t1", _meta={"terminal_output_delta": {"data": piece}})
        update(sessionUpdate="tool_call_update", toolCallId="t1", status="completed", rawOutput=result)
        return f"called: {result}"
    if body.startswith("SLEEP "):
        time.sleep(float(body.split()[1]))
    if body == "MEMORY":
        return MEMORY.read_text()
    if body == "NOTHING":
        return "<nothing/>"
    if body == "ENV":
        d = Path(os.environ["CODEX_HOME"])
        return json.dumps({"instructions": (d / "AGENTS.md").read_text(), "cwd": os.getcwd(),
                           "skills": sorted(p.name for p in (d / "skills").glob("*")), "mcps": [m["name"] for m in mcps]})
    if body == "CRASH":
        sys.exit(3)
    return f"echo: {body}"


for line in sys.stdin:
    f = json.loads(line)
    method, rid, p = f.get("method"), f.get("id"), f.get("params") or {}
    if method == "initialize":
        out(id=rid, result={"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "mcpCapabilities": {"http": True}}})
    elif method == "session/new":
        mcps = p["mcpServers"]
        MEMORY.write_text("[]")
        out(id=rid, result={"sessionId": "conv"})
    elif method == "session/load":
        mcps = p["mcpServers"]
        say("REPLAYED")
        out(id=rid, result={})
    elif method == "session/prompt":
        body = p["prompt"][0]["text"].split("\n\n", 1)[1]
        MEMORY.write_text(json.dumps(json.loads(MEMORY.read_text()) + [body]))
        say(answer(body))
        for _ in range(3 if "CLAUDE_CONFIG_DIR" in os.environ else 1):
            update(sessionUpdate="usage_update", used=10, size=100)
        out(id=rid, result={"stopReason": "end_turn", "usage": {"inputTokens": 5, "cachedReadTokens": 2, "outputTokens": 3}})
