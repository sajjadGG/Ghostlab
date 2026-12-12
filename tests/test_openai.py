from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghostlab import Agent, Result, Sandbox


@pytest.fixture
def api():
    replies = []
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
            status, payload, headers = replies.pop(0) if replies else (500, {"error": "unexpected request"}, {})
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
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


def response(content="", *, calls=(), finish="stop", **extra):
    return (200, {"choices": [{"message": {"role": "assistant", "content": content,
                                         "tool_calls": list(calls)}, "finish_reason": finish}], **extra}, {})


def call(name, arguments, call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def configured(api, **changes):
    return Agent(harness="openai-compatible", model="test-model", sandbox="local",
                 options={"base_url": api.url}).with_(**changes)


@pytest.mark.parametrize("backend", ["local", "openshell"])
def test_native_harness_runs_tools_and_resumes_without_exporting_state(api, openshell, tmp_path, backend):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "input.txt").write_text("input")
    api.replies.extend([
        response(calls=[
            call("list_files", {}, "list"),
            call("read_file", {"path": "input.txt"}, "read"),
            call("write_file", {"path": "report.json", "content": '{"answer":42}'}, "write"),
            call("run_command", {"command": "printf 'checked'"}, "command"),
        ], finish="tool_calls"),
        response("42"), response("I remember 42"),
    ])
    agent = configured(
        api, workspace=repo, instructions="Be concise.", artifacts=["all"],
        options={"base_url": api.url, "tools": ["list_files", "read_file", "write_file", "run_command"]},
        sandbox=Sandbox(backend=backend, bin=openshell.bin, egress_endpoints=[api.url]),
    )
    with agent.session(tmp_path / "run") as chat:
        first = chat.send("calculate")
        second = chat.send("remember")
    assert first.ok and second.ok, (first.error, second.error)
    assert first.answer == "42" and second.answer == "I remember 42"
    assert first.session_id == second.session_id
    assert [tool["tool"] for tool in first.builtin_calls] == [
        "list_files", "read_file", "write_file", "run_command",
    ]
    assert all(tool["status"] == "completed" for tool in first.builtin_calls)
    assert first.builtin_calls[-1]["result"]["output"] == "checked"
    assert first.artifacts == ["report.json"] and second.artifacts == []
    assert (first.dir / "artifacts/report.json").read_text() == '{"answer":42}'
    assert not (repo / "report.json").exists()
    assert api.requests[0]["path"] == "/v1/chat/completions"
    assert "Be concise." in api.requests[0]["body"]["messages"][0]["content"]
    assert api.requests[1]["body"]["messages"][-1]["role"] == "tool"
    assert api.requests[2]["body"]["messages"][-1] == {"role": "user", "content": "remember"}
    assert len(api.requests[2]["body"]["messages"]) == 8
    assert Result.load(first.dir) == first


@pytest.mark.parametrize("status, payload, expected", [
    (401, {"error": {"message": "bad key"}}, "model_unavailable"),
    (429, {"error": {"message": "quota exceeded"}}, "model_unavailable"),
    (200, b"not json", "harness_error"),
    (200, {"choices": []}, "harness_error"),
    (200, {"choices": [{"message": {"role": "assistant"}}]}, "harness_error"),
    (200, {"choices": [{"message": {"role": "assistant", "content": False}}]}, "harness_error"),
])
def test_provider_and_protocol_failures_are_explicit(api, tmp_path, status, payload, expected):
    api.replies.append((status, payload, {}))
    result = configured(api).run("hello", tmp_path / "run")
    assert result.status == expected
    assert (result.failure_kind, result.failure_phase) == (expected, "exec")
    assert result.error


