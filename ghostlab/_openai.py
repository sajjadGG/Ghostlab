"""A stdlib-only Chat Completions tool loop, also runnable inside an uninstalled sandbox."""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

if __package__:
    from ._util import network_endpoint, read_json, write_json
else:
    from _util import network_endpoint, read_json, write_json

MAX_TOOL_OUTPUT = 65536
Emitter = Callable[[dict[str, Any]], None]
TOOL_SPECS = {
    "read_file": ("Read a UTF-8 file in the workspace.", {"path": "string"}, ["path"]),
    "write_file": ("Write a UTF-8 file in the workspace.",
                   {"path": "string", "content": "string"}, ["path", "content"]),
    "list_files": ("List one workspace directory.", {"path": "string"}, []),
    "run_command": ("Run a shell command in the workspace.", {"command": "string"}, ["command"]),
}


def configuration(model: str, options: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(model, str) or not model.strip():
        raise ValueError("openai-compatible needs a model")
    if not isinstance(options, Mapping):
        raise ValueError("openai-compatible options must be a mapping")
    allowed = {"base_url", "api_key_env", "tools", "max_turns", "max_tokens",
               "request_timeout", "temperature", "seed", "top_p", "logprobs",
               "extra_body", "bin", "extra_args"}
    unknown = set(options) - allowed
    if unknown:
        raise ValueError(f"unknown openai-compatible option(s): {', '.join(sorted(unknown))}")
    if options.get("extra_args"):
        raise ValueError("openai-compatible uses options, not options.extra_args")
    base_url = options.get("base_url", "")
    network_endpoint(base_url)
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or parsed.query or parsed.fragment:
        raise ValueError("options.base_url needs an HTTP(S) URL without a query or fragment")
    key_env = options.get("api_key_env", "")
    if not isinstance(key_env, str) or (key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env)):
        raise ValueError("options.api_key_env must name an environment variable")
    tools = options.get("tools", ["read_file", "list_files"])
    if isinstance(tools, str):
        tools = [tools]
    if not isinstance(tools, (list, tuple)) or any(
        not isinstance(tool, str) or tool not in TOOL_SPECS for tool in tools
    ):
        raise ValueError(f"options.tools must contain only: {', '.join(TOOL_SPECS)}")
    config: dict[str, Any] = {
        "model": model, "base_url": base_url.rstrip("/"), "api_key_env": key_env,
        "tools": list(dict.fromkeys(tools)),
    }
    for key, default in (("max_turns", 16), ("max_tokens", 4096)):
        value = options.get(key, default)
        if type(value) is not int or value <= 0:
            raise ValueError(f"options.{key} must be a positive integer")
        config[key] = value
    timeout = options.get("request_timeout", 60)
    try:
        valid_timeout = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_timeout = False
    if not valid_timeout:
        raise ValueError("options.request_timeout must be a positive finite number")
    config["request_timeout"] = timeout
    if "temperature" in options:
        temperature = options["temperature"]
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
            raise ValueError("options.temperature must be between 0 and 2")
        config["temperature"] = temperature
    if "seed" in options:
        if type(options["seed"]) is not int:
            raise ValueError("options.seed must be an integer")
        config["seed"] = options["seed"]
    if "top_p" in options:
        top_p = options["top_p"]
        if type(top_p) not in (int, float) or not 0 < top_p <= 1:
            raise ValueError("options.top_p must be greater than 0 and at most 1")
        config["top_p"] = top_p
    if "logprobs" in options:
        if type(options["logprobs"]) is not bool:
            raise ValueError("options.logprobs must be a boolean")
        config["logprobs"] = options["logprobs"]
    if "extra_body" in options:
        extra = options["extra_body"]
        if not isinstance(extra, Mapping) or any(not isinstance(key, str) for key in extra):
            raise ValueError("options.extra_body must be a mapping with string keys")
        reserved = {"model", "messages", "tools", "tool_choice", "stream", "n",
                    "max_tokens", "temperature", "seed", "top_p", "logprobs"}
        if reserved.intersection(extra):
            raise ValueError("options.extra_body cannot override managed request fields: "
                             + ", ".join(sorted(reserved.intersection(extra))))
        try:
            json.dumps(dict(extra), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"options.extra_body must contain JSON values: {exc}") from exc
        config["extra_body"] = dict(extra)
    return config


