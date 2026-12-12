from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ghostlab import Agent, AgentError, Result, Sandbox
from conftest import FAKE_AGENT


def test_one_task_leaves_a_complete_trace(local_agent: Agent, tmp_path: Path) -> None:
    result = local_agent.with_(instructions="Be brief.").run("say hi json", tmp_path / "run")
    assert result.ok and result.turn == 1
    assert result.json()["echo"] == "say hi json"
    turn = tmp_path / "run" / "turn-1"
    assert result.dir == turn.resolve()
    assert "Be brief." in (turn / "prompt.txt").read_text()
    assert (turn / "answer.md").read_text().strip() == result.answer
    assert Result.load(turn) == result


def test_the_workspace_is_a_private_copy(local_agent: Agent, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("hello")
    agent = local_agent.with_(workspace=repo)
    result = agent.run("write:NOTES.md json", tmp_path / "run", collect=("NOTES.md", "README.md"))
    # The agent runs in a neutral directory: harnesses tell the model their cwd.
    cwd = Path(result.json()["cwd"]).resolve()
    assert cwd.name == "repo" and not cwd.is_relative_to(tmp_path.resolve())
    assert (tmp_path / "run/workspace/NOTES.md").read_text() == "written\n"
    assert not (repo / "NOTES.md").exists()
    assert result.files == ["NOTES.md", "README.md"]
    assert (result.dir / "files/NOTES.md").read_text() == "written\n"


@pytest.mark.parametrize("task, status, error", [
    ("exit:3", "agent_error", "boom"),
    ("quota", "model_unavailable", "rate limit"),
    ("sleep:5", "timed_out", "timeout"),
])
def test_failures_are_classified(local_agent: Agent, tmp_path: Path, task, status, error) -> None:
    result = local_agent.with_(timeout=1).run(task, tmp_path / "run")
    assert result.status == status and error in result.error
    with pytest.raises(AgentError, match=status):
        result.check()


def test_a_missing_binary_is_a_harness_error(tmp_path: Path) -> None:
    agent = Agent(harness="claude", options={"bin": str(tmp_path / "nope")},
                  sandbox=Sandbox(backend="local"))
    assert agent.run("hi", tmp_path / "run").status == "harness_error"


def test_session_resumes_the_harness_conversation(fake_claude: Path, tmp_path: Path) -> None:
    agent = Agent(harness="claude", instructions="Persona: tester.",
                  options={"bin": str(fake_claude)}, sandbox=Sandbox(backend="local"))
    with agent.session(tmp_path / "chat") as chat:
        first = chat.send("hello")
        second = chat.send("again")
    assert first.answer == "echo: hello" and first.session_id == "sess-1"
    assert first.tool_calls[0]["tool"] == "echo"
    assert second.answer == "echo: again (resumed sess-1)" and second.turn == 2
    assert "Persona" not in (tmp_path / "chat/turn-2/prompt.txt").read_text()


def test_openshell_runs_inside_the_sandbox_and_cleans_up(openshell, local_agent: Agent,
                                                         tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    agent = local_agent.with_(workspace=repo, sandbox=Sandbox(bin=openshell.bin, image="base"))
    result = agent.run("write:out.txt json", tmp_path / "run", collect=("out.txt",))
    assert result.ok, result.error
    assert result.json()["cwd"].endswith("/sandbox/repo")
    assert (result.dir / "files/out.txt").read_text() == "written\n"
    create = next(c for c in openshell.calls() if c[:2] == ["sandbox", "create"])
    assert "--no-auto-providers" in create and f"{repo}:/sandbox" in create
    assert f"{FAKE_AGENT.parent}:/sandbox/agent" in create  # the program travels with it
    assert any(c[:2] == ["sandbox", "delete"] for c in openshell.calls())
    assert openshell.boxes() == []
    assert (tmp_path / "run/openshell.log").read_text().strip() == "fake openshell logs"


def test_openshell_failures_are_sandbox_errors(openshell, local_agent: Agent, tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_OPENSHELL_FAIL_CREATE", "1")
    result = local_agent.with_(sandbox=Sandbox(bin=openshell.bin)).run("hi", tmp_path / "run")
    assert result.status == "sandbox_error"
    assert "sandbox_gateway_unavailable" in result.error


def test_openshell_copies_secret_files_outside_the_workspace(openshell, local_agent: Agent,
                                                             tmp_path: Path) -> None:
    secret = tmp_path / "auth.json"
    secret.write_text(json.dumps({"token": "x"}))
    sandbox = Sandbox(bin=openshell.bin, files={"/opt/agent/share/auth.json": secret})
    assert local_agent.with_(sandbox=sandbox).run("hi", tmp_path / "run").ok
    uploads = [c for c in openshell.calls() if c[:2] == ["sandbox", "upload"]]
    assert uploads[0][3:5] == [str(secret), "/opt/agent/share/auth.json"]
    assert ["sandbox", "exec"] == next(c for c in openshell.calls() if "/bin/chmod" in c)[:2]


def test_no_artifacts_are_extracted_by_default(local_agent: Agent, tmp_path: Path) -> None:
    result = local_agent.run("write:out.txt", tmp_path / "run")
    assert result.artifacts == [] and result.missing_artifacts == []
    assert not (result.dir / "artifacts").exists()


def test_artifacts_extract_files_and_folders_and_report_missing(local_agent: Agent,
                                                               tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "guide.md").write_text("guide")
    agent = local_agent.with_(workspace=repo, artifacts=["out.txt", "docs/", "nope.md"])
    result = agent.run("write:out.txt", tmp_path / "run")
    assert result.ok, result.error
    assert result.artifacts == ["out.txt", "docs"]
    assert result.missing_artifacts == ["nope.md"]
    assert (result.dir / "artifacts/out.txt").read_text() == "written\n"
    assert (result.dir / "artifacts/docs/guide.md").read_text() == "guide"
    assert Result.load(result.dir).missing_artifacts == ["nope.md"]


def test_all_artifacts_are_the_files_written_this_turn(fake_claude: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("untouched")
    agent = Agent(harness="claude", options={"bin": str(fake_claude)}, workspace=repo,
                  artifacts="all", sandbox=Sandbox(backend="local"))
    with agent.session(tmp_path / "chat") as chat:
        first = chat.send("write:a.txt")
        second = chat.send("write:b.txt")
    assert first.artifacts == ["a.txt"] and second.artifacts == ["b.txt"]
    assert (second.dir / "artifacts/b.txt").read_text() == "written\n"
    assert not (second.dir / "artifacts/README.md").exists()


def test_openshell_extracts_artifacts_and_reports_missing(openshell, local_agent: Agent,
                                                          tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("untouched")
    sandbox = Sandbox(bin=openshell.bin, image="base")
    agent = local_agent.with_(workspace=repo, sandbox=sandbox, artifacts=["out.txt", "gone.txt"])
    result = agent.run("write:out.txt", tmp_path / "run")
    assert result.ok, result.error
    assert (result.artifacts, result.missing_artifacts) == (["out.txt"], ["gone.txt"])
    assert (result.dir / "artifacts/out.txt").read_text() == "written\n"

    every = agent.with_(artifacts=["all"]).run("write:new.txt", tmp_path / "run2")
    assert every.ok, every.error
    assert every.artifacts == ["new.txt"] and every.missing_artifacts == []


@pytest.mark.parametrize("raw, expected", [
    (None, ()), ("out.txt", ("out.txt",)), (["a", "b", "a"], ("a", "b")), ("all", ("all",)),
])
def test_artifacts_accept_a_path_a_list_or_all(raw, expected) -> None:
    assert Agent(harness="claude", artifacts=raw).artifacts == expected


def test_artifacts_reject_escaping_paths() -> None:
    with pytest.raises(ValueError, match=r"'\.\.'"):
        Agent(harness="claude", artifacts=["../secret"])


@pytest.mark.parametrize("backend", ["local", "openshell"])
def test_setup_runs_once_before_the_first_turn_and_artifact_mark(
    backend, openshell, local_agent: Agent, tmp_path: Path,
) -> None:
    sandbox = Sandbox(backend=backend, bin=openshell.bin,
                      setup_commands=["printf '%s' \"$GREETING\" > ready.txt"])
    agent = local_agent.with_(sandbox=sandbox, env={"GREETING": "ready"}, artifacts=["all"])
    with agent.session(tmp_path / "run") as chat:
        first = chat.send("write:a.txt", collect=["ready.txt"])
        second = chat.send("write:b.txt")
    assert first.ok and second.ok
    assert (first.dir / "files/ready.txt").read_text() == "ready"
    assert first.artifacts == ["a.txt"] and second.artifacts == ["b.txt"]
    assert (tmp_path / "run/setup-1.stderr.txt").read_text() == ""
    if backend == "openshell":
        assert sum("printf '%s' \"$GREETING\" > ready.txt" in call for call in openshell.calls()) == 1


def test_failed_setup_never_runs_the_agent_or_retries_partial_setup(
    local_agent: Agent, tmp_path: Path, calls,
) -> None:
    agent = local_agent.with_(sandbox=Sandbox(
        backend="local", setup_commands=["printf x >> count; echo 'build failed' >&2; exit 3"],
    ))
    with agent.session(tmp_path / "run") as chat:
        first = chat.send("hello")
        second = chat.send("again")
    assert first.status == second.status == "sandbox_error"
    assert "sandbox_setup_command_failed" in first.error
    assert (tmp_path / "run/workspace/count").read_text() == "x"
    assert (tmp_path / "run/setup-1.stderr.txt").read_text() == "build failed\n"
    assert calls() == []


@pytest.mark.parametrize("backend", ["local", "openshell"])
def test_workspace_and_artifact_exclusions_apply_to_nested_directories(
    backend, openshell, tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "src/__pycache__").mkdir(parents=True)
    (repo / "src/__pycache__/old.pyc").write_text("bytecode")
    (repo / "src/input.txt").write_text("input")
    code = (
        "from pathlib import Path; "
        "assert not Path('src/__pycache__').exists(); "
        "Path('out/__pycache__').mkdir(parents=True); "
        "Path('out/empty').mkdir(); "
        "Path('out/__pycache__/new.pyc').write_text('cache'); "
        "Path('out/report.json').write_text('{}'); "
        "Path('out/debug.log').write_text('log')"
    )
    agent = Agent(harness="command", options={"command": [sys.executable, "-c", code]},
                  workspace=repo, artifacts=["out/"], artifact_excludes=["**/__pycache__/**", "*.log"],
                  sandbox=Sandbox(backend=backend, bin=openshell.bin,
                                  workspace_excludes=["__pycache__"]))
    result = agent.run("go", tmp_path / "run")
    assert result.ok, result.error
    output = result.dir / "artifacts/out"
    assert (output / "report.json").read_text() == "{}"
    assert (output / "empty").is_dir()
    assert not (output / "__pycache__/new.pyc").exists()
    assert not (output / "debug.log").exists()
    assert (repo / "src/__pycache__/old.pyc").exists()
    if backend == "openshell":
        downloads = [call[3] for call in openshell.calls() if call[:2] == ["sandbox", "download"]]
        assert not any(path.endswith((".pyc", ".log")) for path in downloads)


def test_all_artifacts_filter_new_bytecode(local_agent: Agent, tmp_path: Path) -> None:
    agent = local_agent.with_(artifacts="all", artifact_excludes="*.pyc")
    result = agent.run("write:cache.pyc write:report.txt", tmp_path / "run")
    assert result.artifacts == ["report.txt"]
    assert result.missing_artifacts == []


@pytest.mark.parametrize("content, expected", [
    ('{"answer":42}', "completed"),
    ('{"answer":"forty-two"}', "output_contract_failed"),
    ("not json", "output_contract_failed"),
    (None, "output_contract_failed"),
])
def test_artifact_contracts_validate_required_outputs(
    local_agent: Agent, tmp_path: Path, content, expected,
) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({
        "$defs": {"answer": {"type": "integer", "minimum": 1}},
        "type": "object", "required": ["answer"],
        "properties": {"answer": {"$ref": "#/$defs/answer"}}, "additionalProperties": False,
    }))
    repo = tmp_path / "repo"
    repo.mkdir()
    if content is not None:
        (repo / "report.json").write_text(content)
    agent = local_agent.with_(workspace=repo, output_schema={"report.json": schema})
    result = agent.run("hello", tmp_path / "run")
    assert result.status == expected, result.error
    assert bool(result.output_errors) == (expected != "completed")
    assert Result.load(result.dir) == result
    if content is not None:
        assert result.artifacts == ["report.json"]
    else:
        assert result.missing_artifacts == ["report.json"]


def test_contracts_preserve_agent_failure_and_never_fetch_remote_refs(
    local_agent: Agent, tmp_path: Path,
) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text('{"$ref":"https://not-a-schema.invalid/schema.json"}')
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "report.json").write_text("{}")
    agent = local_agent.with_(workspace=repo, output_schema={"report.json": schema})
    result = agent.run("exit:3", tmp_path / "run")
    assert result.status == "agent_error"
    assert "Unresolvable" in result.output_errors["report.json"]
