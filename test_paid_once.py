import sqlite3
import subprocess
import sys
import threading
import time

import httpx
import pytest

import paid_once
from paid_once import AlreadyDone, Ledger, NotSent, PaidOnce, UnknownOutcome, fingerprint, intent


class Provider(httpx.BaseTransport):
    """Answers in the given order. An exception in the list is raised instead."""

    def __init__(self, *answers):
        self.answers, self.seen, self.closed = list(answers), [], False

    def handle_request(self, request):
        self.seen.append((request.url.path, request.read(), dict(request.headers)))
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        code, headers = answer if isinstance(answer, tuple) else (answer, {})
        return httpx.Response(code, headers=headers, json={})

    def close(self):
        self.closed = True


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "calls.db")


def client(ledger, provider, **kw):
    return httpx.Client(transport=PaidOnce(ledger, provider, **kw), base_url="https://api.test")


def named(key):
    return intent(key)["additional_headers"]


def states(ledger):
    return [(line.sent, line.state) for line in ledger.statement()]


LOST = [httpx.RemoteProtocolError("closed"), httpx.ReadTimeout("slow"), httpx.ReadError("reset"), httpx.WriteError("reset"), 500, 502, 503, 504, 408]
NOT_ORDERED = [httpx.ConnectError("no route"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy"), 400, 401, 409, 422, 429]


@pytest.mark.parametrize("answer", LOST, ids=str)
@pytest.mark.parametrize("headers", [{}, named("order 17")], ids=["unnamed", "named"])
def test_a_lost_reply_is_never_repeated(ledger, answer, headers):
    provider = Provider(answer)
    c = client(ledger, provider)
    for _ in range(3):
        try:
            c.post("/speech", json={"text": "hi"}, headers=headers)
        except httpx.TransportError:
            pass
    assert len(provider.seen) == 1 and states(ledger) == [(1, "unknown")]
    with pytest.raises(UnknownOutcome, match="settle"):
        c.post("/speech", json={"text": "hi"}, headers=headers)


@pytest.mark.parametrize("answer", NOT_ORDERED, ids=str)
def test_a_clear_refusal_may_be_repeated(ledger, answer):
    provider = Provider(answer, 200)
    c = client(ledger, provider)
    try:
        c.post("/speech", json={"text": "hi"}, headers=named("order 17"))
    except httpx.TransportError:
        pass
    assert c.post("/speech", json={"text": "hi"}, headers=named("order 17")).status_code == 200
    assert states(ledger) == [(2, "done")]


def test_a_named_order_is_done_once(ledger):
    provider = Provider()
    c = client(ledger, provider)
    c.post("/call", json={"to": 1}, headers=named("reminder-4411"))
    with pytest.raises(AlreadyDone, match="reminder-4411"):
        c.post("/call", json={"to": 1, "text": "written differently"}, headers=named("reminder-4411"))
    assert len(provider.seen) == 1


def test_the_same_text_may_be_bought_again_without_a_name(ledger):
    provider = Provider()
    c = client(ledger, provider)
    c.post("/speech", json={"text": "hi"})
    c.post("/speech", json={"text": "hi"})
    assert len(provider.seen) == 2 and states(ledger) == [(2, "done")]


def test_one_unknown_order_does_not_stop_the_others(ledger):
    c = client(ledger, Provider(504))
    c.post("/speech", json={"text": "a"})
    assert c.post("/speech", json={"text": "b"}).status_code == 200
    assert c.post("/music", json={"text": "a"}).status_code == 200


def test_the_attempt_is_written_down_before_it_leaves(ledger):
    class Killed(httpx.BaseTransport):
        def handle_request(self, request):
            assert states(ledger) == [(1, "sent")]
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        client(ledger, Killed()).post("/call", json={})
    assert states(ledger) == [(1, "unknown")]


def test_a_process_that_died_leaves_an_unknown_order(ledger):
    ledger.start("order 17", "POST /call", once=True)  # and then the power went out
    provider = Provider()
    with pytest.raises(UnknownOutcome):
        client(Ledger(ledger.path), provider).post("/call", json={}, headers=named("order 17"))
    assert provider.seen == []


def test_settle(ledger):
    c = client(ledger, Provider(504, 504))
    for key in ("happened", "did not"):
        c.post("/call", json={}, headers=named(key))
    ledger.settle("happened", done=True, cost=90, note="found in the call history")
    ledger.settle("did not", done=False)
    with pytest.raises(AlreadyDone):
        c.post("/call", json={}, headers=named("happened"))
    assert c.post("/call", json={}, headers=named("did not")).status_code == 200
    assert [(x.key, x.state, x.cost) for x in ledger.statement()] == [("happened", "done", 90), ("did not", "done", 0)]


@pytest.mark.parametrize("key", ["never seen", "finished"])
def test_only_an_open_question_can_be_settled(ledger, key):
    client(ledger, Provider()).post("/call", json={}, headers=named("finished"))
    with pytest.raises(ValueError):
        ledger.settle(key, done=False)


def test_the_statement_adds_up_the_cost(ledger):
    cost = {"character-cost": "250", "request-id": "r1"}
    c = client(ledger, Provider((200, cost), (200, cost), (200, {"character-cost": "about 3"})))
    c.post("/speech", json={"text": "a"})
    c.post("/speech", json={"text": "a"})
    c.post("/speech", json={"text": "b"})
    assert [(x.sent, x.cost, x.what) for x in ledger.statement()] == [(2, 500, "POST /speech"), (1, 0, "POST /speech")]


def test_nothing_in_the_ledger_is_edited(ledger):
    c = client(ledger, Provider(504))
    c.post("/call", json={}, headers=named("k"))
    ledger.settle("k", done=True, note="seen in the dashboard")
    with sqlite3.connect(ledger.path) as db:
        rows = db.execute("SELECT event, status, note FROM events ORDER BY id").fetchall()
    assert rows == [("sent", None, None), ("unknown", 504, None), ("done", None, "settled: seen in the dashboard")]


def test_a_repacked_form_is_the_same_order(ledger):
    provider = Provider(504)
    c = client(ledger, provider)
    c.post("/transcribe", data={"model": "m"}, files={"file": b"audio"})
    with pytest.raises(UnknownOutcome):
        c.post("/transcribe", data={"model": "m"}, files={"file": b"audio"})
    assert c.post("/transcribe", data={"model": "m"}, files={"file": b"other"}).status_code == 200
    assert len(provider.seen) == 2


def test_fingerprint_sees_method_address_and_body():
    def fp(method="POST", url="https://a/x", body=b"1"):
        return fingerprint(httpx.Request(method, url, content=body))

    assert fp() == fp()
    assert len({fp(), fp(method="PUT"), fp(url="https://a/y"), fp(url="https://a/x?q=1"), fp(body=b"2")}) == 5


def test_reading_is_not_guarded(ledger):
    provider = Provider(504, 504)
    c = client(ledger, provider)
    c.get("/history")
    c.get("/history")
    assert len(provider.seen) == 2 and ledger.statement() == []


def test_own_guard(ledger):
    provider = Provider(504, 504)
    c = client(ledger, provider, guard=lambda r: r.url.path == "/call")
    c.post("/search", json={})
    c.post("/search", json={})
    assert len(provider.seen) == 2


def test_the_request_arrives_whole_and_the_key_goes_with_it(ledger):
    provider = Provider()
    client(ledger, provider).post("/call", json={"to": 1}, headers=named("order 17"))
    [(path, body, headers)] = provider.seen
    assert (path, body, headers["idempotency-key"]) == ("/call", b'{"to":1}', "order 17")


def test_two_workers_with_the_same_order(ledger, monkeypatch):
    gate, sent, blocked, last = threading.Barrier(8), [], [], Ledger._last

    def look_then_wait(db, key):  # without a lock, all eight would now have seen "free"
        found = last(db, key)
        time.sleep(0.05)
        return found

    monkeypatch.setattr(Ledger, "_last", staticmethod(look_then_wait))

    class Slow(httpx.BaseTransport):
        def handle_request(self, request):
            sent.append(1)
            return httpx.Response(200, json={})

    def worker():
        c = client(Ledger(ledger.path), Slow())
        gate.wait()
        try:
            c.post("/call", json={}, headers=named("order 17"))
        except NotSent:
            blocked.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert (len(sent), len(blocked)) == (1, 7)


def test_the_sdk_does_not_mistake_our_stop_for_a_lost_connection():
    assert not issubclass(NotSent, (httpx.ConnectError, httpx.RemoteProtocolError, httpx.TimeoutException))


def test_close_reaches_the_real_transport(ledger):
    provider = Provider()
    client(ledger, provider).close()
    assert provider.closed


def report(path):
    r = subprocess.run([sys.executable, paid_once.__file__, str(path)], capture_output=True, text=True)
    return r.returncode, r.stdout


def test_command_line(ledger, tmp_path):
    assert report(tmp_path / "nothing.db")[0] == 2
    c = client(ledger, Provider((200, {"character-cost": "250"}), 504))
    c.post("/speech", json={})
    assert report(ledger.path)[0] == 0
    c.post("/call", json={}, headers=named("reminder-4411"))
    code, text = report(ledger.path)
    assert code == 1 and "unknown  sent 1" in text and "reminder-4411" in text
    assert text.endswith("2 orders, 250 credits, 1 with an unknown outcome\n")
