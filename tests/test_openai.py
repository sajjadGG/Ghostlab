from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghostlab import Agent, ConfigError, Result, Sandbox
from ghostlab.cli import main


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


def test_sampling_extras_and_reasoning_survive_the_native_round_trip(api, tmp_path):
    reply = response("42")
    reply[1]["choices"][0]["message"]["reasoning_content"] = "Check the arithmetic."
    api.replies.append(reply)
    result = configured(api, options={
        "base_url": api.url, "tools": [], "seed": 3, "top_p": 0.9, "logprobs": True,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}, "return_token_ids": True},
    }).run("calculate", tmp_path / "run")
    assert result.ok, result.error
    assert result.answer == "42" and result.reasoning_content == "Check the arithmetic."
    assert Result.load(result.dir).reasoning_content == result.reasoning_content
    body = api.requests[0]["body"]
    assert (body["seed"], body["top_p"], body["logprobs"]) == (3, 0.9, True)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["return_token_ids"] is True and "extra_body" not in body
    assert "Check the arithmetic." in (result.dir / "stdout.txt").read_text()


def test_vllm_token_ids_and_sampled_logprobs_form_an_exact_trace(api, tmp_path):
    reply = response("42", prompt_token_ids=[7, 11])
    reply[1]["choices"][0].update(
        token_ids=[7001, 8002],
        logprobs={"content": [{"token": "4", "logprob": -0.25}, {"token": "2", "logprob": -1.5}]},
    )
    api.replies.append(reply)
    result = configured(api, token_trace=True).run("calculate", tmp_path / "run")
    assert result.ok, result.error
    trace = result.load_token_trace()
    assert trace is not None
    assert trace.to_dict() == {
        "token_ids": [7, 11, 7001, 8002],
        "logprobs": [0.0, 0.0, -0.25, -1.5],
        "assistant_mask": [False, False, True, True],
    }


def test_exec_option_overrides_merge_with_the_agent_options(api, tmp_path, capsys):
    config = tmp_path / "agent.json"
    config.write_text(json.dumps(configured(api, options={
        "base_url": "http://127.0.0.1:1/v1", "tools": [], "max_tokens": 8,
    }).to_dict()))
    api.replies.append(response("42"))
    code = main([
        "exec", "--agent", str(config), "calculate", "--json",
        "--run-dir", str(tmp_path / "run"), "--option", f"base_url={api.url}",
        "--option", "temperature=0.7", "--option", "seed=3", "--option", "max_tokens=512",
    ])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["answer"] == "42"
    body = api.requests[0]["body"]
    assert (body["temperature"], body["seed"], body["max_tokens"]) == (0.7, 3, 512)
    assert "tools" not in body


@pytest.mark.parametrize("option", [
    {"seed": True}, {"top_p": 0}, {"top_p": 1.1}, {"logprobs": 1},
    {"extra_body": []}, {"extra_body": {"model": "other"}},
    {"extra_body": {"n": 8}}, {"extra_body": {"value": float("nan")}},
])
def test_invalid_sampling_and_protocol_overrides_are_rejected(api, option):
    with pytest.raises(ConfigError, match=f"options.{next(iter(option))}"):
        configured(api, options={"base_url": api.url, **option})
    assert api.requests == []


def test_reasoning_is_preserved_across_tool_calls_and_reasoning_only_responses(api, tmp_path):
    replies = [
        response(calls=[call("list_files", {})], finish="tool_calls"),
        response("done"), response(None),
    ]
    for reply, reasoning in zip(replies, ("Plan.", "Check.", "Remembered.")):
        reply[1]["choices"][0]["message"]["reasoning_content"] = reasoning
    api.replies.extend(replies)
    with configured(api).session(tmp_path / "run") as session:
        first = session.send("go")
        second = session.send("recall")
    assert first.ok and second.ok
    assert first.reasoning_content == "Plan.\n\nCheck."
    assert second.reasoning_content == "Remembered." and second.answer == ""
    history = api.requests[2]["body"]["messages"]
    assert [message["reasoning_content"] for message in history if message["role"] == "assistant"] == [
        "Plan.", "Check.",
    ]


@pytest.mark.parametrize("mode", ["aligned", "rewritten", "missing"])
def test_native_tool_traces_require_an_exact_complete_prefix(api, tmp_path, mode):
    first = response(calls=[call("list_files", {})], finish="tool_calls", prompt_token_ids=[7, 11])
    first[1]["choices"][0].update(
        token_ids=[20, 21], logprobs={"content": [{"logprob": -0.2}, {"logprob": -0.3}]},
    )
    prompt = [7, 11, 20, 21, 31, 32] if mode != "rewritten" else [99, 31, 32]
    last = response("done", prompt_token_ids=prompt)
    last[1]["choices"][0].update(token_ids=[40], logprobs={"content": [{"logprob": -0.4}]})
    if mode == "missing":
        first[1]["choices"][0].pop("logprobs")
    api.replies.extend([first, last])
    result = configured(api, token_trace=True).run("go", tmp_path / "run")
    assert result.answer == "done" and len(api.requests) == 2
    if mode == "aligned":
        assert result.ok
        assert result.load_token_trace().to_dict() == {
            "token_ids": [7, 11, 20, 21, 31, 32, 40],
            "logprobs": [0.0, 0.0, -0.2, -0.3, 0.0, 0.0, -0.4],
            "assistant_mask": [False, False, True, True, False, False, True],
        }
    elif mode == "rewritten":
        assert result.status == "harness_error" and result.token_trace is None
        assert "do not extend" in result.error
    else:
        assert result.ok and result.token_trace is None
        assert "token data was missing" in (result.dir / "stdout.txt").read_text()


@pytest.mark.parametrize("producer_trace", [False, True])
def test_inconsistent_native_trace_fails_unless_a_complete_producer_trace_exists(
    api, tmp_path, producer_trace,
):
    trace = {"token_ids": [1, 2], "logprobs": [0.0, -0.5], "assistant_mask": [False, True]}
    reply = response("done", prompt_token_ids=[7, 11], **({"token_trace": trace} if producer_trace else {}))
    reply[1]["choices"][0].update(token_ids=[20, 21], logprobs={"content": [{"logprob": -0.2}]})
    api.replies.append(reply)
    result = configured(api, token_trace=True).run("go", tmp_path / "run")
    if producer_trace:
        assert result.ok and result.load_token_trace().to_dict() == trace
    else:
        assert result.status == "harness_error" and result.token_trace is None
        assert "2 token IDs but 1 sampled logprobs" in result.error


def test_exec_applies_harness_and_option_overrides_together(api, tmp_path, capsys):
    config = tmp_path / "agent.json"
    config.write_text(json.dumps(Agent(harness="claude", sandbox="local").to_dict()))
    api.replies.append(response("done"))
    assert main([
        "exec", "--agent", str(config), "go", "--harness", "openai-compatible", "--model", "test-model",
        "--option", f"base_url={api.url}", "--option", "tools=[]", "--option", "logprobs=false",
        "--option", 'extra_body={"chat_template_kwargs":{"enable_thinking":false}}',
        "--run-dir", str(tmp_path / "run"), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["answer"] == "done"
    assert api.requests[0]["body"]["chat_template_kwargs"] == {"enable_thinking": False}
