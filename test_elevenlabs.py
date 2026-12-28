"""The claims in the README, checked against the installed ElevenLabs SDK (2.86.0 or 3.0.0a1)."""
import ast
from pathlib import Path

import pytest

pytest.importorskip("elevenlabs")

import elevenlabs  # noqa: E402

import demo_elevenlabs as demo  # noqa: E402
from paid_once import Ledger  # noqa: E402

THREE = demo.VERSION.startswith("3.")
FORMS, CALL = ("transcribe a file", "dub a video"), "phone a customer"


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    folder = tmp_path_factory.mktemp("demo")
    return demo.run(folder) | {"ledger": Ledger(folder / "calls.db")}


def test_a_phone_call_after_a_504_is_made_twice_and_looks_fine(result):
    assert result["SDK alone", "504", CALL] == (2, "success")


def test_forms_after_a_504(result):
    for name in FORMS:  # 2.86.0 repeats the form without its fields, 3.0 repeats it whole
        assert result["SDK alone", "504", name] == ((2, "success") if THREE else (1, "UnprocessableEntityError"))


def test_a_closed_connection_is_repeated_only_in_three(result):
    for name in (*FORMS, CALL):
        assert result["SDK alone", "closed", name] == ((2, "success") if THREE else (1, "RemoteProtocolError"))


def test_with_paid_once_the_work_is_done_once(result):
    guarded = [v for k, v in result.items() if k[0] == "with PaidOnce"]
    assert len(guarded) == 6 and {jobs for jobs, _ in guarded} == {1}
    assert "success" not in {seen for _, seen in guarded}
    assert {(line.sent, line.state) for line in result["ledger"].statement()} == {(1, "unknown")}


def test_few_methods_take_an_idempotency_key():
    post = keyed = 0
    for path in Path(elevenlabs.__file__).parent.rglob("raw_client.py"):
        for cls in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(cls, ast.ClassDef) or cls.name.startswith("Async"):
                continue
            for method in (m for m in cls.body if isinstance(m, ast.FunctionDef)):
                sends = [k for c in ast.walk(method) if isinstance(c, ast.Call) for k in c.keywords if k.arg == "method" and "POST" in ast.unparse(k.value)]
                post += bool(sends)
                keyed += bool(sends) and any("idempotency" in a.arg for a in [*method.args.args, *method.args.kwonlyargs])
    assert (post, keyed) == ((149, 0) if THREE else (235, 5))
