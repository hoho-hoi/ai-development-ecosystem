"""Mail: send, deliver between places, receive and wait."""

from __future__ import annotations

import asyncio
from typing import Any
from ..federation import PlaceError
from ..identity import OPERATOR
from ..identity import message_bytes
from ..identity import session_id_for
from ..identity import split_address
from ..identity import verify
from ..store import now
from .base import BrokerError
from .base import NotFound
from .base import Forbidden
from .base import Unreachable
from .base import _rand
from .base import Session
from .base import public_message
from .base import REMOTE_RETRY_DELAYS
from .base import SESSION_ID_RE

class Mailing:
    """Part of SessionManager: the two primitives, send and receive."""

    def _envelope(self, sender: Session, to: str, body: str, thread_id: str, reply_to: str | None) -> dict[str, Any]:
        assert sender.key is not None
        env = {
            "id": _rand("m"),
            "from": self.address(sender),
            "from_name": sender.name,
            "from_key": sender.key.public_hex,
            "to": to,
            "thread_id": thread_id,
            "reply_to": reply_to,
            "body": body,
            "sent_at": now(),
        }
        env["sig"] = sender.key.sign(message_bytes(env))
        return env

    async def send(
        self,
        caller: Session,
        to: str | None,
        body: str,
        thread_id: str | None = None,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        """Put a message in the target's mailbox (here or at another place) and
        return at once. Without `to`, a reply goes to the sender of the message
        it answers. The result says whether it arrived; getting it there is the
        place's job, not the sender's (see _deliver_remote)."""
        if to:
            ref, place = self.split(to)
        elif reply_to:
            original = self.store.message(reply_to)
            if not original or original["to_id"] != caller.id:
                raise BrokerError(f"no message {reply_to!r} addressed to you; give `to` explicitly")
            ref, place = self.split(original["from_id"])
        else:
            raise BrokerError("send needs `to`, or `reply_to` to answer a message")
        if not thread_id and reply_to:
            original = self.store.message(reply_to)
            thread_id = original["thread_id"] if original else None
        thread_id = thread_id or _rand("t")
        if place is None:
            target = self.resolve(ref)
            env = self._envelope(caller, self.address(target), body, thread_id, reply_to)
            result = self._accept(env, target)
            self.store.record(
                "message.send", session_id=caller.id, thread_id=thread_id, message_id=env["id"],
                to=env["to"], body=body, reply_to=reply_to, sig=env["sig"],
            )
            return result
        env = self._envelope(caller, f"{ref}@{place}", body, thread_id, reply_to)
        res = await self._deliver_remote(place, env)
        # Keep our own copy of what we sent (for threads and replies), never unread.
        self.store.insert_message(
            {
                "id": env["id"], "ts": env["sent_at"], "from_id": env["from"], "from_name": caller.name,
                "to_id": res["to"], "thread_id": thread_id, "reply_to": reply_to, "body": body,
                "delivery": "remote", "sig": env["sig"],
            }
        )
        self.store.mark_delivered(env["id"], f"remote:{place}")
        self.store.record(
            "message.send", session_id=caller.id, thread_id=thread_id, message_id=env["id"],
            to=res["to"], body=body, reply_to=reply_to, sig=env["sig"], place=place,
        )
        return {"message_id": env["id"], "thread_id": thread_id, "to": res["to"],
                "to_state": res.get("to_state"), "queued_ahead": res.get("queued_ahead")}

    async def _deliver_remote(self, place: str, env: dict[str, Any]) -> dict[str, Any]:
        """Hand a message to another place. When the connection fails or the
        answer is lost, send the same message (same id) again: the other place
        takes a message id only once, so the sender never resends anything."""
        attempts = len(REMOTE_RETRY_DELAYS) + 1
        for n, delay in enumerate((*REMOTE_RETRY_DELAYS, None), 1):
            try:
                return await self.fed.post(place, "/federation/deliver", {"envelope": env})
            except PlaceError as e:
                if e.status == 404:
                    raise NotFound(str(e)) from None
                if e.status == 403:
                    raise Forbidden(str(e)) from None
                if e.status < 500 or delay is None:
                    note = f" (no answer after {attempts} attempts; it may not have arrived)" if n > 1 else ""
                    raise Unreachable(f"{e}{note}") from None
                self.store.record("message.retry", message_id=env["id"], place=place, attempt=n, error=str(e))
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    def _accept(self, env: dict[str, Any], target: Session) -> dict[str, Any]:
        """Put a (verified) message in a resident's mailbox."""
        ahead = len(self.store.unread(target.id))
        self.store.insert_message(
            {
                "id": env["id"], "ts": env["sent_at"], "from_id": env["from"], "from_name": env.get("from_name"),
                "to_id": target.id, "thread_id": env["thread_id"], "reply_to": env.get("reply_to"),
                "body": env["body"], "delivery": "mailbox", "sig": env["sig"],
            }
        )
        target.mail.set()
        if target.state == "asleep":
            target.tasks.append(asyncio.create_task(self._wake(target)))
        return {
            "message_id": env["id"],
            "thread_id": env["thread_id"],
            "to": self.address(target),
            "to_state": target.state,
            "queued_ahead": ahead,
        }

    def deliver(self, env: dict[str, Any], from_place: str) -> dict[str, Any]:
        """A message from another place. Who sent it is checked by its signature,
        not by the delivering place's word."""
        sender = str(env.get("from") or "")
        ref, place = split_address(sender)
        if place != from_place:
            raise Forbidden(f"place {from_place} delivered a message from {sender!r}, who does not live there")
        if ref == OPERATOR:
            key_hex = self.fed.peer(from_place).public_key  # the operator signs with its place's key
        else:
            key_hex = str(env.get("from_key") or "")
            try:
                if session_id_for(bytes.fromhex(key_hex)) != ref:
                    raise Forbidden(f"{sender}: public key does not match the id")
            except ValueError:
                raise Forbidden(f"{sender}: bad public key") from None
        if not verify(key_hex, str(env.get("sig") or ""), message_bytes(env)):
            raise Forbidden(f"{sender}: bad message signature")
        to_ref, to_place = self.split(str(env.get("to") or ""))
        if to_place:
            raise NotFound(f"{env.get('to')} does not live in {self.place}")
        target = self.resolve(to_ref)
        if self.store.message(env["id"]):  # delivered before
            return {"message_id": env["id"], "thread_id": env["thread_id"], "to": self.address(target),
                    "to_state": target.state, "duplicate": True}
        result = self._accept(env, target)
        self.store.record(
            "message.arrive", session_id=target.id, thread_id=env["thread_id"], message_id=env["id"],
            sender=sender, place=from_place, body=env["body"], reply_to=env.get("reply_to"), sig=env["sig"],
        )
        return result

    def _take(
        self, s: Session, *, via: str, from_id: str | None = None, reply_to: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Mark matching unread messages delivered and return them (oldest first)."""
        rows = self.store.unread(s.id, from_id=from_id, reply_to=reply_to, limit=limit)
        for m in rows:
            self.store.mark_delivered(m["id"], via)
            self.store.record("message.deliver", session_id=s.id, thread_id=m["thread_id"], message_id=m["id"], via=via)
        return rows

    async def _wait_mail(
        self, s: Session, take: Any, wait: float | None, stop: Any = None
    ) -> list[dict[str, Any]]:
        """Call take() until it returns something, s ends, stop() is true, or
        `wait` seconds pass (None: no limit). take() runs without yielding to
        the event loop, so two waiters never take the same message."""
        loop = asyncio.get_running_loop()
        deadline = None if wait is None else loop.time() + wait
        while True:
            got = take()
            if got or not s.live or (stop is not None and stop()):
                return got
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0:
                return got
            s.mail.clear()
            got = take()
            if got:
                return got
            try:
                await asyncio.wait_for(s.mail.wait(), remaining)
            except asyncio.TimeoutError:
                pass

    async def receive(
        self, s: Session, from_ref: str | None = None, reply_to: str | None = None, wait: float = 0
    ) -> dict[str, Any]:
        """Take the caller's unread messages that match the filters, waiting up
        to `wait` seconds (max 600) for the first one. With `from`, return at
        once when that person can send nothing more (see quiet())."""
        wait = max(0.0, min(float(wait or 0), 600.0))
        if not from_ref:
            rows = await self._wait_mail(s, lambda: self._take(s, via="receive", reply_to=reply_to), wait)
            return {"messages": [public_message(m) for m in rows], "unread_remaining": len(self.store.unread(s.id))}
        ref, place = self.split(from_ref)
        if place is None:
            src = self.resolve(ref, live_only=False)
            from_addr = self.address(src)

            def take() -> list[dict[str, Any]]:
                return self._take(s, via="receive", from_id=from_addr, reply_to=reply_to)

            s.watching[src.id] = s.watching.get(src.id, 0) + 1
            try:
                rows = await self._wait_mail(s, take, wait, stop=lambda: self.quiet(src))
            finally:
                s.watching[src.id] -= 1
                if not s.watching[src.id]:
                    del s.watching[src.id]
            state, is_quiet = src.state, self.quiet(src)
        else:
            rows, state, is_quiet = await self._receive_from_elsewhere(s, ref, place, reply_to, wait)
        return {
            "messages": [public_message(m) for m in rows],
            "unread_remaining": len(self.store.unread(s.id)),
            "from_state": state,
            "from_quiet": is_quiet,
        }

    async def _receive_from_elsewhere(
        self, s: Session, ref: str, place: str, reply_to: str | None, wait: float
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """receive(from=someone@place): mail is ours; whether they went quiet is
        asked of their place, in the background, while we wait for mail."""
        if not SESSION_ID_RE.match(ref):  # a name: ask that place who it is
            ref = (await self.forward(s, place, "status", {"session": ref}))["id"]
        from_addr = f"{ref}@{place}"
        seen: dict[str, Any] = {"quiet": False, "state": None}

        async def ask_quiet() -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait
            while True:
                left = max(0.0, deadline - loop.time())
                try:
                    res = await self.fed.post(place, "/federation/quiet", {"session": ref, "wait": min(left, 25)},
                                              timeout=min(left, 25) + 30)
                except PlaceError:
                    res = {"quiet": True, "state": "unreachable"}  # nothing can come from there now
                seen.update(state=res.get("state"), quiet=bool(res.get("quiet")))
                if seen["quiet"]:
                    s.mail.set()
                    return
                if left <= 0:
                    return

        poller = asyncio.create_task(ask_quiet())
        try:
            rows = await self._wait_mail(
                s, lambda: self._take(s, via="receive", from_id=from_addr, reply_to=reply_to), wait,
                stop=lambda: seen["quiet"],
            )
            if not rows and not poller.done() and wait == 0:
                await asyncio.wait_for(poller, 30)  # a quick look still reports their state
        finally:
            poller.cancel()
        return rows, seen["state"], seen["quiet"]

    async def wait_quiet(self, ref: str, wait: float) -> dict[str, Any]:
        """For another place: wait (bounded) until one of our residents can send
        nothing more."""
        s = self.resolve(ref, live_only=False)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, min(float(wait or 0), 60.0))
        while not self.quiet(s):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self._state_changed.wait(), remaining)
            except asyncio.TimeoutError:
                break
        return {"id": s.id, "quiet": self.quiet(s), "state": s.state}

    def unread_notice(self, s: Session) -> dict[str, Any] | None:
        """Count and senders of s's unread messages, attached to tool results."""
        by = self.store.unread_by_sender(s.id)
        if not by:
            return None
        return {
            "count": sum(n for _, _, n in by),
            "from": [{"session": addr, "name": name, "count": n} for addr, name, n in by],
        }

    # --- queries ------------------------------------------------------------