class RunError(RuntimeError):
    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _emit(event: dict[str, Any]) -> None:
    print(json.dumps(event, allow_nan=False), flush=True)


class _RequestDeadline:
    """Interrupt a slow response, not just a socket that stops sending bytes."""

    def __init__(self, timeout: float) -> None:
        self.end = time.monotonic() + timeout
        self.lock = threading.Lock()
        self.sockets: list[socket.socket] = []
        self.timer = threading.Timer(timeout, self._expire)

    def __enter__(self) -> "_RequestDeadline":
        self.timer.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.timer.cancel()
        self.timer.join()
        for connection in self.sockets:
            connection.close()

    def _expire(self) -> None:
        with self.lock:
            for connection in self.sockets:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # an already disconnected socket needs no interruption

    def _connect(self, *args: Any, **kwargs: Any) -> socket.socket:
        connection = socket.create_connection(*args, **kwargs)
        with self.lock:
            if time.monotonic() >= self.end:
                connection.close()
                raise TimeoutError("request deadline exceeded")
            # A duplicate owns the descriptor even after http.client closes its
            # socket while the response file is still being read (including TLS).
            self.sockets.append(connection.dup())
        return connection

    def connection(self, cls: type[HTTPConnection], *args: Any, **kwargs: Any) -> HTTPConnection:
        connection = cls(*args, **kwargs)
        connection._create_connection = self._connect
        return connection

    def opener(self):
        deadline = self

        class HTTP(HTTPHandler):
            def http_open(self, request):
                return self.do_open(partial(deadline.connection, HTTPConnection), request)

        class HTTPS(HTTPSHandler):
            def https_open(self, request):
                return self.do_open(partial(deadline.connection, HTTPSConnection), request,
                                    context=self._context)

        return build_opener(_NoRedirect(), HTTP(), HTTPS())


def _request(config: Mapping[str, Any], messages: list[dict[str, Any]], *,
             env: Mapping[str, str], samples: int = 1, deadline: float | None = None) -> dict[str, Any]:
    body = {key: config[key] for key in
            ("model", "max_tokens", "temperature", "seed", "top_p", "logprobs") if key in config}
    body.update(config.get("extra_body", {}))
    body.update(messages=messages, stream=False)
    if samples > 1:
        body["n"] = samples
    if config["tools"]:
        body["tools"] = [
            {"type": "function", "function": {
                "name": name, "description": TOOL_SPECS[name][0],
                "parameters": {"type": "object",
                               "properties": {key: {"type": kind} for key, kind in TOOL_SPECS[name][1].items()},
                               "required": TOOL_SPECS[name][2], "additionalProperties": False},
            }}
            for name in config["tools"]
        ]
    headers = {"Content-Type": "application/json"}
    if config["api_key_env"]:
        key = env.get(config["api_key_env"])
        if not key:
            raise RunError("harness_error", f"missing API key environment variable: {config['api_key_env']}")
        headers["Authorization"] = f"Bearer {key}"
    request = Request(config["base_url"] + "/chat/completions",
                      data=json.dumps(body, allow_nan=False).encode(), headers=headers, method="POST")
    remaining = deadline - time.monotonic() if deadline is not None else math.inf
    timeout = min(config["request_timeout"], remaining)
    timeout_kind = "timed_out" if remaining <= config["request_timeout"] else "model_unavailable"
    if timeout <= 0:
        raise RunError(timeout_kind, "the runner exceeded its turn timeout")
    with _RequestDeadline(timeout) as budget:
        try:
            try:
                with budget.opener().open(request, timeout=timeout) as response:
                    data = json.load(response)
            except HTTPError as exc:
                with exc:
                    detail = exc.read(4096).decode("utf-8", errors="replace")
                raise RunError("model_unavailable", f"provider error (HTTP {exc.code}): {detail}") from exc
        except (OSError, HTTPException, ValueError, RunError) as exc:
            if time.monotonic() >= budget.end:
                raise RunError(timeout_kind, "provider request deadline exceeded") from exc
            if isinstance(exc, (OSError, HTTPException)):
                raise RunError("model_unavailable", f"provider error: {exc}") from exc
            raise
        if time.monotonic() >= budget.end:
            raise RunError(timeout_kind, "provider request deadline exceeded")
    if not isinstance(data, dict):
        raise ValueError("the provider response must be a JSON object")
    if "error" in data:
        raise RunError("model_unavailable", f"provider error: {data['error']}")
    return data


