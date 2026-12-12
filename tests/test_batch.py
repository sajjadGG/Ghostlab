from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from ghostlab import Agent, Result, Sandbox
from ghostlab.cli import main


def batch_args(tmp_path, agent, requests, concurrency=2):
    config = tmp_path / "agent.json"
    data = agent.to_dict()
    if agent.sandbox.bin:
        data["sandbox"]["bin"] = agent.sandbox.bin
    config.write_text(json.dumps(data))
    inputs = tmp_path / "requests.jsonl"
    inputs.write_text("".join(json.dumps(request) + "\n" for request in requests))
    return ["batch", "--agent", str(config), "--input", str(inputs),
            "--concurrency", str(concurrency), "--run-dir", str(tmp_path / "run")]


def native_agent(api, **changes):
    return Agent(
        harness="openai-compatible", model="base-model", sandbox="local", token_trace=True,
        artifacts=["all"], options={
            "base_url": api.url, "tools": [], "logprobs": True,
            "extra_body": {"return_token_ids": True},
        },
    ).with_(**changes)


def choice(index, answer, finish="stop"):
    return {
        "index": index,
        "message": {"role": "assistant", "content": answer, "reasoning_content": f"reason-{index}"},
        "finish_reason": finish, "token_ids": [100 + index],
        "logprobs": {"content": [{"token": answer, "logprob": -0.25}]},
    }


def test_native_batch_uses_concurrent_n_requests_without_spawning_processes(
    api, tmp_path, capsys, monkeypatch,
):
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    active = peak = 0

    def reply(body):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait(timeout=5)
            time.sleep(0.05)
            prompt = body["messages"][-1]["content"]
            return 200, {"prompt_token_ids": [7, 11],
                         "choices": [choice(i, f"{prompt}/{i}") for i in reversed(range(body["n"]))]}, {}
        finally:
            with lock:
                active -= 1

    api.replies.extend([reply] * 4)
    monkeypatch.setenv("BATCH_KEY_A", "test-key-a")
    monkeypatch.setenv("BATCH_KEY_B", "test-key-b")
    requests = [
        {"prompt": "left", "n": 3, "run_dir": str(tmp_path / "custom"),
         "options": {"seed": 3, "api_key_env": "BATCH_KEY_A"}},
        {"prompt": "right", "model": "other-model", "n": 3,
         "options": {"seed": 4, "api_key_env": "BATCH_KEY_B"}},
        {"prompt": "third", "n": 3, "options": {"seed": 3, "api_key_env": "BATCH_KEY_A"}},
        {"prompt": "fourth", "model": "other-model", "n": 3,
         "options": {"seed": 4, "api_key_env": "BATCH_KEY_B"}},
    ]
    args = batch_args(tmp_path, native_agent(api), requests)
    before_cwd, before_env = Path.cwd(), dict(os.environ)

    def unexpected_process(*args, **kwargs):
        raise AssertionError("tool-free local API batches must not spawn a process")

    monkeypatch.setattr("subprocess.Popen", unexpected_process)
    assert main(args) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["answer"] for record in records] == [
        f"{request['prompt']}/{index}" for request in requests for index in range(3)
    ]
    assert len(api.requests) == 4 and all(request["body"]["n"] == 3 for request in api.requests)
    assert peak == 2
    assert Path(records[0]["dir"]) == tmp_path / "custom/sample-1/turn-1"
    by_model = {request["body"]["model"]: request for request in api.requests}
    assert by_model["base-model"]["headers"]["Authorization"] == "Bearer test-key-a"
    assert by_model["other-model"]["headers"]["Authorization"] == "Bearer test-key-b"
    assert {request["body"]["seed"] for request in api.requests} == {3, 4}
    assert Path.cwd() == before_cwd and dict(os.environ) == before_env
    for position, record in enumerate(records):
        sample = position % 3
        result = Result.load(Path(record["dir"]))
        assert result.to_dict() == record and result.ok
        assert result.reasoning_content == f"reason-{sample}"
        assert result.artifacts == ["token-trace.json"]
        assert result.load_token_trace().to_dict() == {
            "token_ids": [7, 11, 100 + sample], "logprobs": [0.0, 0.0, -0.25],
            "assistant_mask": [False, False, True],
        }
        assert result.dir.name == "turn-1" and result.dir.parent.name == f"sample-{sample + 1}"
        assert (result.dir / "prompt.txt").read_text().strip() == requests[position // 3]["prompt"]
        assert len((result.dir / "stdout.txt").read_text().splitlines()) >= 2


@pytest.mark.parametrize("backend", ["local", "openshell"])
def test_native_batch_keeps_each_choices_failure_and_partial_trace(
    api, openshell, tmp_path, capsys, monkeypatch, backend,
):
    monkeypatch.setenv("FAKE_OPENSHELL_OOM_KILLS", "0,0")
    agent = native_agent(api, sandbox=Sandbox(
        backend=backend, bin=openshell.bin, egress_endpoints=[api.url],
    ))
    malformed = choice(2, False)
    api.replies.append((200, {"prompt_token_ids": [7, 11], "choices": [
        choice(0, "done"), choice(1, "partial", "length"), malformed,
    ]}, {}))
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 3}])) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["status"] for record in records] == ["completed", "agent_error", "harness_error"]
    assert records[1]["answer"] == "partial" and "max_tokens" in records[1]["error"]
    assert records[1]["token_trace"] == "artifacts/token-trace.json"
    assert records[1]["failure_phase"] == records[2]["failure_phase"] == "exec"
    if backend == "openshell":
        assert records[1]["oom_killed"] is False and records[2]["oom_killed"] is False


