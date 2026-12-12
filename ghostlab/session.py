"""Run an agent headlessly: one turn, or a conversation that resumes its session.

A :class:`Session` owns one box (local or OpenShell) for its lifetime, so a
multi-turn conversation keeps both the harness session and the workspace
edits between turns. Every turn leaves a trace on disk::

    <run_dir>/turn-1/prompt.txt  stdout.txt  stderr.txt  answer.md  result.json  files/
                     artifacts/   (the agent's ``artifacts``, when it names any)

and returns a :class:`Result`. Failures are classified rather than raised —
``timed_out``, ``model_unavailable``, ``sandbox_error``, ``harness_error``,
``agent_error`` — so a caller can tell "the agent got it wrong" from "the
infrastructure broke".
"""
from __future__ import annotations

import json
import os
import time
import uuid
import warnings
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from ._util import extract_json, is_excluded, read_json, utc_now, write_json, write_text
from .harnesses import HARNESSES, Invocation
from .sandbox import ALL_ARTIFACTS, PATH_MISSING, Box, Completed, LocalBox, OpenShellBox, SandboxError
from .traces import TOKEN_TRACE_ARTIFACT, TOKEN_TRACE_ENV, TokenTrace

if TYPE_CHECKING:
    from .agent import Agent

COMPLETED = "completed"
STATUSES = (COMPLETED, "agent_error", "timed_out", "model_unavailable", "sandbox_error",
            "harness_error", "output_contract_failed")

# Provider-side failures a harness reports on stderr or in-stream.
_MODEL_OUTAGE = (
    "model not found", "unauthorized", "quota", "rate limit", "usage limit",
    "authentication failed", "no auth", "provider error", "overloaded",
    "service unavailable", "invalid api key", "model is not supported", "is not available",
)


class AgentError(RuntimeError):
    """An agent turn did not complete; ``.result`` holds the full trace."""

    def __init__(self, result: "Result") -> None:
        self.result = result
        super().__init__(f"agent {result.status}: {result.error or 'no detail'} ({result.dir})")


@dataclass
class Result:
    status: str
    answer: str
    dir: Path
    agent: str = ""
    harness: str = ""
    model: str = ""
    turn: int = 1
    session_id: str = ""
    exit_code: int = 0
    duration: float = 0.0
    error: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    builtin_calls: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    missing_artifacts: list[str] = field(default_factory=list)
    started_at: str = ""
    output_errors: dict[str, str] = field(default_factory=dict)
    token_trace: str | None = None
    failure_kind: str = ""
    failure_phase: str = ""
    oom_killed: bool | None = None
    signal: int | None = None
    resource_error: str = ""
    reasoning_content: str = ""

    @property
    def ok(self) -> bool:
        return self.status == COMPLETED

    def check(self) -> "Result":
        """Return self, or raise :class:`AgentError` if the turn did not complete."""
        if not self.ok:
            raise AgentError(self)
        return self

    def json(self) -> Any:
        """The JSON value in the answer (tolerates prose and code fences)."""
        return extract_json(self.answer)

    def load_token_trace(self) -> TokenTrace | None:
        return TokenTrace.load(self.dir / self.token_trace) if self.token_trace else None

    def to_dict(self) -> dict[str, Any]:
        data = {**asdict(self), "dir": str(self.dir)}
        if not self.output_errors:
            data.pop("output_errors")
        for name in ("token_trace", "failure_kind", "failure_phase", "oom_killed", "signal",
                     "resource_error", "reasoning_content"):
            if data[name] is None or data[name] == "":
                data.pop(name)
        return data

    @classmethod
    def load(cls, directory: Path) -> "Result":
        data = read_json(Path(directory) / "result.json")
        return cls(**{**data, "dir": Path(data["dir"])})


def _status(done: Completed, errors: Sequence[str]) -> str:
    if done.timed_out or done.failure_kind == "timed_out":
        return "timed_out"
    if done.failure_kind.startswith("sandbox_"):
        return "sandbox_error"
    if done.failure_kind in ("oom_killed", "cpu_limit", "signal"):
        return "agent_error"
    if done.failure_kind in ("model_unavailable", "harness_error", "agent_error"):
        return done.failure_kind
    if done.exit_code == 127 and "not found" in done.stderr:
        return "harness_error"
    if done.exit_code == 0 and not errors:
        return COMPLETED
    text = " ".join([done.stderr, *errors]).lower()
    return "model_unavailable" if any(s in text for s in _MODEL_OUTAGE) else "agent_error"