def _workspace_path(value: str, root: Path) -> Path:
    root = root.resolve()
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError("tool paths must remain inside the workspace")
    return path


def _tool(name: str, args: Mapping[str, Any], enabled: list[str], *,
          workdir: Path, env: Mapping[str, str]) -> tuple[Any, str]:
    if name not in enabled:
        raise ValueError(f"tool is not enabled: {name}")
    _, properties, required = TOOL_SPECS[name]
    if set(args) - set(properties) or not set(required).issubset(args):
        raise ValueError(f"invalid arguments for {name}")
    if any(not isinstance(value, str) for value in args.values()):
        raise ValueError("tool argument values must be strings")
    if name == "read_file":
        with _workspace_path(args["path"], workdir).open(encoding="utf-8") as handle:
            text = handle.read(MAX_TOOL_OUTPUT + 1)
        return {"text": text[:MAX_TOOL_OUTPUT], "truncated": len(text) > MAX_TOOL_OUTPUT}, ""
    if name == "write_file":
        path = _workspace_path(args["path"], workdir)
        if path.is_dir():
            raise ValueError("write_file path must name a file")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args["content"], encoding="utf-8")
        return {"path": args["path"], "written": True}, ""
    if name == "list_files":
        entries = list(itertools.islice(_workspace_path(args.get("path", "."), workdir).iterdir(), 201))
        names = sorted(p.name + ("@" if p.is_symlink() else "/" if p.is_dir() else "") for p in entries[:200])
        return {"entries": names, "truncated": len(entries) > 200}, ""
    if not args["command"].strip():
        raise ValueError("command must not be empty")
    with subprocess.Popen(["/bin/sh", "-c", args["command"]],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          cwd=workdir, env=env) as process:
        assert process.stdout is not None
        output = process.stdout.read(MAX_TOOL_OUTPUT)
        truncated = False
        while process.stdout.read(MAX_TOOL_OUTPUT):
            truncated = True
        code = process.wait()
    return {"exit_code": code, "output": output.decode("utf-8", errors="replace"),
            "truncated": truncated}, f"command exited with code {code}" if code else ""


def _tool_call(call: Mapping[str, Any], enabled: list[str], *,
               workdir: Path, env: Mapping[str, str], emit: Emitter) -> dict[str, Any]:
    function = call.get("function")
    if (not isinstance(function, dict) or not isinstance(function.get("name"), str)
            or not isinstance(call.get("id"), str) or not call["id"]):
        raise ValueError("invalid tool call in provider response")
    name, arguments = function["name"], function.get("arguments")
    result: Any = None
    error = ""
    try:
        if not isinstance(arguments, str):
            raise ValueError("tool arguments must be a JSON string")
        arguments = json.loads(arguments)
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be a JSON object")
        result, error = _tool(name, arguments, enabled, workdir=workdir, env=env)
    except (OSError, ValueError) as exc:
        error = str(exc)
    emit({"type": "tool", "name": name, "arguments": arguments, "result": result, "error": error})
    return {"role": "tool", "tool_call_id": call["id"],
            "content": json.dumps({"result": result, "error": error}, allow_nan=False)}


