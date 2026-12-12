"""A stdlib-only Chat Completions tool loop, also runnable inside an uninstalled sandbox."""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import re
import subprocess
import sys
from http.client import HTTPException
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __package__:
    from ._util import network_endpoint, read_json, write_json
else:
    from _util import network_endpoint, read_json, write_json

MAX_TOOL_OUTPUT = 65536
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
               "request_timeout", "temperature", "bin", "extra_args"}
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
    return config


class RunError(RuntimeError):
    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _emit(event_type: str, **fields: Any) -> None:
    print(json.dumps({"type": event_type, **fields}, allow_nan=False), flush=True)


def _request(config: Mapping[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    body = {key: config[key] for key in ("model", "max_tokens", "temperature") if key in config}
    body.update(messages=messages, stream=False)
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
        key = os.environ.get(config["api_key_env"])
        if not key:
            raise RunError("harness_error", f"missing API key environment variable: {config['api_key_env']}")
        headers["Authorization"] = f"Bearer {key}"
    request = Request(config["base_url"] + "/chat/completions",
                      data=json.dumps(body, allow_nan=False).encode(), headers=headers, method="POST")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=config["request_timeout"]) as response:
            data = json.load(response)
    except HTTPError as exc:
        with exc:
            detail = exc.read(4096).decode("utf-8", errors="replace")
        raise RunError("model_unavailable", f"provider error (HTTP {exc.code}): {detail}") from exc
    except (OSError, HTTPException) as exc:
        raise RunError("model_unavailable", f"provider error: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("the provider response must be a JSON object")
    if "error" in data:
        raise RunError("model_unavailable", f"provider error: {data['error']}")
    return data


def _workspace_path(value: str) -> Path:
    root = Path.cwd().resolve()
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError("tool paths must remain inside the workspace")
    return path


def _tool(name: str, args: Mapping[str, Any], enabled: list[str]) -> tuple[Any, str]:
    if name not in enabled:
        raise ValueError(f"tool is not enabled: {name}")
    _, properties, required = TOOL_SPECS[name]
    if set(args) - set(properties) or not set(required).issubset(args):
        raise ValueError(f"invalid arguments for {name}")
    if any(not isinstance(value, str) for value in args.values()):
        raise ValueError("tool argument values must be strings")
    if name == "read_file":
        with _workspace_path(args["path"]).open(encoding="utf-8") as handle:
            text = handle.read(MAX_TOOL_OUTPUT + 1)
        return {"text": text[:MAX_TOOL_OUTPUT], "truncated": len(text) > MAX_TOOL_OUTPUT}, ""
    if name == "write_file":
        path = _workspace_path(args["path"])
        if path.is_dir():
            raise ValueError("write_file path must name a file")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args["content"], encoding="utf-8")
        return {"path": args["path"], "written": True}, ""
    if name == "list_files":
        entries = list(itertools.islice(_workspace_path(args.get("path", ".")).iterdir(), 201))
        names = sorted(p.name + ("@" if p.is_symlink() else "/" if p.is_dir() else "") for p in entries[:200])
        return {"entries": names, "truncated": len(entries) > 200}, ""
    if not args["command"].strip():
        raise ValueError("command must not be empty")
    with subprocess.Popen(["/bin/sh", "-c", args["command"]],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        assert process.stdout is not None
        output = process.stdout.read(MAX_TOOL_OUTPUT)
        truncated = False
        while process.stdout.read(MAX_TOOL_OUTPUT):
            truncated = True
        code = process.wait()
    return {"exit_code": code, "output": output.decode("utf-8", errors="replace"),
            "truncated": truncated}, f"command exited with code {code}" if code else ""


def _tool_call(call: Mapping[str, Any], enabled: list[str]) -> dict[str, Any]:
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
        result, error = _tool(name, arguments, enabled)
    except (OSError, ValueError) as exc:
        error = str(exc)
    _emit("tool", name=name, arguments=arguments, result=result, error=error)
    return {"role": "tool", "tool_call_id": call["id"],
            "content": json.dumps({"result": result, "error": error}, allow_nan=False)}


def run(config: Mapping[str, Any], state: Path, prompt: str) -> None:
    if state.parent.is_symlink() or state.is_symlink():
        raise ValueError("conversation state path must not be a symlink")
    state = _workspace_path(str(state))
    messages = read_json(state) if state.exists() else []
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        raise ValueError("invalid saved OpenAI-compatible conversation")
    _emit("session", session_id=state.stem)
    messages.append({"role": "user", "content": prompt})
    for _ in range(config["max_turns"]):
        response = _request(config, messages)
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
        calls = message.get("tool_calls")
        if calls is None:
            calls = []
        if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
            raise ValueError("tool_calls must be an array of objects")
        if content is None and not calls:
            raise ValueError("provider response is missing assistant content and tool calls")
        content = content or ""
        if choice.get("finish_reason") == "length":
            _emit("result", answer=content)
            raise RunError("agent_error", "the model reached max_tokens before completing the turn")
        assistant: dict[str, Any] = {"role": "assistant", "content": content}
        if calls:
            assistant["tool_calls"] = calls
        messages.append(assistant)
        if not calls:
            if choice.get("finish_reason") not in (None, "stop"):
                raise RunError("agent_error", f"model stopped with {choice['finish_reason']}")
            write_json(state, messages)
            trace_path = os.environ.get("GHOSTLAB_TOKEN_TRACE_PATH")
            if trace_path and "token_trace" in response:
                write_json(Path(trace_path), response["token_trace"])
            _emit("result", answer=content)
            return
        messages.extend(_tool_call(call, config["tools"]) for call in calls)
    raise RunError("agent_error", f"the model exceeded max_turns ({config['max_turns']})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = json.loads(args.config)
        run(config, args.state, sys.stdin.read())
    except RunError as exc:
        _emit("error", kind=exc.kind, message=str(exc))
        return 1
    except (OSError, ValueError) as exc:
        _emit("error", kind="harness_error", message=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
