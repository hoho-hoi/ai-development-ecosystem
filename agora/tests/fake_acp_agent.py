#!/usr/bin/env python3
"""A tiny ACP agent for tests (stdlib only).

It behaves like an agent that answers with `send`: for every prompt it works
out a reply and sends it through agora's MCP server (the "agora" HTTP server
it was given) as send(reply_to=<message_id>, body=<reply>). It also writes the
reply as its final text, which the broker records and delivers to no one.
Without that server it can only write the final text.

The reply is "echo: <body>", except for these bodies:
    echo: …            (another agent's echo) noted as "heard: …" and not answered,
                       so two fake agents do not echo each other forever
    SLEEP <s>          wait s seconds, then reply
    DELAY <s> <body>   wait s seconds, then handle <body>
    PERMISSION <kind>  ask session/request_permission for a tool of that kind,
                       reply with the outcome as JSON
    ENV                reply with JSON describing the environment it runs in
    MCP                reply with the mcpServers it was given
    MODEL              reply with the model selected for the session (FAKE_MODELS / FAKE_CURRENT)
    RAW                reply with the exact prompt text
    SESSION            reply with the ACP session id and prompt count
    INSTRUCTIONS       reply with the instruction/skill/settings files it sees
    BRIDGE <tool> <json>
                       call that agora tool, reply with the tool result;
                       "$MSG" in the JSON becomes the current message id
    CODEX_AUTH         reply with what the session's Codex login looks like
    REMEMBER <text>    keep text in this conversation's memory
    MEMORY             reply with this conversation's memory (restored by session/load)
    WRITE <path> <text>
                       write a file in the workspace
    READ <path>        reply with a workspace file's content (null if missing)
    FINAL_ONLY         write a final answer (agora sends it to the caller), send nothing
    SILENT             write nothing and send nothing
    CRASH              exit with code 3
Every prompt is appended to a transcript under $CLAUDE_CONFIG_DIR (or
$CODEX_HOME), standing in for the harness's own session records; session/load
rebuilds a conversation's memory from it (loadSession is advertised unless
FAKE_NO_LOAD=1).
"""

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

state = {"mcp": None, "next_id": 1000, "sessions": 0, "prompts": {}, "closed": [], "bridge": None, "rpc": 10,
         "memory": {}, "loaded": []}


def write(frame):
    sys.stdout.write(json.dumps(frame) + "\n")
    sys.stdout.flush()


def read_frame():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def transcript_file():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CODEX_HOME")
    return Path(base) / "projects" / "transcript.jsonl" if base else None


def transcript(entry):
    f = transcript_file()
    if f is None:
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def load_session(rid, params):
    """Resume a conversation from the transcript: replay it, restore its memory."""
    sid = params.get("sessionId")
    f = transcript_file()
    entries = [json.loads(line) for line in f.read_text().splitlines()] if f and f.is_file() else []
    mine = [e for e in entries if e.get("session") == sid]
    if not mine:
        write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": f"session {sid} not found"}})
        return
    state["mcp"] = params.get("mcpServers")
    state["memory"][sid] = [e["remember"] for e in mine if "remember" in e]
    state["loaded"].append(sid)
    for e in mine:
        if "prompt" in e:
            write({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": e["prompt"]}}}})
    write({"jsonrpc": "2.0", "id": rid, "result": {}})


def model_options():
    values = os.environ["FAKE_MODELS"].split(",")
    current = state.get("model") or os.environ.get("FAKE_CURRENT", values[0])
    return [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": current,
             "options": [{"value": v, "name": v} for v in values]}]


def parse(text):
    """Header lines up to the first blank line, then the body."""
    head, _, body = text.partition("\n\n")
    meta = {}
    for line in head.split("\n"):
        k, sep, v = line.partition(": ")
        if sep:
            meta[k] = v
    return meta, body


def chunk(sid, text):
    write(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}},
        }
    )