def test_native_batch_provider_outage_is_reported_for_every_sample(api, tmp_path, capsys):
    api.replies.append((429, {"error": "quota exceeded"}, {}))
    assert main(batch_args(tmp_path, native_agent(api), [{"prompt": "go", "n": 2}])) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(records) == 2
    assert all(record["status"] == "model_unavailable" for record in records)
    assert all(record["failure_phase"] == "exec" and "HTTP 429" in record["error"] for record in records)


def test_openshell_batch_preserves_the_boundary_setup_and_contracts(api, openshell, tmp_path, capsys):
    schema = tmp_path / "schema.json"
    schema.write_text('{"type":"object","required":["ok"]}')
    agent = native_agent(api, output_schema={"report.json": schema}, sandbox=Sandbox(
        backend="openshell", bin=openshell.bin, egress_endpoints=[api.url],
        setup_commands=["printf '%s' '{\"ok\":true}' > report.json"],
    ))
    api.replies.append((200, {"prompt_token_ids": [7, 11],
                             "choices": [choice(0, "one"), choice(1, "two")]}, {}))
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 2}])) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(records) == 2 and all(record["status"] == "completed" for record in records)
    assert all((Path(record["dir"]) / "artifacts/report.json").read_text() == '{"ok":true}'
               for record in records)
    assert len(api.requests) == 1 and api.requests[0]["body"]["n"] == 2
    assert len([call for call in openshell.calls() if "--samples" in call]) == 1
    assert not openshell.boxes()


def test_other_harnesses_run_independent_samples_and_preserve_failure_status(
    local_agent, calls, tmp_path, capsys,
):
    requests = [{"prompt": "hello", "n": 2}, {"prompt": "exit:4"}]
    assert main(batch_args(tmp_path, local_agent, requests)) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(calls()) == 3
    assert [record["status"] for record in records] == ["completed", "completed", "agent_error"]
    assert len({record["dir"] for record in records}) == 3


@pytest.mark.parametrize("spec", [
    {"prompt": "go", "n": 0}, {"prompt": "go", "n": True}, {"prompt": ""},
    {"prompt": "go", "options": []}, {"prompt": "go", "model": 42},
])
def test_invalid_batch_specs_fail_before_running_anything(api, tmp_path, capsys, spec):
    assert main(batch_args(tmp_path, native_agent(api), [{"prompt": "valid"}, spec])) == 2
    assert api.requests == []
    out, err = capsys.readouterr()
    assert not out and "request 2" in err


@pytest.mark.parametrize("indices", [[0], [0, 0], [0, 2], [0, True]])
def test_native_batch_rejects_missing_or_ambiguous_choices(api, tmp_path, capsys, indices):
    api.replies.append((200, {"choices": [choice(index, "answer") for index in indices]}, {}))
    assert main(batch_args(tmp_path, native_agent(api), [{"prompt": "go", "n": 2}])) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(records) == 2 and all(record["status"] == "harness_error" for record in records)
    assert all("uniquely indexed choices" in record["error"] for record in records)


def test_native_batch_does_not_assign_one_producer_trace_to_multiple_samples(api, tmp_path, capsys):
    api.replies.append((200, {
        "choices": [choice(0, "one"), choice(1, "two")],
        "token_trace": {"token_ids": [1], "logprobs": [-0.2], "assistant_mask": [True]},
    }, {}))
    assert main(batch_args(tmp_path, native_agent(api), [{"prompt": "go", "n": 2}])) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(record["status"] == "harness_error" and "ambiguous" in record["error"] for record in records)
    assert all("token_trace" not in record for record in records)