def test_api_key_is_read_from_environment_and_redirects_are_not_followed(api, tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "test-only-key")
    api.replies.append((307, {"error": "redirect"}, {"Location": api.url + "/other"}))
    agent = configured(api, options={"base_url": api.url, "api_key_env": "TEST_MODEL_KEY"})
    result = agent.run("hello", tmp_path / "run")
    assert result.status == "model_unavailable"
    assert len(api.requests) == 1
    assert api.requests[0]["headers"]["Authorization"] == "Bearer test-only-key"
    assert "test-only-key" not in json.dumps(api.requests[0]["body"])
    assert "test-only-key" not in (result.dir / "stdout.txt").read_text()


@pytest.mark.parametrize("tool, arguments, tools, error", [
    ("write_file", {"path": "../outside.txt", "content": "bad"}, ["write_file"], "inside the workspace"),
    ("write_file", {"path": ".", "content": "bad"}, ["write_file"], "must name a file"),
    ("run_command", {"command": "touch should-not-exist"}, [], "not enabled"),
    ("read_file", {"path": "link"}, ["read_file"], "inside the workspace"),
])
def test_tools_enforce_allowlist_and_workspace_paths(api, tmp_path, tool, arguments, tools, error):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("unchanged")
    (repo / "link").symlink_to(outside)
    api.replies.extend([response(calls=[call(tool, arguments)], finish="tool_calls"), response("blocked")])
    result = configured(api, workspace=repo, options={"base_url": api.url, "tools": tools}).run(
        "go", tmp_path / "run"
    )
    assert result.ok and result.builtin_calls[0]["status"] == "failed"
    assert error in result.builtin_calls[0]["error"]
    assert outside.read_text() == "unchanged"
    assert not (tmp_path / "run/workspace/should-not-exist").exists()
    if not tools:
        assert "tools" not in api.requests[0]["body"]


def test_request_budget_does_not_silently_return_success(api, tmp_path):
    api.replies.extend([response(calls=[call("list_files", {})], finish="tool_calls")] * 2)
    result = configured(api, options={"base_url": api.url, "max_turns": 2}).run("go", tmp_path / "run")
    assert result.status == "agent_error"
    assert "max_turns" in result.error
    assert len(api.requests) == 2 and len(result.builtin_calls) == 2


@pytest.mark.parametrize("exact", [False, True])
def test_only_exact_producer_traces_are_captured(api, tmp_path, exact):
    trace = {"token_ids": [1, 2], "logprobs": [0.0, -0.5], "assistant_mask": [False, True]}
    extra = {"token_trace": trace} if exact else {"logprobs": {"content": [{"token": "hi", "logprob": -0.5}]}}
    api.replies.append(response("hi", **extra))
    result = configured(api, token_trace=True).run("hello", tmp_path / "run")
    assert result.ok, result.error
    if exact:
        assert result.load_token_trace().to_dict() == trace
    else:
        assert result.token_trace is None and "token_trace" not in result.to_dict()


def test_token_budget_keeps_the_partial_answer_but_fails_the_turn(api, tmp_path):
    api.replies.append(response("unfinished", finish="length"))
    result = configured(api).run("go", tmp_path / "run")
    assert result.status == "agent_error"
    assert result.answer == "unfinished" and "max_tokens" in result.error


def test_native_conversation_state_cannot_follow_a_workspace_symlink(api, tmp_path):
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (repo / ".ghostlab").symlink_to(outside, target_is_directory=True)
    result = configured(api, workspace=repo).run("go", tmp_path / "run")
    assert result.status == "harness_error"
    assert "state path must not be a symlink" in result.error
    assert list(outside.iterdir()) == [] and api.requests == []


@pytest.mark.parametrize("size", [65536, 65537])
def test_command_output_reports_the_exact_truncation_boundary(api, tmp_path, size):
    api.replies.extend([
        response(calls=[call("run_command", {"command": f"printf '%{size}s' ''"})], finish="tool_calls"),
        response("done"),
    ])
    result = configured(api, options={"base_url": api.url, "tools": ["run_command"]}).run(
        "go", tmp_path / "run"
    )
    assert result.ok, result.error
    output = result.builtin_calls[0]["result"]
    assert len(output["output"]) == 65536
    assert output["truncated"] is (size > 65536)