def ask_permission(session_id, kind):
    rid = state["next_id"]
    state["next_id"] += 1
    write(
        {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "call_1", "title": f"do {kind}", "kind": kind},
                "options": [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        }
    )
    while True:
        f = read_frame()
        if f.get("id") == rid and "method" not in f:
            return f.get("result")


def agora():
    """agora's MCP server (Streamable HTTP), as the harness was given it."""
    servers = [s for s in (state["mcp"] or []) if s.get("name") == "agora"]
    return servers[0] if servers else None


def rpc(frame):
    srv = agora()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    headers.update({h["name"]: h["value"] for h in srv.get("headers", [])})
    req = urllib.request.Request(srv["url"], data=json.dumps(frame).encode(), headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=900) as r:
        body = r.read()
    return json.loads(body) if body else None


def call_tool(tool, args):
    if agora() is None:
        return {"error": "no agora server"}
    if not state["bridge"]:
        rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake", "version": "0"}}})
        state["bridge"] = True
    state["rpc"] += 1
    res = rpc({"jsonrpc": "2.0", "id": state["rpc"], "method": "tools/call", "params": {"name": tool, "arguments": args}})
    return res.get("result") if "result" in res else {"rpc_error": res.get("error")}


def handle_prompt(rid, params):
    sid = params["sessionId"]
    text = params["prompt"][0]["text"]
    state["prompts"][sid] = state["prompts"].get(sid, 0) + 1
    meta, body = parse(text)
    transcript({"session": sid, "prompt": text})
    while body.startswith("DELAY "):
        _, secs, body = body.split(" ", 2)
        time.sleep(float(secs))
    send_reply = True
    if body.startswith("SLEEP "):
        time.sleep(float(body.split()[1]))
        reply = "echo: " + body
    elif body.startswith("PERMISSION "):
        reply = json.dumps(ask_permission(sid, body.split()[1]))
    elif body == "ENV":
        reply = json.dumps(
            {
                "home": os.environ.get("HOME"),
                "uid": os.getuid(),
                "cwd": os.getcwd(),
                "files": sorted(str(p.relative_to(os.getcwd())) for p in Path.cwd().rglob("*") if ".git" not in p.parts),
                "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                "anthropic_base_url": os.environ.get("ANTHROPIC_BASE_URL"),
                "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY"),
                "no_proxy": os.environ.get("NO_PROXY"),
                "config_files": sorted(
                    str(p.relative_to(os.environ["CLAUDE_CONFIG_DIR"]))
                    for p in Path(os.environ.get("CLAUDE_CONFIG_DIR", "/nonexistent")).rglob("*")
                ),
                "model": os.environ.get("ANTHROPIC_MODEL"),
                "secret": os.environ.get("AGORA_TEST_SECRET"),
                "leaked_host_var": os.environ.get("AGORA_TEST_HOST_ONLY"),
            }
        )
    elif body == "RAW":
        reply = json.dumps({"prompt": text})
    elif body == "SESSION":
        reply = json.dumps({"session": sid, "prompts_in_session": state["prompts"].get(sid, 0), "closed": state["closed"]})
    elif body == "INSTRUCTIONS":
        base = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CODEX_HOME") or ""
        found = {}
        for name in ("CLAUDE.md", "AGENTS.md"):
            f = Path(base) / name
            if f.is_file():
                found[name] = f.read_text()
        found["skills"] = sorted(p.name for p in (Path(base) / "skills").glob("*")) if base else []
        settings = Path(base) / "settings.json"
        found["settings"] = json.loads(settings.read_text()) if settings.is_file() else None
        reply = json.dumps(found)
    elif body == "MCP":
        reply = json.dumps(state["mcp"])
    elif body.startswith("BRIDGE "):
        _, tool, raw = body.split(" ", 2)
        reply = json.dumps(call_tool(tool, json.loads(raw.replace("$MSG", meta.get("message_id", "")))))
    elif body == "CODEX_AUTH":
        home = Path(os.environ.get("CODEX_HOME", "/nonexistent"))
        auth = json.loads((home / "auth.json").read_text()) if (home / "auth.json").is_file() else None
        reply = json.dumps({
            "auth_file": auth is not None,
            "refresh_token": (auth or {}).get("tokens", {}).get("refresh_token"),
            "has_access_token": bool((auth or {}).get("tokens", {}).get("access_token")),
            "config": (home / "config.toml").read_text() if (home / "config.toml").is_file() else None,
            "env": {k: os.environ.get(k) for k in ("NO_BROWSER", "INITIAL_AGENT_MODE")},
        })
    elif body.startswith("REMEMBER "):
        item = body[len("REMEMBER "):]
        state["memory"].setdefault(sid, []).append(item)
        transcript({"session": sid, "remember": item})
        reply = "remembered: " + item
    elif body == "MODEL":
        reply = json.dumps(state.get("model") or os.environ.get("FAKE_CURRENT"))
    elif body == "MEMORY":
        reply = json.dumps({"session": sid, "memory": state["memory"].get(sid, []), "loaded": state["loaded"]})
    elif body.startswith("WRITE "):
        _, rel, content = body.split(" ", 2)
        (Path.cwd() / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path.cwd() / rel).write_text(content)
        reply = "wrote " + rel
    elif body.startswith("READ "):
        f = Path.cwd() / body.split(" ", 1)[1]
        reply = json.dumps(f.read_text() if f.is_file() else None)
    elif body.startswith("echo: "):
        reply, send_reply = "heard: " + body, False
    elif body.startswith("heard: "):  # a final answer coming back up: answer nothing
        reply, send_reply = "", False
    elif body == "FINAL_ONLY":
        reply, send_reply = "this final text goes to the caller", False
    elif body == "SILENT":
        reply, send_reply = "", False
    elif body == "CRASH":
        sys.exit(3)
    else:
        reply = "echo: " + body
    sent = None
    if send_reply and meta.get("message_id"):
        sent = call_tool("send", {"reply_to": meta["message_id"], "body": reply})
    if isinstance(sent, dict) and not sent.get("error") and not sent.get("rpc_error") and not sent.get("isError"):
        reply_final = ""  # sent already: the final answer stays empty, as the instructions ask
    else:
        reply_final = reply  # nothing could be sent: the final answer carries it
    if reply_final:
        for part in (reply_final[: len(reply_final) // 2], reply_final[len(reply_final) // 2 :]):
            chunk(sid, part)
    transcript({"session": sid, "reply": reply})
    write({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})


def main():
    while True:
        f = read_frame()
        method, rid, params = f.get("method"), f.get("id"), f.get("params") or {}
        if method == "initialize":
            write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"loadSession": os.environ.get("FAKE_NO_LOAD") != "1",
                                              "sessionCapabilities": {"close": {}},
                                              "mcpCapabilities": {"http": True}},
                        "agentInfo": {"name": "fake-agent", "version": "0"},
                        "authMethods": [],
                    },
                }
            )
        elif method == "session/new":
            state["mcp"] = params.get("mcpServers")
            state["sessions"] += 1
            result = {"sessionId": f"fake-session-{state['sessions']}"}
            if os.environ.get("FAKE_MODELS"):  # report a model choice, like real adapters
                result["configOptions"] = model_options()
            write({"jsonrpc": "2.0", "id": rid, "result": result})
        elif method == "session/set_config_option":
            if params.get("configId") == "model":
                state["model"] = params.get("value")
            write({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": model_options()}})
        elif method == "session/load":
            load_session(rid, params)
        elif method == "session/close":
            state["closed"].append(params.get("sessionId"))
            write({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/prompt":
            handle_prompt(rid, params)
        elif method == "session/cancel":
            pass
        elif rid is not None:
            write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not found"}})


if __name__ == "__main__":
    main()
