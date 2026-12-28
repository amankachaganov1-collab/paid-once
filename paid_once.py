"""A retry must not become a second purchase.

    ledger = Ledger("calls.db")
    client = ElevenLabs(httpx_client=httpx.Client(transport=PaidOnce(ledger), timeout=240))

    client.conversational_ai.twilio.outbound_call(..., request_options=intent("reminder-4411"))

PaidOnce sits under any SDK that uses httpx and sees every attempt, also the ones the SDK repeats on its own. When a reply
is lost, nobody knows whether the work was done and charged. PaidOnce then stops the repeat and says so.

    python paid_once.py calls.db        # what was sent, what it cost, what is unknown
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

SENT, DONE, REFUSED, UNKNOWN = "sent", "done", "refused", "unknown"
KEY_HEADER = "Idempotency-Key"
COST_HEADER = "character-cost"  # what ElevenLabs charges for the request, in credits


class NotSent(httpx.TransportError):
    """The request was stopped here. Nothing left this computer."""


class UnknownOutcome(NotSent):
    """An earlier attempt may have been done and charged."""


class AlreadyDone(NotSent):
    """This intent was completed before."""


def intent(key: str) -> dict:
    """Request options that name what you want, not the attempt: "reminder-4411", not "try 2"."""
    return {"additional_headers": {KEY_HEADER: key}}


@dataclass(frozen=True)
class Line:
    key: str
    what: str
    sent: int
    state: str
    cost: int


class Ledger:
    """An append-only list of events. Nothing is edited, the state of an intent is its last event."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        with self._open() as db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL, key TEXT NOT NULL, what TEXT NOT NULL,"
                       " event TEXT NOT NULL, status INTEGER, cost INTEGER, request_id TEXT, note TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS by_key ON events (key, id)")

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")  # two workers can never both see "free" for the same intent
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @staticmethod
    def _add(db: sqlite3.Connection, key: str, what: str, event: str, status: int | None = None, cost: int | None = None,
             request_id: str | None = None, note: str | None = None) -> None:
        db.execute("INSERT INTO events (at, key, what, event, status, cost, request_id, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (time.time(), key, what, event, status, cost, request_id, note))

    @staticmethod
    def _last(db: sqlite3.Connection, key: str) -> str | None:
        row = db.execute("SELECT event FROM events WHERE key = ? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        return row[0] if row else None

    def start(self, key: str, what: str, once: bool) -> None:
        """Write the attempt down before it leaves. `once` is for keys that were named by the caller."""
        with self._open() as db:
            last = self._last(db, key)
            if last in (SENT, UNKNOWN):
                raise UnknownOutcome(f"{what}: an earlier attempt may have been done and charged. Look it up, then call settle({key!r}, done=...)")
            if last == DONE and once:
                raise AlreadyDone(f"{what}: {key!r} was completed before")
            self._add(db, key, what, SENT)

    def finish(self, key: str, what: str, event: str, status: int | None = None, cost: int | None = None, request_id: str | None = None,
               note: str | None = None) -> None:
        with self._open() as db:
            self._add(db, key, what, event, status, cost, request_id, note)

    def settle(self, key: str, *, done: bool, cost: int | None = None, note: str = "") -> None:
        """A person or a lookup found out what happened to an unknown attempt."""
        with self._open() as db:
            if self._last(db, key) not in (SENT, UNKNOWN):
                raise ValueError(f"{key!r} is not waiting for an answer")
            what = db.execute("SELECT what FROM events WHERE key = ? LIMIT 1", (key,)).fetchone()[0]
            self._add(db, key, what, DONE if done else REFUSED, cost=cost, note=f"settled: {note}")

    def statement(self) -> list[Line]:
        with self._open() as db:
            return [Line(*row) for row in db.execute(
                "SELECT key, what, SUM(event = 'sent'), (SELECT event FROM events l WHERE l.key = e.key ORDER BY id DESC LIMIT 1),"
                " COALESCE(SUM(cost), 0) FROM events e GROUP BY key ORDER BY MIN(id)")]


def fingerprint(request: httpx.Request) -> str:
    """The same order has the same fingerprint, even when a form is packed again with a new random boundary."""
    body = request.read()
    if m := re.search(r'boundary="?([^";]+)', request.headers.get("content-type", "")):
        body = body.replace(m.group(1).encode(), b"boundary")
    return "body:" + hashlib.sha256(b"\0".join([request.method.encode(), str(request.url).encode(), body])).hexdigest()[:24]


class PaidOnce(httpx.BaseTransport):
    def __init__(self, ledger: Ledger, inner: httpx.BaseTransport | None = None,
                 guard: Callable[[httpx.Request], bool] = lambda request: request.method == "POST") -> None:
        self.ledger, self.inner, self.guard = ledger, inner or httpx.HTTPTransport(), guard

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.guard(request):
            return self.inner.handle_request(request)

        named = request.headers.get(KEY_HEADER)
        key, what = named or fingerprint(request), f"{request.method} {request.url.path}"
        self.ledger.start(key, what, once=bool(named))
        try:
            response = self.inner.handle_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            self.ledger.finish(key, what, REFUSED, note=type(e).__name__)  # no connection, so nothing was ordered
            raise
        except BaseException as e:
            self.ledger.finish(key, what, UNKNOWN, note=type(e).__name__)
            raise

        code, cost = response.status_code, response.headers.get(COST_HEADER, "")
        event = DONE if code < 400 else UNKNOWN if code >= 500 or code == 408 else REFUSED
        self.ledger.finish(key, what, event, code, int(cost) if cost.isdigit() else None, response.headers.get("request-id"))
        return response

    def close(self) -> None:
        self.inner.close()


def main(path: str) -> int:
    if not Path(path).is_file():
        print(f"no ledger at {path}")
        return 2
    lines = Ledger(path).statement()
    for line in lines:
        print(f"{line.state:<8} sent {line.sent}  cost {line.cost:>6}  {line.what}  {line.key}")
    waiting = [line for line in lines if line.state in (SENT, UNKNOWN)]
    print(f"{len(lines)} orders, {sum(line.cost for line in lines)} credits, {len(waiting)} with an unknown outcome")
    return 1 if waiting else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python paid_once.py calls.db")
    sys.exit(main(sys.argv[1]))
