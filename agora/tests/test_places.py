"""People and places: two places that trust each other (pc1, pc2), messages
signed by their senders, tools that reach another place, cloning a person
with its memories, and open, followable history.

Both places run in this process, each with its own state, keys and port, and
talk over HTTP exactly as two machines would.
"""

import asyncio
import http.server
import threading
import json
import os
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from helpers import RunningBroker, make_repo

from agora.federation import PlaceError
from agora.identity import Key, message_bytes, request_bytes, session_id_for

SECRET = "agora-secret-value-123456"


class TwoPlaces(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo, self.commit, _ = make_repo(self.tmp)
        os.environ["AGORA_TEST_SECRET"] = SECRET
        self.pc1 = RunningBroker(self.tmp, self.repo, self.commit, place="pc1")
        self.pc2 = RunningBroker(self.tmp, self.repo, self.commit, place="pc2")
        self.pc1.trust(self.pc2)
        self.pc2.trust(self.pc1)
        await self.pc1.start()
        await self.pc2.start()

    async def asyncTearDown(self):
        await self.pc1.stop()
        await self.pc2.stop()
        os.environ.pop("AGORA_TEST_SECRET", None)
        self._tmp.cleanup()

    async def reply(self, place, message_id, sender, token=None, wait=20):
        res = await place.tool("receive", token, **{"reply_to": message_id, "from": sender, "wait": wait})
        self.assertEqual(len(res["messages"]), 1, res)
        return res["messages"][0]

    async def ask(self, place, to, body, token=None):
        sent = await place.tool("send", token, to=to, body=body)
        return sent, await self.reply(place, sent["message_id"], sent["to"], token)

    # --- messages between places -------------------------------------------------
    async def test_spawn_elsewhere_and_talk(self):
        st = await self.pc1.tool("spawn", module="echo", task="hello from pc1", place="pc2")
        self.assertEqual(st["state"], "idle", st)
        self.assertEqual(st["address"], f"{st['id']}@pc2")
        self.assertEqual(st["parent"], "operator@pc1")
        self.assertIn(st["id"], self.pc2.broker.manager.sessions)
        self.assertNotIn(st["id"], self.pc1.broker.manager.sessions)

        got = await self.reply(self.pc1, st["task_message_id"], st["address"])
        self.assertEqual(got["body"], "echo: hello from pc1")
        self.assertEqual(got["from"], st["address"])

        # pc2 gave the person the message with the sender's full address
        inject = self.pc2.events(session=st["id"], kinds=["message.inject"])[0]
        self.assertTrue(inject["payload"]["text"].startswith("from: operator@pc1\n"), inject)
        # pc1 checked the reply's signature against the sender's key, which matches its id
        arrive = self.pc1.events(kinds=["message.arrive"])[0]["payload"]
        self.assertEqual((arrive["sender"], arrive["place"]), (st["address"], "pc2"))
        self.assertEqual(session_id_for(bytes.fromhex(st["public_key"])), st["id"])

        # a conversation goes on by address; a reply needs no `to`
        _, again = await self.ask(self.pc1, st["address"], "second")
        self.assertEqual(again["body"], "echo: second")
        sent = await self.pc1.tool("send", reply_to=got["message_id"], body="reply without to")
        self.assertEqual(sent["to"], st["address"])
        self.assertEqual((await self.reply(self.pc1, sent["message_id"], st["address"]))["body"], "echo: reply without to")

    async def test_a_lost_answer_is_retried_by_the_place_not_the_sender(self):
        st = await self.pc1.tool("spawn", module="echo", place="pc2")
        fed = self.pc1.broker.federation
        real, delivered = fed.post, []

        async def answer_lost_once(place, path, payload, timeout=60):
            res = await real(place, path, payload, timeout)
            if path == "/federation/deliver":
                delivered.append(res)
                if len(delivered) == 1:
                    raise PlaceError("connection reset", 502)  # it arrived, but the answer was lost
            return res

        fed.post = answer_lost_once
        sent = await self.pc1.tool("send", to=st["address"], body="FINAL_ONLY")
        self.assertEqual(sent["to"], st["address"])  # the sender just sees it arrive
        self.assertEqual([d.get("duplicate", False) for d in delivered], [False, True])
        arrived = self.pc2.events(kinds=["message.arrive"])
        self.assertEqual([e["message_id"] for e in arrived], [sent["message_id"]])  # once
        retry = self.pc1.events(kinds=["message.retry"])
        self.assertEqual(len(retry), 1)

        # a place that stays unreachable: the sender is told, after the retries
        async def down(place, path, payload, timeout=60):
            raise PlaceError("connection refused", 502)

        fed.post = down
        code, body = await self.pc1.call("send", {"to": st["address"], "body": "x"})
        self.assertEqual(code, 502, body)
        self.assertIn("3 attempts", body["error"])

    async def test_receive_from_someone_elsewhere_sees_them_go_quiet(self):
        st = await self.pc1.tool("spawn", module="echo", place="pc2")
        sent = await self.pc1.tool("send", to=st["address"], body="FINAL_ONLY")
        t0 = time.monotonic()
        r = await self.pc1.tool("receive", **{"from": st["address"], "wait": 30})
        self.assertLess(time.monotonic() - t0, 15)
        self.assertEqual(r["messages"], [])
        self.assertTrue(r["from_quiet"], r)
        self.assertEqual(r["from_state"], "idle")
        # by name, too: pc2 says who that is
        r = await self.pc1.tool("receive", **{"from": "echo@pc2"})
        self.assertTrue(r["from_quiet"], r)
        self.assertTrue(sent["message_id"])

    async def test_residents_of_two_places_talk_through_their_bridges(self):
        a = await self.pc1.tool("spawn", module="echo")
        b = await self.pc2.tool("spawn", module="echo")
        cmd = json.dumps({"to": b["address"], "body": "hi b, this is a"})
        _, r = await self.ask(self.pc1, a["id"], f"BRIDGE send {cmd}")
        result = json.loads(json.loads(r["body"])["content"][0]["text"])
        self.assertEqual(result["to"], b["address"])
        # b answered a (with send reply_to), and a's next turn got it
        deadline = time.monotonic() + 20
        hist = self.pc1.events(session=a["id"], kinds=["message.inject"])
        while len(hist) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            hist = self.pc1.events(session=a["id"], kinds=["message.inject"])
        self.assertTrue(hist[1]["payload"]["text"].startswith(f"from: echo ({b['address']})\n"), hist[1])
        self.assertTrue(hist[1]["payload"]["text"].endswith("\n\necho: hi b, this is a"))

    # --- tools that reach another place ------------------------------------------
    async def test_tools_reach_another_place(self):
        mods = await self.pc1.tool("list_modules", place="pc2")
        self.assertEqual(mods["place"], "pc2")
        self.assertIn("echo", [m["id"] for m in mods["modules"]])
        self.assertEqual((await self.pc1.tool("list_modules"))["places"], ["pc2"])

        st = await self.pc1.tool("spawn", module="echo", place="pc2")
        listed = await self.pc1.tool("list_sessions", place="pc2")
        self.assertEqual([s["address"] for s in listed["sessions"]], [st["address"]])
        self.assertEqual((await self.pc1.tool("status", session=st["address"]))["state"], "idle")
        self.assertEqual((await self.pc1.tool("status", session="echo@pc2"))["id"], st["id"])
        events = self.pc2.events(session=st["id"])  # each place sends its residents' history
        self.assertIn("session.spawn", [e["kind"] for e in events])
        done = await self.pc1.tool("terminate", session=st["address"], reason="from pc1")
        self.assertEqual(done["state"], "terminated")
        self.assertEqual(self.pc2.broker.manager.sessions[st["id"]].end_reason, "from pc1")

    async def test_spawn_rules_and_parents_hold_across_places(self):
        # an external session at pc1 (e.g. a Claude Code the user runs there)
        _, me = await self.pc1.register("me")
        token = me["token"]
        a = await self.pc1.tool("whoami", token)
        # echo is spawnableBy external, at another place too
        child = await self.pc1.tool("spawn", token, module="echo", place="pc2", task="from a")
        self.assertEqual(child["parent"], a["address"])
        self.assertEqual(child["depth"], 1)
        got = await self.reply(self.pc1, child["task_message_id"], child["address"], token)
        self.assertEqual(got["body"], "echo: from a")
        # but not locked, whose spawnableBy is [reviewer]
        code, body = await self.pc1.call("spawn", {"module": "locked", "place": "pc2",
                                                  "workspace": self.pc1.default_workspace}, token)
        self.assertEqual(code, 403, body)
        # only an operator, the parent or the person itself may terminate
        _, other = await self.pc1.register("other")
        code, body = await self.pc1.call("terminate", {"session": child["address"]}, other["token"])
        self.assertEqual(code, 403, body)
        done = await self.pc1.tool("terminate", token, session=child["address"])
        self.assertEqual(done["state"], "terminated")

    async def test_unknown_place(self):
        code, body = await self.pc1.call("send", {"to": "someone@pc3", "body": "x"})
        self.assertEqual(code, 404, body)
        self.assertIn("unknown place", body["error"])
        code, body = await self.pc1.call("spawn", {"module": "echo", "place": "pc3", "workspace": self.pc1.default_workspace})
        self.assertEqual(code, 404, body)

    # --- what a place accepts from another ---------------------------------------
    def _federation_post(self, target, path, payload, signer=None, place=None, ts=None):
        signer = signer or self.pc2.broker.federation
        body = json.dumps(payload).encode()
        headers = signer.sign_headers("POST", path, body)
        if place:
            headers["X-Agora-Place"] = place
        if ts is not None:
            headers["X-Agora-Time"] = str(ts)
            headers["X-Agora-Signature"] = signer.key.sign(request_bytes("POST", path, str(ts), body))
        req = urllib.request.Request(target.url + path, data=body, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _envelope(self, key, sender, to, body="forged?"):
        env = {"id": f"m-{os.urandom(8).hex()}", "from": sender, "from_name": "x", "from_key": key.public_hex,
               "to": to, "thread_id": "t-1", "reply_to": None, "body": body,
               "sent_at": "2026-10-21T00:00:00+00:00"}
        env["sig"] = key.sign(message_bytes(env))
        return env

    async def test_messages_must_be_signed_by_their_sender(self):
        key = Key.generate()
        me = session_id_for(key.public)
        ok = self._envelope(key, f"{me}@pc2", "operator@pc1", "genuine")
        code, res = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver", {"envelope": ok})
        self.assertEqual(code, 200, res)
        again = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver", {"envelope": ok})
        self.assertTrue(again[1].get("duplicate"))
        got = await self.pc1.tool("receive")
        self.assertEqual([m["body"] for m in got["messages"]], ["genuine"])

        cases = {
            "body changed after signing": {**ok, "id": "m-other", "body": "tampered"},
            "someone else's key": {**self._envelope(Key.generate(), f"{me}@pc2", "operator@pc1")},
            "a resident of another place": self._envelope(key, f"{me}@pc3", "operator@pc1"),
            "the operator without the place key": self._envelope(key, "operator@pc2", "operator@pc1"),
        }
        for what, env in cases.items():
            code, res = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver",
                                                {"envelope": env})
            self.assertEqual(code, 403, f"{what}: {res}")
        self.assertEqual((await self.pc1.tool("receive"))["messages"], [])

    async def test_requests_must_come_from_a_trusted_place(self):
        env = self._envelope(Key.generate(), "x@pc2", "operator@pc1")
        stranger = type(self.pc2.broker.federation)("pc3", Key.generate())
        code, _ = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver", {"envelope": env},
                                          stranger)
        self.assertEqual(code, 403)
        # pc2's name with a key pc1 does not know
        imposter = type(self.pc2.broker.federation)("pc2", Key.generate())
        code, _ = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver", {"envelope": env},
                                          imposter)
        self.assertEqual(code, 403)
        # a replayed old request
        code, res = await asyncio.to_thread(self._federation_post, self.pc1, "/federation/deliver", {"envelope": env},
                                            None, None, int(time.time()) - 3600)
        self.assertEqual(code, 403, res)
        self.assertIn("off", res["error"])

    async def test_places_do_not_relay(self):
        caller = {"address": "operator@pc2", "name": "operator", "role": "operator", "operator": True}
        code, res = await asyncio.to_thread(
            self._federation_post, self.pc1, "/federation/call",
            {"caller": caller, "tool": "status", "args": {"session": "someone@pc3"}},
        )
        self.assertEqual(code, 403, res)
        # and a place speaks only for its own residents
        code, res = await asyncio.to_thread(
            self._federation_post, self.pc1, "/federation/call",
            {"caller": {**caller, "address": "operator@pc1"}, "tool": "list_sessions", "args": {}},
        )
        self.assertEqual(code, 403, res)
        # mailboxes are read where they are kept
        code, res = await asyncio.to_thread(
            self._federation_post, self.pc1, "/federation/call", {"caller": caller, "tool": "receive", "args": {}},
        )
        self.assertEqual(code, 403, res)


