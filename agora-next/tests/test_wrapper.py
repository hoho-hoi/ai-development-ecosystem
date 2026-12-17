"""The wrapper end to end, over real HTTP, with a fake harness."""

import asyncio
import contextlib
import json
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import uvicorn

from agora import delivery, wire
from agora.config import HarnessCommand, HostConfig, ImproveConfig, expand
from agora.server import build_app

FAKE = Path(__file__).with_name("fake_harness.py")
delivery.WAITS = (0.1, 0.3, 1)

TOOLS = '''
import json

from agora.tools import send, fork

def review(ctx, pr: int):
    """Review a PR."""
    return ctx.start(f"please review {pr}")

def status(ctx) -> str:
    """No AI here."""
    return f"up, {ctx.module.version}"

def improve(ctx, module: str, dev_url: str, sessions: list[str]):
    return ctx.start("CALL target get_session " + json.dumps({"session": sessions[0]}), mcps={"target": dev_url})

tools = [send, fork, review, status, improve]
'''


class Host:
    """One wrapper process's worth of modules, in this event loop."""

    def __init__(self, root: Path, modules: dict[str, dict], port: int | None = None, **cfg):
        self.modules = {}
        if port is None:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
        for name, m in modules.items():
            d = self.modules[name] = root / "modules" / name
            if not d.exists():
                d.mkdir(parents=True)
                (d / "module.yaml").write_text(json.dumps({"name": name, "harness": "codex", **m}))
                (d / "tools.py").write_text(TOOLS)
                (d / "AGENTS.md").write_text("v1 instructions")
                (d / "VERSION").write_text("v1")
        self.cfg = HostConfig(modules=list(self.modules.values()), port=port, state_dir=root / "state",
                              harnesses={n: HarnessCommand([sys.executable, str(FAKE)]) for n in ("codex", "claude-code", "other")}, **cfg)

    async def __aenter__(self):
        self.server = uvicorn.Server(uvicorn.Config(build_app(self.cfg), host="127.0.0.1", port=self.cfg.port,
                                                    log_level="error"))
        self.server.capture_signals = contextlib.nullcontext  # leave Ctrl-C to unittest
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            if self.task.done():
                self.task.result()
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *_):
        self.server.should_exit = True
        await self.task

    def url(self, module, dev=False):
        return f"{self.cfg.url}/{module}{'/dev' if dev else ''}/mcp"

    async def call(self, module, tool, caller=None, dev=False, improve=True, **args):
        headers = {"Agora-Url": caller[0], "Agora-Session": caller[1], "Agora-Name": "boss"} if caller else {}
        if not improve:
            headers["Agora-Improve"] = "off"
        async with wire.connect(self.url(module, dev), headers) as c:
            res = await c.call_tool(tool, args)
        text = res.content[0].text
        if res.isError:
            raise RuntimeError(text)
        try:
            return json.loads(text)
        except ValueError:
            return text

    async def tools(self, module):
        async with wire.connect(self.url(module), {}) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    async def until(self, module, session, check, timeout=15):
        for _ in range(int(timeout / 0.05)):
            s = await self.call(module, "get_session", dev=True, session=session)
            if check(s):
                return s
            await asyncio.sleep(0.05)
        raise AssertionError(f"never happened; last seen: {json.dumps(s, indent=1, ensure_ascii=False)}")


def idle(turns):
    return lambda s: s["turns"] == turns and s["state"] == "idle"


def kinds(s, kind):
    return [e["text"] for e in s["entries"] if e["kind"] == kind]


class WrapperTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.nowhere = ("http://127.0.0.1:9/x/mcp", "s0")  # an origin that never answers

    async def test_a_asks_b_and_the_answer_comes_back_without_a_loop(self):
        async with Host(self.root / "b", {"b": {}}) as hb, \
                Host(self.root / "a", {"a": {"agents": {"b": hb.url("b")}}, "boss": {}}) as ha:
            # boss is a wrapper too: its session is where a's answers go
            boss = (await ha.call("boss", "send", self.nowhere, body="hi"))["session"]
            await ha.until("boss", boss, idle(1))
            a = (await ha.call("a", "send", (ha.url("boss"), boss), body='CALL b send {"body": "hello"}'))["session"]
            sa = await ha.until("a", a, idle(2))
            b = (await hb.call("b", "list_sessions", dev=True))["sessions"]
            self.assertEqual(len(b), 1)
            self.assertEqual((b[0]["origin"], b[0]["origin_session"], b[0]["last_output"]), ("a", a, "echo: hello"))
            self.assertEqual(kinds(sa, "message")[1], "echo: hello")
            self.assertEqual(kinds(sa, "output")[1], "echo: echo: hello")
            await ha.until("boss", boss, idle(3))  # one per turn of a
            await asyncio.sleep(0.5)
            self.assertEqual((await hb.call("b", "get_session", dev=True, session=b[0]["session"]))["turns"], 1)
            self.assertEqual((await ha.call("a", "get_session", dev=True, session=a))["turns"], 2)

    async def test_tools_are_plain_functions(self):
        async with Host(self.root, {"m": {}}) as h:
            tools = await h.tools("m")
            self.assertEqual(list(tools), ["send", "fork", "review", "status", "improve"])
            self.assertEqual(list(tools["send"].inputSchema["properties"]), ["body", "session", "workspace"])
            self.assertEqual(tools["send"].inputSchema["required"], ["body"])
            self.assertEqual(tools["review"].inputSchema["properties"]["pr"]["type"], "integer")
            self.assertEqual(await h.call("m", "status"), "up, v1")  # no origin needed
            s = (await h.call("m", "review", self.nowhere, pr=7))["session"]
            self.assertEqual((await h.until("m", s, idle(1)))["last_output"], "echo: please review 7")

    async def test_starting_needs_an_origin_but_continuing_does_not(self):
        async with Host(self.root, {"m": {}}) as h:
            with self.assertRaisesRegex(RuntimeError, "Agora-Url"):
                await h.call("m", "send", body="x")
            with self.assertRaisesRegex(RuntimeError, "no session"):
                await h.call("m", "send", self.nowhere, body="x", session="nope")
            s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
            await h.call("m", "send", body="two", session=s)  # queued while the first may run
            got = await h.until("m", s, idle(2))
            self.assertEqual(kinds(got, "output"), ["echo: one", "echo: two"])
            self.assertEqual(got["origin"], "boss")

    async def test_history_folds_tool_calls_and_is_searchable(self):
        async with Host(self.root, {"b": {}}) as hb, Host(self.root / "2", {"a": {"agents": {"b": hb.url("b")}}}) as h:
            s = (await h.call("a", "send", self.nowhere, body="CALL b status {}"))["session"]
            got = await h.until("a", s, idle(1))
            self.assertEqual([(e["kind"], e["text"]) for e in got["entries"]], [
                ("message", "CALL b status {}"), ("text", "I will call it."), ("tool", "b.status [completed]"),
                ("text", "called: up, v1"), ("output", "called: up, v1")])
            full = await h.call("a", "get_session", dev=True, session=s, details=True)
            self.assertEqual(full["entries"][2]["data"]["rawOutput"], "up, v1")
            self.assertEqual(full["entries"][2]["data"]["output"], "output")
            self.assertEqual([got[k] for k in ("model_calls", "input_tokens", "cached_tokens", "output_tokens")], [1, 7, 2, 3])
            self.assertEqual((await h.call("a", "list_sessions", dev=True, origin_sessions=["s0"]))["total"], 1)
            hits = (await h.call("a", "search_sessions", dev=True, query="WILL call"))["hits"]
            self.assertEqual([(x["session"], x["turn"]) for x in hits], [(s, 1)])
            self.assertEqual((await h.call("a", "list_sessions", dev=True, origin="other"))["total"], 0)
            info = await h.call("a", "info", dev=True)
            self.assertEqual((info["version"], info["skills"], info["tools"]), ("v1", [], ["send", "fork", "review", "status", "improve"]))

    async def test_new_version_applies_after_the_turn_and_memory_stays(self):
        async with Host(self.root, {"m": {}}) as h:
            d = h.modules["m"]
            s = (await h.call("m", "send", self.nowhere, body="SLEEP 1"))["session"]
            await h.until("m", s, lambda x: x["state"] == "working")
            (d / "AGENTS.md").write_text("v2 instructions")
            (d / "skills" / "new").mkdir(parents=True)
            (d / "skills" / "new" / "SKILL.md").write_text("---\nname: new\ndescription: for tests\n---\nx")
            (d / "VERSION").write_text("v2")
            await h.call("m", "send", body="ENV", session=s)
            await h.call("m", "send", body="MEMORY", session=s)
            got = await h.until("m", s, idle(3))
            out = kinds(got, "output")
            self.assertEqual(out[0], "echo: SLEEP 1")
            env = json.loads(out[1])
            self.assertEqual((env["instructions"], env["skills"]), ("v2 instructions", ["new"]))
            self.assertEqual((await h.call("m", "get_instructions", dev=True))["skills"], [{"name": "new", "description": "for tests"}])
            self.assertEqual(json.loads(out[2]), ["SLEEP 1", "ENV", "MEMORY"])
            self.assertEqual(got["version"], "v2")
            self.assertNotIn("REPLAYED", json.dumps(got))
            # a broken deploy: the last good one stays
            (d / "tools.py").write_text("nonsense(")
            (d / "VERSION").write_text("v3")
            self.assertEqual(await h.call("m", "status"), "up, v2")
            self.assertIn("v3", (await h.call("m", "info", dev=True))["load_error"])

    async def test_a_whole_module_folder_is_read_by_concern(self):
        d = self.root / "modules" / "w"
        (d / "execution" / "skills" / "s" / "more").mkdir(parents=True)
        (d / "requirements").mkdir()
        (d / "evaluations").mkdir()
        (d / "execution" / "module.yaml").write_text(json.dumps({"name": "w", "harness": "codex", "agents": {"b": "http://x/b/mcp"},
                                                                "mcps": [{"name": "docs", "url": "http://docs/mcp", "headers": {"k": "secret"}}]}))
        (d / "execution" / "tools.py").write_text(TOOLS)
        (d / "execution" / "AGENTS.md").write_text("be short")
        (d / "execution" / "skills" / "s" / "SKILL.md").write_text("---\nname: s\ndescription: a skill\n---\nsteps")
        (d / "execution" / "skills" / "s" / "more" / "x.txt").write_text("x")
        (d / "execution" / "design.yaml").write_text("design:\n  - {id: d1, decision: short, satisfies: [r1]}\n")
        (d / "requirements" / "requirements.yaml").write_text("purpose: {statement: p}\nrequirements:\n  - {id: r1, statement: s, basis: [{quote: q, date: 2026-11-29}]}\n")
        (d / "evaluations" / "cases.yaml").write_text("cases:\n  - {id: c1, input: hi}\n")
        (d / "evaluations" / "criteria.yaml").write_text("criteria:\n  - {id: k1, checks: [r1], cases: all}\n")
        (d / "VERSION").write_text("v1")
        async with Host(self.root, {"w": {}}) as h:
            dev = lambda tool, **a: h.call("w", tool, dev=True, **a)
            self.assertEqual((await dev("info"))["skills"], ["s"])
            i = await dev("get_interface")
            self.assertEqual(i["url"], h.url("w"))
            review = next(t for t in i["tools"] if t["name"] == "review")
            self.assertEqual((review["description"], review["input_schema"]["properties"]["pr"]["type"], review["input_schema"]["required"]),
                             ("Review a PR.", "integer", ["pr"]))
            self.assertEqual((i["agents"], i["mcps"]), ([{"name": "b", "url": "http://x/b/mcp"}], [{"name": "docs", "url": "http://docs/mcp"}]))
            self.assertEqual(await dev("get_instructions"), {"instructions": "be short", "skills": [{"name": "s", "description": "a skill"}]})
            s = await dev("get_skill", name="s")
            self.assertEqual((s["text"].split("---")[-1], s["files"]), ("\nsteps", ["more/x.txt"]))
            self.assertEqual(await dev("get_requirements"), {"files": ["requirements/requirements.yaml"], "purpose": {"statement": "p"},
                                                            "requirements": [{"id": "r1", "statement": "s", "basis": [{"quote": "q", "date": "2026-11-29"}],
                                                                             "file": "requirements/requirements.yaml"}]})
            self.assertEqual((await dev("get_design"))["design"], [{"id": "d1", "decision": "short", "satisfies": ["r1"]}])
            e = await dev("get_evaluations")
            self.assertEqual((e["files"], e["cases"][0]["id"], e["criteria"][0]["checks"]),
                             (["evaluations/cases.yaml", "evaluations/criteria.yaml"], "c1", ["r1"]))
            s = (await h.call("w", "send", self.nowhere, body="ENV"))["session"]
            env = json.loads((await h.until("w", s, idle(1)))["last_output"])
            self.assertEqual((env["instructions"], env["skills"]), ("be short", ["s"]))

    async def test_fork_remembers_and_leaves_the_original_alone(self):
        async with Host(self.root, {"m": {}}) as h:
            s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
            await h.until("m", s, idle(1))
            f = (await h.call("m", "fork", self.nowhere, session=s, body="MEMORY"))["session"]
            self.assertEqual(json.loads((await h.until("m", f, idle(1)))["last_output"]), ["one", "MEMORY"])
            await h.call("m", "send", body="MEMORY", session=s)
            self.assertEqual(json.loads((await h.until("m", s, idle(2)))["last_output"]), ["one", "MEMORY"])

    async def test_another_harness_takes_over_with_what_was_said(self):
        async with Host(self.root, {"m": {}}) as h:
            s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
            await h.until("m", s, idle(1))
            (h.modules["m"] / "module.yaml").write_text(json.dumps({"name": "m", "harness": "claude-code"}))
            (h.modules["m"] / "VERSION").write_text("v2")
            f = (await h.call("m", "fork", self.nowhere, session=s, body="three"))["session"]
            said = "[boss]\none\n\n[you]\necho: one\n\n[end of what was said]\n\nFrom: boss"
            self.assertIn(said, (await h.until("m", f, idle(1)))["last_output"])
            await h.call("m", "send", body="two", session=s)
            self.assertIn(said.removesuffix("From: boss"), (await h.until("m", s, idle(2)))["last_output"])
            # told once; from then on it is this harness's own memory
            await h.call("m", "send", body="four", session=s)
            self.assertEqual((await h.until("m", s, idle(3)))["last_output"], "echo: four")
            (h.modules["m"] / "VERSION").write_text("v3")
            await h.call("m", "send", body="five", session=s)
            self.assertEqual((await h.until("m", s, idle(4)))["last_output"], "echo: five")

    async def test_nothing_to_say_sends_nothing(self):
        async with Host(self.root, {"a": {}, "b": {"harness": "claude-code"}}) as h:
            a = (await h.call("a", "send", self.nowhere, body="one"))["session"]
            await h.until("a", a, idle(1))
            s = (await h.call("b", "send", (h.url("a"), a), body="NOTHING"))["session"]
            got = await h.until("b", s, idle(1))
            self.assertEqual((got["last_output"], kinds(got, "output"), got["model_calls"]), ("", [], 1))
            self.assertEqual((await h.call("a", "get_session", dev=True, session=a))["turns"], 1)

    async def test_a_harness_agora_cannot_set_up_is_an_error(self):
        async with Host(self.root, {"m": {"harness": "other"}}) as h:
            s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
            self.assertIn("cannot set up the harness 'other'", (await h.until("m", s, idle(1)))["last_output"])

    async def test_workspace(self):
        async with Host(self.root, {"m": {}}) as h:
            s = (await h.call("m", "send", self.nowhere, body="ENV"))["session"]
            got = json.loads(kinds(await h.until("m", s, idle(1)), "output")[0])
            self.assertEqual(got["cwd"], str(h.cfg.state_dir / "workspaces" / f"m-{s}"))
            s = (await h.call("m", "send", self.nowhere, body="ENV", workspace=str(self.root)))["session"]
            got = json.loads(kinds(await h.until("m", s, idle(1)), "output")[0])
            self.assertEqual(got["cwd"], str(self.root))
            with self.assertRaisesRegex(RuntimeError, "workspace"):
                await h.call("m", "send", self.nowhere, body="ENV", workspace="/no/such/dir")

    async def test_a_crash_is_answered_and_the_session_goes_on(self):
        async with Host(self.root, {"m": {}}) as h:
            s = (await h.call("m", "send", self.nowhere, body="CRASH"))["session"]
            got = await h.until("m", s, idle(1))
            self.assertIn("[error]", got["last_output"])
            await h.call("m", "send", body="MEMORY", session=s)
            self.assertEqual(json.loads((await h.until("m", s, idle(2)))["last_output"]), ["CRASH", "MEMORY"])

    async def test_idle_harness_stops_and_resumes(self):
        async with Host(self.root, {"m": {}}, idle_minutes=0.2 / 60) as h:
            s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
            await h.until("m", s, idle(1))
            await asyncio.sleep(0.8)
            await h.call("m", "send", body="MEMORY", session=s)
            self.assertEqual(json.loads((await h.until("m", s, idle(2)))["last_output"]), ["one", "MEMORY"])

    async def test_restart_keeps_sessions_queued_messages_and_undelivered_answers(self):
        async with Host(self.root / "boss", {"boss": {}}) as hb:
            boss = (await hb.call("boss", "send", self.nowhere, body="hi"))["session"]
            await hb.until("boss", boss, idle(1))
            async with Host(self.root, {"m": {}}) as h:
                s = (await h.call("m", "send", (hb.url("boss"), boss), body="SLEEP 30"))["session"]
                await h.until("m", s, lambda x: x["state"] == "working")
                await asyncio.sleep(0.5)  # into the turn
                await h.call("m", "send", body="after", session=s)
            async with Host(self.root, {"m": {}}, port=h.cfg.port) as h:
                got = await h.until("m", s, idle(2))
                self.assertIn("[error]", kinds(got, "output")[0])
                self.assertEqual(kinds(got, "output")[1], "echo: after")
                await hb.until("boss", boss, idle(3))

    async def test_quiet_sessions_go_to_the_improver_once_and_its_answer_is_only_kept(self):
        async with Host(self.root / "si", {"improver": {}}) as si:
            cfg = ImproveConfig(url=si.url("improver"), quiet_minutes=0.5 / 60, every_minutes=0.2 / 60)
            async with Host(self.root, {"m": {}}, improve=cfg) as h:
                s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
                off = (await h.call("m", "send", self.nowhere, improve=False, body="private"))["session"]
                got = await h.until("m", s, lambda x: kinds(x, "improvement"))
                self.assertIn("echo: one", kinds(got, "improvement")[0])  # it read the session over the dev MCP
                self.assertEqual((got["turns"], got["improved"]), (1, True))
                await asyncio.sleep(1.5)
                asked = (await si.call("improver", "list_sessions", dev=True))["sessions"]
                self.assertEqual(len(asked), 1)
                rest = (await h.call("m", "list_sessions", dev=True, improved=False))["sessions"]
                self.assertEqual([x["session"] for x in rest], [off])
                await h.call("m", "send", body="two", session=s)  # more to look at
                await h.until("m", s, lambda x: len(kinds(x, "improvement")) == 2)

    async def test_improvement_off_reaches_what_a_session_starts(self):
        async with Host(self.root, {"b": {}}) as hb, Host(self.root / "2", {"a": {"agents": {"b": hb.url("b")}}}) as h:
            await h.call("a", "send", self.nowhere, improve=False, body='CALL b send {"body": "x"}')
            await asyncio.sleep(1.5)
            row = sqlite3.connect(hb.cfg.state_dir / "history" / "b.db").execute(
                "SELECT improve FROM sessions").fetchall()
            self.assertEqual(row, [(0,)])

    async def test_a_deploy_is_used_whole_or_not_at_all(self):
        async with Host(self.root, {"m": {}}) as h:
            d = h.modules["m"]
            (d / "AGENTS.md").write_text("v2 instructions")  # being deployed: VERSION is not written yet
            s = (await h.call("m", "send", self.nowhere, body="ENV"))["session"]
            got = json.loads((await h.until("m", s, idle(1)))["last_output"])
            self.assertEqual(got["instructions"], "v1 instructions")
            (d / "tools.py").write_text("nonsense(")  # broken: nothing of it may be used
            (d / "VERSION").write_text("v2")
            s = (await h.call("m", "send", self.nowhere, body="ENV"))["session"]
            got = json.loads((await h.until("m", s, idle(1)))["last_output"])
            self.assertEqual(got["instructions"], "v1 instructions")

    async def test_answers_of_a_session_arrive_in_order(self):
        with socket.socket() as x:
            x.bind(("127.0.0.1", 0))
            port = x.getsockname()[1]
        async with Host(self.root, {"m": {}}) as h:
            async with Host(self.root / "boss", {"boss": {}}, port=port) as hb:
                boss = (await hb.call("boss", "send", self.nowhere, body="hi"))["session"]
                await hb.until("boss", boss, idle(1))
            s = (await h.call("m", "send", (hb.url("boss"), boss), body="one"))["session"]  # boss is away
            await h.until("m", s, idle(1))
            await asyncio.sleep(0.25)  # the first answer waits for its next attempt
            async with Host(self.root / "boss", {"boss": {}}, port=port) as hb:
                await h.call("m", "send", body="two", session=s)
                got = await hb.until("boss", boss, idle(3))
                self.assertEqual(kinds(got, "message"), ["hi", "echo: one", "echo: two"])

    async def test_improvement_can_be_turned_off_later_and_needs_no_send_tool(self):
        async with Host(self.root / "si", {"improver": {}}) as si:
            cfg = ImproveConfig(url=si.url("improver"), quiet_minutes=1 / 60, every_minutes=0.2 / 60)
            async with Host(self.root, {"m": {}, "n": {}}, improve=cfg) as h:
                (h.modules["n"] / "tools.py").write_text(TOOLS.replace("tools = [send, fork, ", "tools = ["))
                (h.modules["n"] / "VERSION").write_text("v2")
                s = (await h.call("m", "send", self.nowhere, body="one"))["session"]
                await h.call("m", "send", improve=False, body="two", session=s)
                n = (await h.call("n", "review", self.nowhere, pr=1))["session"]
                await h.until("n", n, lambda x: kinds(x, "improvement"))
                await asyncio.sleep(1)
                self.assertEqual(kinds(await h.call("m", "get_session", dev=True, session=s), "improvement"), [])

    def test_an_unset_variable_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "NO_SUCH_VAR"):
            expand({"env": ["${NO_SUCH_VAR}"]})


if __name__ == "__main__":
    unittest.main()
