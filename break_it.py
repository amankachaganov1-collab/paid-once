"""Break the code on purpose, one line at a time, and see whether the tests notice: python break_it.py"""
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).parent
F = "paid_once.py"
MUTANTS = {
    "lost reply is free": ("self.ledger.finish(key, what, UNKNOWN, note=type(e).__name__)", "self.ledger.finish(key, what, REFUSED, note=type(e).__name__)"),
    "lost reply is not written down": ("            self.ledger.finish(key, what, UNKNOWN, note=type(e).__name__)\n", ""),
    "only http errors are caught": ("except BaseException as e:\n            self.ledger", "except httpx.HTTPError as e:\n            self.ledger"),
    "5xx is a refusal": ("UNKNOWN if code >= 500 or code == 408 else", "UNKNOWN if code == 408 else"),
    "408 is a refusal": ("code >= 500 or code == 408", "code >= 500"),
    "500 is a refusal": ("code >= 500 or", "code > 500 or"),
    "refusal blocks": ("else REFUSED\n        self.ledger", "else UNKNOWN\n        self.ledger"),
    "error counts as done": ("DONE if code < 400 else", "DONE if code < 500 else"),
    "no connection blocks": ("except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:", "except httpx.ConnectTimeout as e:"),
    "full pool blocks": ("httpx.ConnectTimeout, httpx.PoolTimeout)", "httpx.ConnectTimeout)"),
    "unknown may be repeated": ("if last in (SENT, UNKNOWN):\n                raise UnknownOutcome", "if last in (SENT,):\n                raise UnknownOutcome"),
    "dead process forgotten": ("if last in (SENT, UNKNOWN):\n                raise UnknownOutcome", "if last in (UNKNOWN,):\n                raise UnknownOutcome"),
    "named order done twice": ("if last == DONE and once:", "if False:"),
    "unnamed order only once": ("if last == DONE and once:", "if last == DONE:"),
    "written down after sending": ("            self._add(db, key, what, SENT)\n", "            pass\n"),
    "name ignored": ("key, what = named or fingerprint(request),", "key, what = fingerprint(request),"),
    "random boundary matters": ('body = body.replace(m.group(1).encode(), b"boundary")', "pass"),
    "address ignored": ("str(request.url).encode(), body", "body"),
    "method ignored": ("[request.method.encode(), str(", "[str("),
    "body ignored": ("str(request.url).encode(), body]", "str(request.url).encode()]"),
    "reading is guarded": ("if not self.guard(request):", "if False:"),
    "nothing is guarded": ("if not self.guard(request):", "if True:"),
    "workers race": ('db.execute("BEGIN IMMEDIATE")', 'db.execute("BEGIN")'),
    "settle anything": ("            if self._last(db, key) not in (SENT, UNKNOWN):\n                raise ValueError", "            if False:\n                raise ValueError"),
    "settle turned around": ("DONE if done else REFUSED, cost=cost", "REFUSED if done else DONE, cost=cost"),
    "settled cost lost": ("cost=cost, note=f", "note=f"),
    "cost lost": ("int(cost) if cost.isdigit() else None", "None"),
    "strange cost crashes": ("int(cost) if cost.isdigit() else None", "int(cost) if cost else None"),
    "first event is the state": ("WHERE l.key = e.key ORDER BY id DESC", "WHERE l.key = e.key ORDER BY id"),
    "our stop looks like a lost connection": ("class NotSent(httpx.TransportError):", "class NotSent(httpx.RemoteProtocolError):"),
    "connection never closed": ("        self.inner.close()\n", "        pass\n"),
    "report never alarms": ("return 1 if waiting else 0", "return 0"),
    "missing ledger looks healthy": ("        return 2\n", "        return 0\n"),
}


def run(item):
    name, change = item
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp) / "repo"
        shutil.copytree(SRC, work, ignore=shutil.ignore_patterns("__pycache__", ".github", ".pytest_cache"))
        if change:
            old, new = change
            text = (work / F).read_text(encoding="utf-8")
            assert text.count(old) == 1, f"{name}: {text.count(old)} matches"
            (work / F).write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "test_paid_once.py"],
                              cwd=work, capture_output=True, text=True, timeout=120)
        return name, done.returncode, (done.stdout.strip().splitlines() or [done.stderr[-200:]])[-1]


if __name__ == "__main__":
    missed = []
    with ThreadPoolExecutor(8) as pool:
        for name, code, last in pool.map(run, [("ORIGINAL", None), *MUTANTS.items()]):
            fine = (code == 0) == (name == "ORIGINAL")
            missed += [] if fine else [name]
            print(f"{'ok    ' if fine else 'MISSED'} {name}: {last}")
    print(f"{len(MUTANTS)} breaks, {len(missed)} missed")
    sys.exit(1 if missed else 0)