class Clones(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo, self.commit, _ = make_repo(self.tmp)
        os.environ["AGORA_TEST_SECRET"] = SECRET
        self.b = RunningBroker(self.tmp, self.repo, self.commit)
        await self.b.start()

    async def asyncTearDown(self):
        await self.b.stop()
        os.environ.pop("AGORA_TEST_SECRET", None)
        self._tmp.cleanup()

    async def ask(self, to, body, token=None):
        sent = await self.b.tool("send", token, to=to, body=body)
        res = await self.b.tool("receive", token, **{"reply_to": sent["message_id"], "from": to, "wait": 20})
        self.assertEqual(len(res["messages"]), 1, res)
        return res["messages"][0]["body"]

    async def test_an_idle_session_sleeps_and_a_message_wakes_it_with_its_memory(self):
        self.b.cfg.idle_stop_minutes = 0.02  # 1.2 s
        st = await self.b.tool("spawn", module="echo", name="sleeper")
        await self.ask(st["id"], "REMEMBER apple")
        await self.ask(st["id"], "WRITE note.txt before sleep")
        for _ in range(100):
            if (await self.b.tool("status", session=st["id"]))["state"] == "asleep":
                break
            await asyncio.sleep(0.1)
        asleep = await self.b.tool("status", session=st["id"])
        self.assertEqual(asleep["state"], "asleep", asleep)
        # asleep, it is quiet: a receive from it returns at once
        r = await self.b.tool("receive", **{"from": st["id"], "wait": 5})
        self.assertTrue(r["from_quiet"], r)

        # a message wakes it: the same person, conversation and files
        memory = json.loads(await self.ask(st["id"], "MEMORY"))
        self.assertEqual(memory["memory"], ["apple"])
        self.assertEqual(memory["loaded"], [st["acp_session_id"]])
        self.assertEqual(json.loads(await self.ask(st["id"], "READ note.txt")), "before sleep")
        kinds = [e["kind"] for e in self.b.events(session=st["id"], kinds=["session.sleep", "session.wake"])]
        self.assertEqual(kinds[:2], ["session.sleep", "session.wake"])
        self.assertIn((await self.b.tool("status", session=st["id"]))["state"], ("idle", "busy", "asleep"))
        done = await self.b.tool("terminate", session=st["id"], reason="test over")
        self.assertEqual(done["state"], "terminated")

    async def test_clone_keeps_memories_and_works_in_the_same_directory(self):
        src = await self.b.tool("spawn", module="echo", name="thinker")
        await self.ask(src["id"], "REMEMBER apple")
        await self.ask(src["id"], "WRITE note.txt written before the clone")

        twin = await self.b.tool("clone", session=src["id"])
        self.assertEqual(twin["state"], "idle", twin)
        self.assertNotEqual(twin["id"], src["id"])
        self.assertEqual(twin["name"], "thinker-clone")
        self.assertEqual(twin["cloned_from"], src["address"])
        self.assertEqual(twin["parent"], "operator@pc1")
        self.assertEqual(twin["acp_session_id"], src["acp_session_id"])  # the same conversation, resumed

        memory = json.loads(await self.ask(twin["id"], "MEMORY"))
        self.assertEqual(memory["memory"], ["apple"])
        self.assertEqual(memory["loaded"], [twin["acp_session_id"]])  # resumed with ACP session/load
        self.assertEqual(json.loads(await self.ask(twin["id"], "READ note.txt")), "written before the clone")

        # from here on they are two people, working in the same directory
        await self.ask(src["id"], "REMEMBER banana")
        await self.ask(twin["id"], "REMEMBER cherry")
        self.assertEqual(json.loads(await self.ask(src["id"], "MEMORY"))["memory"], ["apple", "banana"])
        self.assertEqual(json.loads(await self.ask(twin["id"], "MEMORY"))["memory"], ["apple", "cherry"])
        await self.ask(twin["id"], "WRITE note.txt changed by the clone")
        self.assertEqual(json.loads(await self.ask(src["id"], "READ note.txt")), "changed by the clone")

        clone_ev = self.b.events(session=twin["id"], kinds=["session.clone"])[0]
        self.assertEqual(clone_ev["payload"]["source"], src["address"])
        # the clone got the source's records but its own config (instructions, settings)
        self.assertIn("You are the echo module.", await self.ask(twin["id"], "INSTRUCTIONS"))

    async def test_a_directory_given_as_workspace_is_worked_in_directly_and_shared(self):
        shared = self.tmp / "shared"
        (shared / "sub").mkdir(parents=True)
        (shared / "plan.txt").write_text("from the host")
        a = await self.b.tool("spawn", module="echo", name="planner", workspace={"path": str(shared)})
        self.assertEqual(a["state"], "idle", a)
        self.assertEqual(json.loads(await self.ask(a["id"], "READ plan.txt")), "from the host")
        await self.ask(a["id"], "WRITE change.txt written by the planner")
        self.assertEqual((shared / "change.txt").read_text(), "written by the planner")  # on the host
        ws_ev = self.b.events(session=a["id"], kinds=["session.workspace"])[0]
        self.assertEqual(ws_ev["payload"]["path"], str(shared.resolve()))

        # it passes its own workspace on, as it sees it: the child works in the same directory
        res = json.loads(await self.ask(a["id"], 'BRIDGE spawn {"module": "echo", "name": "doer", "workspace": {"path": "."}}'))
        b = json.loads(res["content"][0]["text"])
        self.assertEqual(b["state"], "idle", b)
        self.assertEqual(json.loads(await self.ask(b["id"], "READ change.txt")), "written by the planner")
        await self.ask(b["id"], "WRITE change.txt changed by the doer")
        self.assertEqual(json.loads(await self.ask(a["id"], "READ change.txt")), "changed by the doer")

        # or a directory inside it
        res = json.loads(await self.ask(a["id"], 'BRIDGE spawn {"module": "echo", "workspace": {"path": "sub"}}'))
        c = json.loads(res["content"][0]["text"])
        await self.ask(c["id"], "WRITE inner.txt in sub")
        self.assertTrue((shared / "sub" / "inner.txt").exists())

        # but nothing outside it
        for bad in ("..", "/etc", "sub/../.."):
            res = json.loads(await self.ask(a["id"], 'BRIDGE spawn ' + json.dumps({"module": "echo", "workspace": {"path": bad}})))
            self.assertTrue(res.get("isError"), (bad, res))
        await self.b.tool("terminate", session=c["id"], reason="done")
        # leaving it out, the child works where its caller works
        res = json.loads(await self.ask(a["id"], 'BRIDGE spawn {"module": "echo", "name": "heir"}'))
        d = json.loads(res["content"][0]["text"])
        await self.ask(d["id"], "WRITE heir.txt by default")
        self.assertEqual((shared / "heir.txt").read_text(), "by default")
        await self.b.tool("terminate", session=d["id"], reason="done")
        # the operator names a host path
        code, _ = await self.b.call("spawn", {"module": "echo", "workspace": {"path": "relative/dir"}})
        self.assertNotEqual(code, 200)

        # the work stays where it was done
        await self.b.tool("terminate", session=b["id"], reason="test over")
        await self.b.tool("terminate", session=a["id"], reason="test over")
        self.assertEqual((shared / "change.txt").read_text(), "changed by the doer")

    async def test_a_person_can_clone_itself_mid_turn(self):
        src = await self.b.tool("spawn", module="echo")
        await self.ask(src["id"], "REMEMBER who I am")
        res = json.loads(await self.ask(src["id"], 'BRIDGE clone {"session": "self", "name": "me-again"}'))
        twin = json.loads(res["content"][0]["text"])
        self.assertEqual((twin["name"], twin["state"], twin["parent"]), ("me-again", "idle", src["address"]))
        self.assertEqual(json.loads(await self.ask(twin["id"], "MEMORY"))["memory"], ["who I am"])

    async def test_clone_needs_a_harness_that_can_resume(self):
        src = await self.b.tool("spawn", module="noload")
        twin = await self.b.tool("clone", session=src["id"])
        self.assertEqual(twin["state"], "failed")
        self.assertIn("loadSession", twin["end_reason"])
        self.assertEqual((await self.b.tool("status", session=src["id"]))["state"], "idle")  # the source is untouched


class OpenHistory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo, self.commit, _ = make_repo(self.tmp)
        os.environ["AGORA_TEST_SECRET"] = SECRET
        self.b = RunningBroker(self.tmp, self.repo, self.commit)
        await self.b.start()

    async def asyncTearDown(self):
        await self.b.stop()
        os.environ.pop("AGORA_TEST_SECRET", None)
        self._tmp.cleanup()

    async def test_history_relays_read_only_sql_to_the_trace_store(self):
        from agora.history import PhoenixHistory

        # no trace store configured: history says so
        code, body = await self.b.call("history", {})
        self.assertEqual(code, 400)
        self.assertIn("phoenix_mcp_url", body["error"])

        calls = []

        class Phoenix(http.server.BaseHTTPRequestHandler):
            """Answers like Phoenix's /mcp: server-sent events, a session id."""

            def do_POST(self):
                frame = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "id" not in frame:
                    self.send_response(202)
                    self.end_headers()
                    return
                if frame["method"] == "initialize":
                    result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "phoenix"}}
                else:
                    calls.append((frame["params"]["name"], frame["params"]["arguments"], self.headers.get("Mcp-Session-Id")))
                    out = "-- sqlite; tables: spans" if frame["params"]["name"] == "describeSqlSchema" else {"rows": [[1]]}
                    result = {"content": [{"type": "text", "text": json.dumps(out)}], "isError": False}
                data = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': frame['id'], 'result': result})}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Mcp-Session-Id", "phx-1")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Phoenix)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.b.broker.history = PhoenixHistory(f"http://127.0.0.1:{server.server_address[1]}/mcp")

        a = await self.b.tool("spawn", module="echo", name="a")
        sent = await self.b.tool("send", to=a["id"], body="BRIDGE history {}")
        res = await self.b.tool("receive", **{"reply_to": sent["message_id"], "wait": 20})
        self.assertIn("tables: spans", json.loads(res["messages"][0]["body"])["content"][0]["text"])
        rows = await self.b.tool("history", sql="select 1")
        self.assertEqual(rows, {"rows": [[1]]})
        self.assertEqual(calls, [("describeSqlSchema", {}, "phx-1"), ("executeSql", {"sql": "select 1"}, "phx-1")])


