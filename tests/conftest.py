from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghostlab import Agent, Sandbox

FAKES = Path(__file__).parent / "fakes"
FAKE_AGENT = FAKES / "fake_agent.py"


def executable(path: Path, script: Path) -> Path:
    """A shell wrapper so a harness `bin` can point at a Python fake."""
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def local_agent() -> Agent:
    """A `command`-harness agent that runs the fake CLI on the host."""
    return Agent(harness="command", name="fake",
                 options={"command": [sys.executable, str(FAKE_AGENT)]},
                 sandbox=Sandbox(backend="local"), timeout=30)


@pytest.fixture
def fake_claude(tmp_path: Path) -> Path:
    return executable(tmp_path / "claude", FAKE_AGENT)


@pytest.fixture
def openshell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "openshell-state"
    monkeypatch.setenv("FAKE_OPENSHELL_ROOT", str(root))
    binary = executable(tmp_path / "openshell", FAKES / "fake_openshell.py")

    class Fake:
        bin = str(binary)

        @staticmethod
        def calls() -> list[list[str]]:
            path = root / "calls.jsonl"
            lines = path.read_text().splitlines() if path.exists() else []
            return [json.loads(line) for line in lines]

        @staticmethod
        def boxes() -> list[Path]:
            return list((root / "boxes").iterdir()) if (root / "boxes").exists() else []

    return Fake()


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Counts fake-agent invocations (one line per call)."""
    path = tmp_path / "agent-calls.txt"
    monkeypatch.setenv("FAKE_CALLS", str(path))
    return lambda: path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def api():
    replies = []
    requests = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
                reply = replies.pop(0) if replies else (500, {"error": "unexpected request"}, {})
            status, payload, headers = reply(body) if callable(reply) else reply
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                if callable(payload):
                    payload(self.wfile)
                else:
                    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                    self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # timeout tests deliberately disconnect before the response

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/v1",
                              replies=replies, requests=requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