def _native_trace(response: Mapping[str, Any], choice: Mapping[str, Any],
                  previous: dict[str, list[Any]] | None) -> dict[str, list[Any]] | None:
    prompt, tokens, probabilities = (response.get("prompt_token_ids"), choice.get("token_ids"),
                                     choice.get("logprobs"))
    if prompt is None or tokens is None or probabilities is None:
        return None
    if not isinstance(prompt, list) or not isinstance(tokens, list) or not isinstance(probabilities, dict):
        raise ValueError("vLLM token IDs must be arrays and logprobs must be an object")
    entries = probabilities.get("content")
    if entries is None:
        return None
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or "logprob" not in entry for entry in entries
    ):
        raise ValueError("vLLM logprobs.content must contain sampled logprob entries")
    if len(tokens) != len(entries):
        raise ValueError(f"vLLM returned {len(tokens)} token IDs but {len(entries)} sampled logprobs")
    previous = previous or {"token_ids": [], "logprobs": [], "assistant_mask": []}
    prefix = previous["token_ids"]
    if prompt[:len(prefix)] != prefix:
        raise ValueError("vLLM prompt token IDs do not extend the previous generation; "
                         "a complete producer token_trace is required for this tool conversation")
    context = prompt[len(prefix):]
    return {
        "token_ids": [*prefix, *context, *tokens],
        "logprobs": [*previous["logprobs"], *([0.0] * len(context)),
                     *(entry["logprob"] for entry in entries)],
        "assistant_mask": [*previous["assistant_mask"], *([False] * len(context)),
                           *([True] * len(tokens))],
    }


def _write_trace(path: str, response: Mapping[str, Any], trace: dict[str, list[Any]] | None,
                 error: str, complete: bool, emit: Emitter) -> None:
    if not path:
        return
    if "token_trace" in response:
        write_json(Path(path), response["token_trace"])
    elif error:
        raise ValueError(f"invalid native token trace: {error}")
    elif trace is not None and complete:
        write_json(Path(path), trace)
    elif trace is not None:
        emit({"type": "trace_unavailable",
              "message": "token data was missing from part of the tool conversation"})


def _messages(state: Path, prompt: str, workdir: Path) -> tuple[Path, list[dict[str, Any]]]:
    if state.parent.is_symlink() or state.is_symlink():
        raise ValueError("conversation state path must not be a symlink")
    state = _workspace_path(str(state), workdir)
    messages = read_json(state) if state.exists() else []
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        raise ValueError("invalid saved OpenAI-compatible conversation")
    messages.append({"role": "user", "content": prompt})
    return state, messages


def run(config: Mapping[str, Any], state: Path, prompt: str, *, workdir: Path,
        env: Mapping[str, str], emit: Emitter, deadline: float | None = None,
        only_response: dict[str, Any] | None = None) -> None:
    state, messages = _messages(state, prompt, workdir)
    emit({"type": "session", "session_id": state.stem})
    trace_path = env.get("GHOSTLAB_TOKEN_TRACE_PATH", "")
    trace = None
    trace_error = ""
    trace_complete = True
    for _ in range(config["max_turns"]):
        if deadline is not None and time.monotonic() >= deadline:
            raise RunError("timed_out", "the runner exceeded its turn timeout")
        response = (only_response if only_response is not None
                    else _request(config, messages, env=env, deadline=deadline))
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("provider response needs a non-empty choices array")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError("provider response needs an assistant message")
        content = message.get("content")
        if content is None:
            content = message.get("refusal")
        if content is not None and not isinstance(content, str):
            raise ValueError("assistant content must be text")
        reasoning = message.get("reasoning_content")
        if reasoning is not None and not isinstance(reasoning, str):
            raise ValueError("assistant reasoning_content must be text")
        if reasoning:
            emit({"type": "reasoning", "content": reasoning})
        calls = message.get("tool_calls")
        if calls is None:
            calls = []
        if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
            raise ValueError("tool_calls must be an array of objects")
        if calls and only_response is not None:
            raise ValueError("tool-free multi-sample responses must not contain tool calls")
        if content is None and not calls and not reasoning:
            raise ValueError("provider response is missing assistant content and tool calls")
        content = content or ""
        if trace_path:
            try:
                current = _native_trace(response, choice, trace)
                trace_complete = trace_complete and current is not None
                if current is not None:
                    trace = current
            except ValueError as exc:
                trace_error = trace_error or str(exc)
        if choice.get("finish_reason") == "length":
            emit({"type": "result", "answer": content})
            try:
                _write_trace(trace_path, response, trace, trace_error, trace_complete, emit)
            except ValueError as exc:
                raise RunError("agent_error", f"the model reached max_tokens; {exc}") from exc
            raise RunError("agent_error", "the model reached max_tokens before completing the turn")
        assistant: dict[str, Any] = {"role": "assistant", "content": content}
        if reasoning is not None:
            assistant["reasoning_content"] = reasoning
        if calls:
            assistant["tool_calls"] = calls
        messages.append(assistant)
        if not calls:
            if choice.get("finish_reason") not in (None, "stop"):
                raise RunError("agent_error", f"model stopped with {choice['finish_reason']}")
            write_json(state, messages)
            emit({"type": "result", "answer": content})
            _write_trace(trace_path, response, trace, trace_error, trace_complete, emit)
            return
        messages.extend(_tool_call(call, config["tools"], workdir=workdir, env=env, emit=emit)
                        for call in calls)
    raise RunError("agent_error", f"the model exceeded max_turns ({config['max_turns']})")