def _error(status: str, done: Completed, errors: Sequence[str]) -> str:
    if status == COMPLETED:
        return ""
    if status == "timed_out":
        return "the harness did not finish before the timeout"
    if done.failure_kind == "oom_killed":
        return "the sandbox OOM-kill counter increased during the failed execution"
    if done.failure_kind == "cpu_limit":
        return "the harness received SIGXCPU (CPU time limit)"
    if errors:
        return "; ".join(errors)[:500]
    lines = [line for line in done.stderr.strip().splitlines() if line.strip()]
    return lines[-1][:500] if lines else f"exit code {done.exit_code}"


def _sample_outputs(done: Completed, samples: int) -> list[Completed]:
    if samples == 1:
        return [done]
    streams: list[list[str]] = [[] for _ in range(samples)]
    codes: list[int | None] = [None] * samples
    for line in done.stdout.splitlines(keepends=True):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            event = None
        index = event.get("sample") if isinstance(event, dict) else None
        if type(index) is int and 0 <= index < samples:
            streams[index].append(line)
            if event.get("type") == "sample_end" and type(event.get("exit_code")) is int:
                codes[index] = event["exit_code"]
        else:
            for stream in streams:
                stream.append(line)
    return [
        # A completed choice is independent of failures in subsequent choices.
        Completed(code, "".join(stream), done.stderr,
                  oom_killed=False if done.oom_killed is False else None,
                  resource_error=done.resource_error) if code is not None
        else replace(done, stdout="".join(stream))
        for stream, code in zip(streams, codes)
    ]


