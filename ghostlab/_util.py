"""Small helpers shared by every layer: file I/O, hashing, and JSON extraction."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_file(path: Path) -> Any:
    """Parse a JSON or YAML file (YAML for any suffix other than ``.json``)."""
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).suffix.lower() == ".json":
        return json.loads(text)
    import yaml

    return yaml.safe_load(text)


def load_items(path: Path) -> list[Any]:
    """Read a list of items from ``.jsonl`` (one per line), JSON, or YAML."""
    path = Path(path)
    if path.suffix.lower() == ".jsonl":
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]
    data = load_file(path)
    return data if isinstance(data, list) else [data]


def write_text(path: Path, text: str) -> None:
    """Write atomically, so a crash never leaves a half-written checkpoint."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path: Path, data: Any) -> None:
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


def _invalid_json_number(value: str) -> None:
    raise ValueError(f"non-standard JSON number: {value}")


def read_json(path: Path, *, strict: bool = False) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"),
                      parse_constant=_invalid_json_number if strict else None)


def path_patterns(value: Any, name: str) -> tuple[str, ...]:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)) or any(
        not isinstance(p, str) or not p.strip() or ".." in Path(p).parts for p in values
    ):
        raise ValueError(f"{name} must be a path glob or a list of non-empty path globs without '..'")
    return tuple(dict.fromkeys(values))


def is_excluded(path: str, patterns: Sequence[str]) -> bool:
    parts = Path(path.strip("/")).parts
    ancestors = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    for pattern in patterns:
        pattern = pattern.strip("/")
        candidates = parts if "/" not in pattern else ancestors
        variants = (pattern, pattern[3:]) if pattern.startswith("**/") else (pattern,)
        if any(fnmatchcase(candidate, variant) for candidate in candidates for variant in variants):
            return True
    return False


def network_endpoint(value: str) -> tuple[str, int]:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("network endpoints must be non-empty strings")
    parsed = urlsplit(value if "://" in value else f"https://{value}")
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("network endpoints need an HTTP(S) host without credentials")
    if parsed.port == 0:
        raise ValueError("network endpoint ports must be between 1 and 65535")
    return parsed.hostname, parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def digest(value: Any, length: int = 12) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()[:length]


def slug(value: Any, limit: int = 48) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    return text[:limit].rstrip("-") or "item"


def extract_json(text: str) -> Any:
    """The JSON value an agent replied with, tolerating prose and code fences.

    Tries, in order: the whole reply, the last fenced block, then the last
    top-level object or array that decodes cleanly.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for block in reversed(re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)):
        try:
            return json.loads(block)
        except json.JSONDecodeError:
            continue
    decoder = json.JSONDecoder()
    found: Any = None
    index = 0
    while index < len(text):
        if text[index] in "{[":
            try:
                found, end = decoder.raw_decode(text, index)
                index = end
                continue
            except json.JSONDecodeError:
                pass
        index += 1
    if found is None:
        raise ValueError(f"no JSON value in agent reply: {text[:200]!r}")
    return found