def sample_path(path: str | Path, index: int, samples: int) -> Path:
    path = Path(path)
    return path.with_name(f"{path.stem}-sample-{index + 1}{path.suffix}") if samples > 1 else path


def _execute(action: Callable[[], None], emit: Emitter) -> int:
    try:
        action()
    except RunError as exc:
        emit({"type": "error", "kind": exc.kind, "message": str(exc)})
        return 124 if exc.kind == "timed_out" else 1
    except (OSError, ValueError) as exc:
        emit({"type": "error", "kind": "harness_error", "message": str(exc)})
        return 1
    return 0


def _run_samples(config: Mapping[str, Any], state: Path, prompt: str, samples: int, *,
                 workdir: Path, env: Mapping[str, str], emit: Emitter,
                 deadline: float | None) -> int:
    if config["tools"] or samples < 2:
        raise ValueError("native multi-sampling requires tools: [] and n > 1")
    state, messages = _messages(state, prompt, workdir)
    states = [sample_path(state, index, samples) for index in range(samples)]
    if state.exists() or any(path.exists() for path in states):
        raise ValueError("native multi-sampling requires a fresh conversation")
    response = _request(config, messages, env=env, samples=samples, deadline=deadline)
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != samples or any(
        not isinstance(choice, dict) or type(choice.get("index")) is not int for choice in choices
    ) or sorted(choice["index"] for choice in choices) != list(range(samples)):
        raise ValueError(f"provider response must contain exactly {samples} uniquely indexed choices")
    if env.get("GHOSTLAB_TOKEN_TRACE_PATH") and "token_trace" in response:
        raise ValueError("a top-level token_trace is ambiguous for n > 1; use per-choice vLLM token data")
    code = 0
    for choice in sorted(choices, key=lambda choice: choice["index"]):
        index = choice["index"]
        sample_env = dict(env)
        if env.get("GHOSTLAB_TOKEN_TRACE_PATH"):
            sample_env["GHOSTLAB_TOKEN_TRACE_PATH"] = str(
                sample_path(env["GHOSTLAB_TOKEN_TRACE_PATH"], index, samples)
            )

        def sample_emit(event: dict[str, Any]) -> None:
            emit({**event, "sample": index})

        sample_code = _execute(partial(
            run, config, states[index], prompt, workdir=workdir, env=sample_env,
            emit=sample_emit, deadline=deadline, only_response={**response, "choices": [choice]},
        ), sample_emit)
        sample_emit({"type": "sample_end", "exit_code": sample_code})
        code = max(code, sample_code)
    return code


def main(argv: Sequence[str] | None = None, *, prompt: str | None = None,
         workdir: Path | None = None, env: Mapping[str, str] | None = None,
         emit: Emitter = _emit, timeout: float | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=1)
    args = parser.parse_args(argv)
    workdir = workdir if workdir is not None else Path.cwd()
    env = env if env is not None else os.environ
    prompt = prompt if prompt is not None else sys.stdin.read()
    deadline = time.monotonic() + timeout if timeout is not None else None
    try:
        config = json.loads(args.config)
        if args.samples < 1:
            raise ValueError("--samples must be positive")
        if args.samples > 1:
            return _run_samples(config, args.state, prompt, args.samples, workdir=workdir,
                                env=env, emit=emit, deadline=deadline)
        return _execute(partial(run, config, args.state, prompt, workdir=workdir,
                                env=env, emit=emit, deadline=deadline), emit)
    except RunError as exc:
        emit({"type": "error", "kind": exc.kind, "message": str(exc)})
        return 124 if exc.kind == "timed_out" else 1
    except (OSError, ValueError) as exc:
        emit({"type": "error", "kind": "harness_error", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