class Session:
    """A live conversation with one agent. Use as a context manager."""

    def __init__(self, agent: "Agent", run_dir: Path) -> None:
        self.agent = agent
        self.run_dir = Path(run_dir).expanduser().resolve()
        self.harness = HARNESSES[agent.harness]
        self.sandboxed = agent.sandbox.backend == "openshell"
        self.session_id = ""
        self.turns = 0
        self._base: Invocation | None = None
        self._prepared = False
        self._setup_error: SandboxError | None = None
        self._token_source = ""
        self._box: Box | None = None

    @property
    def box(self) -> Box:
        if self._box is None:
            self._box = self._make_box()
        return self._box

    def _make_box(self) -> Box:
        agent = self.agent
        if not self.sandboxed:
            return LocalBox(agent.sandbox, agent.workspace, self.run_dir)
        egress = self.harness.egress(agent) if agent.sandbox.policy is None else None
        return OpenShellBox(
            agent.sandbox, agent.workspace, self.run_dir,
            mcp_commands=[m.command for m in agent.mcps if m.transport == "stdio"],
            agent_files=self.harness.agent_files(agent), egress=egress, name=agent.name,
        )

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._box is None:
            return
        try:
            self._box.close()
        except (SandboxError, OSError) as exc:
            warnings.warn(f"could not close sandbox: {exc}", RuntimeWarning, stacklevel=2)

    def _prepare(self) -> None:
        if self._setup_error is not None:
            raise self._setup_error
        self.box.start()
        if self._prepared:
            return
        env = {k: os.path.expandvars(v) for k, v in self.agent.env.items()}
        try:
            for index, command in enumerate(self.agent.sandbox.setup_commands, 1):
                done = self.box.run(["/bin/sh", "-c", command], stdin=None, env=env,
                                    timeout=self.agent.sandbox.startup_timeout)
                write_text(self.run_dir / f"setup-{index}.stdout.txt", done.stdout)
                write_text(self.run_dir / f"setup-{index}.stderr.txt", done.stderr)
                if done.exit_code != 0 or done.timed_out:
                    kind = "sandbox_setup_timeout" if done.timed_out else "sandbox_setup_command_failed"
                    detail = (done.stderr or done.stdout).strip()[-500:]
                    raise SandboxError(
                        kind, f"setup command {index} exited with code {done.exit_code}: {detail}",
                        phase="setup", oom_killed=done.oom_killed, signal=done.signal,
                    )
        except SandboxError as exc:
            self._setup_error = exc
            raise
        self._prepared = True

    def send(self, prompt: str, *, collect: Sequence[str] = ()) -> Result:
        """Send one message; the first turn carries the agent's instructions and skills."""
        return self._send(prompt, collect=collect)[0]

    def _send(self, prompt: str, *, collect: Sequence[str] = (),
              samples: int = 1, in_process: bool = False) -> list[Result]:
        if not prompt.strip():
            raise ValueError("the prompt is empty")
        if samples != 1 or in_process:
            from ._openai import configuration

            if (self.agent.harness != "openai-compatible" or self.turns
                    or configuration(self.agent.model, self.agent.options)["tools"]):
                raise ValueError("batch execution requires a fresh tool-free OpenAI-compatible session")
            if in_process and (self.sandboxed or self.agent.options.get("bin")):
                raise ValueError("in-process execution requires local mode without a custom interpreter")
        self.turns += 1
        text = self.harness.prompt(self.agent, prompt) if self.turns == 1 else prompt
        results = []
        started = utc_now()
        for index in range(samples):
            root = self.run_dir if samples == 1 else self.run_dir / f"sample-{index + 1}"
            turn_dir = root / f"turn-{self.turns}"
            write_text(turn_dir / "prompt.txt", text + "\n")
            results.append(Result(
                status="harness_error", answer="", dir=turn_dir, agent=self.agent.name,
                harness=self.agent.harness, model=self.agent.model, turn=self.turns,
                started_at=started,
            ))
        clock = time.monotonic()
        done = Completed(125, "", "")
        phase = "setup"
        failure: SandboxError | None = None
        invocation: Invocation | None = None
        try:
            self._prepare()
            if ALL_ARTIFACTS in self.agent.artifacts:
                self.box.mark()
            if self._base is None:
                self._base = self.harness.invocation(
                    self.agent, workdir=self.box.workdir, inside=self.box.inside,
                    sandboxed=self.sandboxed,
                )
            invocation = (self.harness.resume(self._base, self.session_id, self.sandboxed)
                          if self.session_id else self._base)
            env = {**invocation.env,
                   **{k: os.path.expandvars(v) for k, v in self.agent.env.items()}}
            if self.agent.token_trace:
                self._token_source = f".ghostlab-token-trace-{uuid.uuid4().hex}.json"
                env[TOKEN_TRACE_ENV] = f"{self.box.workdir}/{self._token_source}"
            argv = invocation.argv if invocation.stdin else [*invocation.argv, text]
            if samples > 1:
                argv = [*argv, "--samples", str(samples)]
            phase = "exec"
            if in_process:
                from ._openai import main

                lines: list[str] = []

                def emit(event: dict[str, Any]) -> None:
                    lines.append(json.dumps(event, allow_nan=False) + "\n")

                code = main(argv[2:], prompt=text, workdir=Path(self.box.workdir),
                            env={**os.environ, **env}, emit=emit, timeout=self.agent.timeout)
                done = Completed(code, "".join(lines), "")
            else:
                done = self.box.run(argv, stdin=text if invocation.stdin else None, env=env,
                                    timeout=self.agent.timeout)
        except SandboxError as exc:
            failure = exc
        except OSError as exc:
            failure = SandboxError("sandbox_io_failed", str(exc))
        source = self._token_source
        for index, (result, output) in enumerate(zip(results, _sample_outputs(done, samples))):
            if failure is not None:
                self._sandbox_failure(result, failure, phase)
                result.session_id = self.session_id
            else:
                assert invocation is not None
                if self.agent.token_trace and samples > 1:
                    from ._openai import sample_path

                    self._token_source = str(sample_path(source, index, samples))
                self._finish(result, output, invocation, collect, samples)
            result.exit_code = output.exit_code
            result.duration = round(time.monotonic() - clock, 2)
            write_text(result.dir / "stdout.txt", output.stdout)
            write_text(result.dir / "stderr.txt", output.stderr)
            write_text(result.dir / "answer.md", result.answer + ("\n" if result.answer else ""))
            write_json(result.dir / "result.json", result.to_dict())
        return results

    def _finish(self, result: Result, done: Completed, invocation: Invocation,
                collect: Sequence[str], samples: int) -> None:
        parsed = self.harness.parse(invocation, done.stdout, self.agent)
        done.failure_kind = done.failure_kind or parsed.failure_kind
        if samples == 1:
            self.session_id = self.session_id or parsed.session_id
            result.session_id = self.session_id
        else:
            result.session_id = parsed.session_id
        result.status = _status(done, parsed.errors)
        result.error = _error(result.status, done, parsed.errors)
        if not result.ok:
            result.failure_kind = done.failure_kind or result.status
            result.failure_phase = "exec"
            result.oom_killed, result.signal = done.oom_killed, done.signal
            result.resource_error = done.resource_error
        result.answer = parsed.message
        result.reasoning_content = parsed.reasoning_content
        result.tool_calls, result.builtin_calls = parsed.tool_calls, parsed.builtin_calls
        try:
            for path in collect:
                try:
                    self.box.fetch(path, result.dir / "files" / path)
                    result.files.append(path)
                except SandboxError as exc:
                    if exc.kind == PATH_MISSING:
                        result.error = (result.error + f"; could not collect {path}: {exc.detail}")[:500]
                    else:
                        self._sandbox_failure(result, exc, "fetch")
            self._extract(result, result.dir / "artifacts")
            self._validate_output(result)
            self._capture_token_trace(result)
        except SandboxError as exc:
            self._sandbox_failure(result, exc, "fetch")
        except OSError as exc:
            self._sandbox_failure(result, SandboxError("sandbox_io_failed", str(exc)), "fetch")

    @staticmethod
    def _sandbox_failure(result: Result, exc: SandboxError, phase: str) -> None:
        if not result.failure_kind:
            result.status = "sandbox_error"
            result.failure_kind, result.failure_phase = exc.kind, exc.phase or phase
            result.oom_killed, result.signal = exc.oom_killed, exc.signal
        result.error = (result.error + "; " + str(exc)).lstrip("; ")[:500]

    def _extract(self, result: Result, dest: Path) -> None:
        """Copy the agent's ``artifacts`` out of the box into ``dest``.

        Each path lands at the same relative place under ``dest`` (absolute
        paths without their leading ``/``); ``all`` expands to every workspace
        file created or changed during this turn. A path that does not exist
        is listed in ``result.missing_artifacts`` rather than failing the turn.
        """
        wanted: list[str] = []
        excludes = (*self.agent.artifact_excludes, *(self._base.private_paths if self._base else ()))
        if self.agent.token_trace:
            excludes += (".ghostlab-token-trace-*.json", TOKEN_TRACE_ARTIFACT)
        for path in (*self.agent.artifacts, *self.agent.output_schema):
            if path != ALL_ARTIFACTS:
                wanted.append(path)
                continue
            try:
                wanted += self.box.changed()
            except SandboxError as exc:
                self._sandbox_failure(result, exc, "fetch")
        for path in dict.fromkeys(wanted):
            if is_excluded(path, excludes):
                continue
            name = path.strip("/") or "root"
            try:
                self.box.fetch(path, dest / name, excludes=excludes)
                result.artifacts.append(name)
            except SandboxError as exc:
                if exc.kind != PATH_MISSING:
                    self._sandbox_failure(result, exc, "fetch")
                result.missing_artifacts.append(path)

    def _validate_output(self, result: Result) -> None:
        if not self.agent.output_schema:
            return
        from jsonschema.exceptions import ValidationError
        from referencing.exceptions import Unresolvable

        from .contracts import load_schema

        for name, schema in self.agent.output_schema.items():
            path = result.dir / "artifacts" / name.strip("/")
            try:
                value = read_json(path, strict=True)
                load_schema(schema).validate(value)
            except (OSError, ValueError, ValidationError, Unresolvable) as exc:
                result.output_errors[name] = str(exc)[:1000]
        if result.output_errors:
            if result.ok:
                result.status = "output_contract_failed"
                result.failure_kind, result.failure_phase = "output_contract_failed", "fetch"
            detail = "; ".join(f"{name}: {error}" for name, error in result.output_errors.items())
            result.error = (result.error + "; " + detail).lstrip("; ")[:500]

    def _capture_token_trace(self, result: Result) -> None:
        if not self.agent.token_trace:
            return
        raw = result.dir / "token-trace.raw.json"
        try:
            self.box.fetch(self._token_source, raw)
        except SandboxError as exc:
            if exc.kind != PATH_MISSING:
                self._sandbox_failure(result, exc, "fetch")
            return
        try:
            trace = TokenTrace.load(raw)
        except (ValueError, UnicodeError) as exc:
            if result.ok:
                result.status = "harness_error"
                result.failure_kind, result.failure_phase = "invalid_token_trace", "fetch"
            result.error = (result.error + f"; invalid token trace: {exc}").lstrip("; ")[:500]
            return
        write_json(result.dir / "artifacts" / TOKEN_TRACE_ARTIFACT, trace.to_dict())
        raw.unlink()
        result.token_trace = f"artifacts/{TOKEN_TRACE_ARTIFACT}"
        if TOKEN_TRACE_ARTIFACT not in result.artifacts:
            result.artifacts.append(TOKEN_TRACE_ARTIFACT)
