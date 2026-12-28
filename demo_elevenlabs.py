"""One call in your code, one lost reply. How many times is the work done? python demo_elevenlabs.py

The SDK is the real one from PyPI. The provider is a local stand-in: it does the work, charges 100 made-up credits, and
loses the first reply. Whether ElevenLabs charges for a request whose reply is lost, I do not know.
"""

import importlib.metadata
import re
import socket
import sys
import tempfile
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import elevenlabs.core.http_client as sdk_http
import httpx
from elevenlabs import ElevenLabs

from paid_once import Ledger, PaidOnce, intent

PRICE = 100
VERSION = importlib.metadata.version("elevenlabs")
AUDIO = b"RIFF" + bytes(2000)
ANSWERS = {
    "/v1/speech-to-text": b'{"language_code": "en", "language_probability": 1, "text": "hello", "words": []}',
    "/v1/dubbing": b'{"dubbing_id": "d1", "expected_duration_sec": 1}',
    "/v1/convai/twilio/outbound-call": b'{"success": true, "message": "ok", "conversation_id": "c1", "callSid": "s1"}',
}


class Provider(BaseHTTPRequestHandler):
    """Does the work first and answers second, like any real server."""

    protocol_version = "HTTP/1.1"
    jobs: list[str] = []
    refused = 0
    lose: str | None = None  # how the next reply gets lost: "closed" or "504"

    def do_POST(self):
        body = b""
        if "chunked" in self.headers.get("Transfer-Encoding", ""):
            while size := int(self.rfile.readline().strip() or b"0", 16):
                body += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        else:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))

        form = "multipart" in self.headers.get("Content-Type", "")
        if form and not re.search(rb'name="(model_id|target_lang)"', body):  # the form fields are gone
            Provider.refused += 1
            return self.reply(422, b'{"detail": [{"loc": ["body", "model_id"], "msg": "Field required"}]}')

        Provider.jobs.append(self.path)
        lose, Provider.lose = Provider.lose, None
        if lose == "closed":
            self.close_connection = True
            return self.connection.shutdown(socket.SHUT_RDWR)
        if lose == "504":
            return self.reply(504, b"{}")
        self.reply(200, ANSWERS[self.path], **{"character-cost": str(PRICE), "request-id": f"r{len(Provider.jobs)}"})

    def reply(self, code: int, body: bytes, **headers: str) -> None:
        self.send_response(code)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(body)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def calls(client: ElevenLabs) -> dict[str, Callable[..., object]]:
    agents = client.conversational_ai if hasattr(client, "conversational_ai") else client.agents  # renamed in 3.0
    return {
        "transcribe a file": lambda **kw: client.speech_to_text.convert(model_id="scribe_v2", file=AUDIO, **kw),
        "dub a video": lambda **kw: client.dubbing.create(file=AUDIO, target_lang="de", **kw),
        "phone a customer": lambda **kw: agents.twilio.outbound_call(
            agent_id="a", agent_phone_number_id="p", to_number="+10000000000", **kw),
    }


def order(call: Callable[..., object], lose: str, **kw: object) -> tuple[int, str]:
    """One call in the customer's code. Returns how often the work was done and what the code saw."""
    Provider.jobs, Provider.lose = [], lose
    try:
        call(**kw)
        seen = "success"
    except Exception as e:
        seen = type(e).__name__
    return len(Provider.jobs), seen


def run(folder: Path) -> dict[tuple[str, str, str], tuple[int, str]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url, out = f"http://127.0.0.1:{server.server_port}", {}
    ledger = Ledger(folder / "calls.db")
    try:
        with patch.object(sdk_http.time, "sleep"):  # skip the waiting between retries, not the retries
            for lose in ("closed", "504"):
                for name, call in calls(ElevenLabs(api_key="demo", base_url=url)).items():
                    out["SDK alone", lose, name] = order(call, lose)
                with httpx.Client(transport=PaidOnce(ledger)) as http:
                    for name, call in calls(ElevenLabs(api_key="demo", base_url=url, httpx_client=http)).items():
                        out["with PaidOnce", lose, name] = order(call, lose, request_options=intent(f"{name}, order 17, {lose}"))
    finally:
        server.shutdown()
        server.server_close()
    return out


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        results = run(Path(tmp))
        print(f"elevenlabs {VERSION}: one call in your code, the first reply is lost\n")
        for lose, title in (("closed", "connection closed without a reply"), ("504", "gateway answers 504")):
            print(f"{title:<36}{'SDK alone':<32}with PaidOnce")
            for name in ("transcribe a file", "dub a video", "phone a customer"):
                cells = [f"done {n}x, {seen}" for n, seen in (results["SDK alone", lose, name], results["with PaidOnce", lose, name])]
                print(f"  {name:<34}{cells[0]:<32}{cells[1]}")
            print()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