class HistoryReconnectTests(unittest.TestCase):
    def test_an_expired_trace_store_session_is_replaced(self):
        from agora.history import PhoenixHistory

        live = set()
        made = []

        class Phoenix(http.server.BaseHTTPRequestHandler):
            """Like Phoenix's /mcp: any request carrying an unknown session id gets 404."""

            def do_POST(self):
                frame = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sid = self.headers.get("Mcp-Session-Id")
                if sid is not None and sid not in live:
                    data = b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Session not found"}}'
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if "id" not in frame:
                    self.send_response(202)
                    self.end_headers()
                    return
                if frame["method"] == "initialize":
                    sid = f"phx-{len(made) + 1}"
                    made.append(sid)
                    live.add(sid)
                    result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "phoenix"}}
                else:
                    result = {"content": [{"type": "text", "text": json.dumps({"rows": [[1]]})}], "isError": False}
                data = json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", sid)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Phoenix)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        h = PhoenixHistory(f"http://127.0.0.1:{server.server_address[1]}/mcp")
        self.assertEqual(h.query("select 1"), {"rows": [[1]]})
        live.clear()  # the trace store forgot the session (expired or restarted)
        self.assertEqual(h.query("select 1"), {"rows": [[1]]})
        self.assertEqual(made, ["phx-1", "phx-2"])


if __name__ == "__main__":
    unittest.main()