@pytest.mark.parametrize("custom_interpreter", [False, True])
def test_single_sample_fast_path_respects_an_explicit_interpreter(
    api, tmp_path, capsys, monkeypatch, custom_interpreter,
):
    from ghostlab import sandbox

    monkeypatch.setenv("BATCH_KEY_VALUE", "test-only-key")
    monkeypatch.delenv("BATCH_AUTH", raising=False)
    agent = native_agent(api, env={"BATCH_AUTH": "${BATCH_KEY_VALUE}"})
    agent = agent.with_(options={**agent.options, "api_key_env": "BATCH_AUTH"})
    if custom_interpreter:
        agent = agent.with_(options={**agent.options, "bin": sys.executable})
    invocations = []
    original = sandbox._subprocess

    def run(argv, **kwargs):
        invocations.append(argv)
        return original(argv, **kwargs)

    monkeypatch.setattr(sandbox, "_subprocess", run)
    api.replies.append((200, {"choices": [choice(0, "done")]}, {}))
    assert main(batch_args(tmp_path, agent, [{"prompt": "go"}])) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["answer"] == "done"
    assert api.requests[0]["headers"]["Authorization"] == "Bearer test-only-key"
    assert "n" not in api.requests[0]["body"]
    assert len(invocations) == int(custom_interpreter)
    assert Path(record["dir"]).parent.name == "request-000001"


def test_batch_preserves_agent_runtime_environment_without_mutating_the_host(
    api, tmp_path, capsys, monkeypatch,
):
    monkeypatch.setenv("no_proxy", "*")
    agent = native_agent(api, env={"http_proxy": api.url, "no_proxy": ""})
    agent = agent.with_(options={**agent.options, "base_url": "http://127.0.0.1:1/v1"})
    api.replies.append((200, {"choices": [choice(0, "one"), choice(1, "two")]}, {}))
    before = dict(os.environ)
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 2}])) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2
    assert api.requests[0]["path"] == "http://127.0.0.1:1/v1/chat/completions"
    assert api.requests[0]["body"]["n"] == 2
    assert dict(os.environ) == before


def test_tool_enabled_batch_uses_independent_workspaces_not_native_n(api, tmp_path, capsys):
    agent = native_agent(api)
    agent = agent.with_(options={**agent.options, "tools": ["read_file"]})
    api.replies.extend([(200, {"choices": [choice(0, "done")]}, {})] * 2)
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 2}])) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(api.requests) == 2 and all("n" not in request["body"] for request in api.requests)
    assert len(records) == 2
    assert all((Path(record["dir"]).parent / "workspace").is_dir() for record in records)


@pytest.mark.parametrize("limiter", ["request", "turn"])
def test_native_batch_deadlines_interrupt_trickling_responses(api, tmp_path, capsys, limiter):
    disconnected = threading.Event()

    def trickle(output):
        try:
            until = time.monotonic() + 3
            while time.monotonic() < until:
                output.write(b" ")
                time.sleep(0.01)
            output.write(json.dumps({"choices": [choice(0, "late"), choice(1, "late")]}).encode())
        finally:
            disconnected.set()

    api.replies.append((200, trickle, {}))
    agent = native_agent(api, timeout=1 if limiter == "turn" else 5)
    agent = agent.with_(options={**agent.options, "request_timeout": 0.15 if limiter == "request" else 5})
    start = time.monotonic()
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 2}])) == 1
    elapsed = time.monotonic() - start
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    expected = "timed_out" if limiter == "turn" else "model_unavailable"
    assert len(records) == 2 and all(record["status"] == expected for record in records)
    assert all(record["failure_phase"] == "exec" for record in records)
    assert elapsed < 2
    assert disconnected.wait(timeout=1)


@pytest.mark.parametrize("layout", ["same", "parent-first", "child-first", "symlink"])
def test_batch_rejects_overlapping_directories_before_execution(api, tmp_path, capsys, layout):
    directory = tmp_path / "shared"
    other = directory / "child" if layout in ("parent-first", "child-first") else directory
    if layout == "symlink":
        other = tmp_path / "alias"
        other.symlink_to(directory, target_is_directory=True)
    paths = [directory, other] if layout != "child-first" else [other, directory]
    requests = [{"prompt": "go", "run_dir": str(path)} for path in paths]
    assert main(batch_args(tmp_path, native_agent(api), requests)) == 2
    out, err = capsys.readouterr()
    assert not out and "run_dir overlaps another request" in err
    assert api.requests == []


def test_batch_does_not_overwrite_existing_results(api, tmp_path, capsys):
    directory = tmp_path / "existing"
    directory.mkdir()
    sentinel = directory / "keep.txt"
    sentinel.write_text("unchanged")
    requests = [{"prompt": "go", "run_dir": str(directory)}]
    assert main(batch_args(tmp_path, native_agent(api), requests)) == 2
    assert "run_dir must be absent or empty" in capsys.readouterr().err
    assert sentinel.read_text() == "unchanged" and api.requests == []


def test_shared_setup_failure_is_persisted_for_every_sample(api, tmp_path, capsys):
    agent = native_agent(api, sandbox=Sandbox(backend="local", setup_commands=["exit 7"]))
    assert main(batch_args(tmp_path, agent, [{"prompt": "go", "n": 2}])) == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(records) == 2 and all(record["status"] == "sandbox_error" for record in records)
    assert all(record["failure_phase"] == "setup" for record in records)
    assert all(Result.load(Path(record["dir"])).to_dict() == record for record in records)
    assert api.requests == []
