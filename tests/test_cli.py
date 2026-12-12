from __future__ import annotations

import json
import sys
from pathlib import Path

from conftest import FAKE_AGENT
from ghostlab import TokenTrace
from ghostlab.cli import main


def agent_file(tmp_path: Path) -> Path:
    path = tmp_path / "fake.yaml"
    path.write_text(json.dumps({
        "harness": "command", "options": {"command": [sys.executable, str(FAKE_AGENT)]},
        "sandbox": {"backend": "local"},
    }))
    return path


def test_exec_prints_the_answer(tmp_path: Path, capsys) -> None:
    code = main(["exec", "--agent", str(agent_file(tmp_path)), "hello there",
                 "--run-dir", str(tmp_path / "run")])
    out, err = capsys.readouterr()
    assert code == 0 and out.strip() == "echo: hello there"
    assert "[completed]" in err
    assert main(["exec", "--agent", str(agent_file(tmp_path)), "exit:4",
                 "--run-dir", str(tmp_path / "r2"), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "agent_error"


def test_exec_reports_config_errors(tmp_path: Path, capsys) -> None:
    assert main(["exec", "--agent", str(tmp_path / "missing.yaml"), "hi"]) == 2
    assert "agent config not found" in capsys.readouterr().err


def test_run_resume_and_status(tmp_path: Path, capsys) -> None:
    pipeline = tmp_path / "pipe.py"
    pipeline.write_text(
        "from ghostlab import Pipeline, stage\n"
        "@stage\n"
        "def scale(ctx, item):\n"
        "    return item['n'] * ctx.params['factor']\n"
        "pipeline = Pipeline('scale', [scale], params={'factor': 2})\n"
    )
    inputs = tmp_path / "items.jsonl"
    inputs.write_text('{"id": "a", "n": 1}\n{"id": "b", "n": 5}\n')
    run_dir = tmp_path / "run"
    args = ["run", str(pipeline), "--run-dir", str(run_dir)]
    assert main([*args, "--input", str(inputs), "--param", "factor=3"]) == 0
    assert (run_dir / "results.jsonl").read_text().split() == ["3", "15"]
    assert main([*args, "--param", "factor=3"]) == 0  # resume with recorded inputs
    capsys.readouterr()
    assert main(["status", str(run_dir)]) == 0
    assert " 2 cached" in capsys.readouterr().out
    assert main(args) == 0  # a changed param recomputes
    assert (run_dir / "results.jsonl").read_text().split() == ["2", "10"]
    assert main(["run", f"{pipeline}:nope", "--run-dir", str(run_dir)]) == 2


def test_exec_extracts_artifacts_and_reports_missing(tmp_path: Path, capsys) -> None:
    code = main(["exec", "--agent", str(agent_file(tmp_path)), "write:out.txt",
                 "--artifact", "out.txt", "--artifact", "missing.txt",
                 "--run-dir", str(tmp_path / "run")])
    err = capsys.readouterr().err
    assert code == 0 and "missing artifacts: missing.txt" in err
    assert (tmp_path / "run/turn-1/artifacts/out.txt").read_text() == "written\n"


def test_exec_json_exposes_the_standard_token_trace(tmp_path: Path, capsys) -> None:
    trace = {"token_ids": [1, 2], "logprobs": [0.0, -0.5], "assistant_mask": [False, True]}
    program = ("import os,json\nfrom pathlib import Path\n"
               f"Path(os.environ['GHOSTLAB_TOKEN_TRACE_PATH']).write_text(json.dumps({trace!r}))\n"
               "print('answer')\n")
    config = agent_file(tmp_path)
    config.write_text(json.dumps({
        "harness": "command", "sandbox": "local", "token_trace": True,
        "options": {"command": [sys.executable, "-c", program]},
    }))
    assert main(["exec", "--agent", str(config), "go", "--json",
                 "--run-dir", str(tmp_path / "run")]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed" and result["artifacts"] == ["token-trace.json"]
    assert TokenTrace.load(Path(result["dir"]) / result["token_trace"]).to_dict() == trace


def test_exec_json_classifies_contract_failures(tmp_path: Path, capsys) -> None:
    config = agent_file(tmp_path)
    data = json.loads(config.read_text())
    (tmp_path / "schema.json").write_text('{"type":"object"}')
    config.write_text(json.dumps({**data, "output_schema": {"required.json": "schema.json"}}))
    assert main(["exec", "--agent", str(config), "go", "--json",
                 "--run-dir", str(tmp_path / "run")]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["failure_phase"]) == ("output_contract_failed", "fetch")
    assert "required.json" in result["output_errors"]


def test_exec_rejects_unsupported_search_before_starting(tmp_path: Path, capsys) -> None:
    config = agent_file(tmp_path)
    config.write_text(json.dumps({"harness": "copilot", "web_search": True}))
    assert main(["exec", "--agent", str(config), "go"]) == 2
    assert "headless web search" in capsys.readouterr().err
