"""People (sessions) living in one place: birth, mail, cloning, death.

A place runs on one machine. Every person living here has a key pair (its id
is derived from the public key), a mailbox and an address `id@place`. Places
are equal and talk to each other directly (federation.py); there is no
center.

States of a managed person:
    preparing → starting → idle ⇄ busy → terminated
                    │       ↕            
                    │     asleep  (idle_stop_minutes without mail: the body
                    │              stops; a message starts it again and the
                    │              conversation goes on)
                    └──────────┴────────→ failed
External people (MCP clients that joined with the broker key) are "active" until they
unregister or are terminated. The operator (the place key holder, e.g. the
`agora` CLI) is a permanent person named "operator".

Communication has two primitives, send and receive, and nothing else. Every
person has one mailbox: the message table, kept by the place they live in.
A message stays unread until it is taken in one of two ways:

  * receive: the recipient takes matching messages, waiting a bounded time.
  * turn end (managed people only): when a turn ends, the place takes the
    oldest unread message and prompts the person with it. Ending a turn is
    an unbounded receive.

What an agent writes at the end of a turn is recorded and delivered to no
one; whatever should reach someone is sent with send. A place never writes
messages itself. Every message is signed by its sender's key.

receive(from=X) returns at once, empty, when X can send nothing more: X has
ended, or X is a managed person that is idle with nothing unread. For X in
another place, that place is asked. That is how a waiting person learns that
X finished its turn without writing to it.

Results of the other tools carry a notice of unread messages (count and
senders); the content is read with receive.

Thoughts are open: anyone may read anyone's history, and wait for more.
"""

from .base import (
    LIVE,
    BrokerError,
    Forbidden,
    NotFound,
    Session,
    Unreachable,
    format_injection,
    public_message,
    token_hash,
)
from .manager import SessionManager

__all__ = ["LIVE", "BrokerError", "Forbidden", "NotFound", "Session", "SessionManager", "Unreachable",
           "format_injection", "public_message", "token_hash"]
