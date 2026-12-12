"""Concurrent rollout groups sharing the normal Session result and artifact lifecycle."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .agent import Agent, ConfigError, _default_run_dir
from .session import Result


@dataclass(frozen=True)
class _Request:
    agent: Agent
    prompt: str
    run_dir: Path
    samples: int


def _requests(agent: Agent, items: Sequence[Any], root: Path) -> list[_Request]:
    requests = []
    occupied: set[Path] = set()
    parents: set[Path] = set()
    for index, item in enumerate(items, 1):
        try:
            if not isinstance(item, Mapping):
                raise ConfigError("must be an object")
            if any(not isinstance(key, str) for key in item):
                raise ConfigError("request keys must be strings")
            unknown = set(item) - {"prompt", "model", "run_dir", "options", "n"}
            if unknown:
                raise ConfigError(f"unknown field(s): {', '.join(sorted(unknown))}")
            prompt = item.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ConfigError("prompt must be non-empty text")
            samples = item.get("n", 1)
            if type(samples) is not int or samples < 1:
                raise ConfigError("n must be a positive integer")
            options = item.get("options", {})
            if not isinstance(options, Mapping) or any(not isinstance(key, str) for key in options):
                raise ConfigError("options must be a mapping with string keys")
            model = item.get("model", agent.model)
            if not isinstance(model, str):
                raise ConfigError("model must be text")
            configured = agent.with_(model=model, options={**agent.options, **options})
            directory = item.get("run_dir", root / f"request-{index:06d}")
            if not isinstance(directory, (str, Path)) or not str(directory).strip():
                raise ConfigError("run_dir must be a non-empty path")
            directory = Path(directory).expanduser().resolve()
            if directory in parents or any(path in occupied for path in (directory, *directory.parents)):
                raise ConfigError(f"run_dir overlaps another request: {directory}")
            if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
                raise ConfigError(f"run_dir must be absent or empty: {directory}")
            occupied.add(directory)
            parents.update(directory.parents)
            requests.append(_Request(configured, prompt, directory, samples))
        except (ConfigError, ValueError) as exc:
            raise ConfigError(f"batch request {index}: {exc}") from exc
    return requests


def _run(request: _Request) -> list[Result]:
    agent = request.agent
    if agent.harness == "openai-compatible":
        from ._openai import configuration

        config = configuration(agent.model, agent.options)
        if not config["tools"]:
            runtime_env = set(agent.env) - {config["api_key_env"]}
            with agent.session(request.run_dir) as session:
                return session._send(
                    request.prompt, samples=request.samples,
                    in_process=not session.sandboxed and not agent.options.get("bin") and not runtime_env,
                )
    return [
        agent.run(request.prompt, request.run_dir if request.samples == 1
                  else request.run_dir / f"sample-{index + 1}")
        for index in range(request.samples)
    ]


def run_batch(agent: Agent, items: Sequence[Any], *, run_dir: str | Path | None = None,
              concurrency: int = 8) -> Iterator[Result]:
    """Yield Results in input/sample order; concurrency limits active input groups."""
    if type(concurrency) is not int or concurrency < 1:
        raise ConfigError("batch concurrency must be a positive integer")
    root = Path(run_dir) if run_dir is not None else _default_run_dir(agent)
    requests = _requests(agent, items, root)
    if not requests:
        return
    with ThreadPoolExecutor(max_workers=min(concurrency, len(requests))) as pool:
        for results in pool.map(_run, requests):
            yield from results
