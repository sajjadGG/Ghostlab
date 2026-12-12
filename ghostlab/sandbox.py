"""Where an agent runs: on this machine, or inside an NVIDIA OpenShell sandbox.

Both boundaries implement the same small interface (:class:`Box`), so the
session layer never cares which one it has:

* ``start()`` / ``close()`` — lifecycle; a box lives for one session.
* ``inside(path)`` — where a host path is visible to the agent.
* ``run(argv, stdin=, env=, timeout=)`` — one harness invocation.
* ``fetch(path, dest)`` — copy a workspace file out before teardown.
* ``mark()`` / ``changed()`` — the workspace files created or modified since
  the last mark, so a turn can extract everything the agent wrote.

The workspace is always a copy, so parallel items never share edits and the
caller's directory is never touched. Its path never names the job or item. OpenShell is the default; ``local`` must
be asked for, and an OpenShell failure never falls back to it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from ._util import is_excluded, network_endpoint, path_patterns

SANDBOX_ROOT = "/sandbox"
MCP_ROOT = "/sandbox/mcp"
AGENT_ROOT = "/sandbox/agent"
# The `artifacts` entry meaning "every file the agent created or changed".
ALL_ARTIFACTS = "all"
# Raised by ``fetch`` when the path does not exist (as opposed to a failed copy).
PATH_MISSING = "sandbox_path_missing"
# Touched at the start of a turn; `find -newer` lists what the agent wrote after it.
TURN_MARKER = f"{SANDBOX_ROOT}/.ghostlab-turn"


class SandboxError(RuntimeError):
    """A classified sandbox failure; the phase determines its context."""

    def __init__(self, kind: str, detail: str, *, phase: str = "",
                 oom_killed: bool | None = None, signal: int | None = None) -> None:
        self.kind = kind
        self.detail = detail
        self.phase = phase
        self.oom_killed = oom_killed
        self.signal = signal
        super().__init__(f"{kind}: {detail}")


@dataclass(frozen=True)
class Sandbox:
    """The execution boundary declared on an agent (``sandbox:`` in its config)."""

    backend: str = "openshell"  # openshell | local
    image: str = "base"
    providers: tuple[str, ...] = ()
    policy: Path | None = None
    env_allowlist: tuple[str, ...] = ()
    uploads: tuple[tuple[Path, str], ...] = ()  # (host path, sandbox dir) at create time
    files: Mapping[str, Path] = field(default_factory=dict)  # sandbox path -> host file, mode 600
    cpu: str = ""
    memory: str = ""
    keep: bool = False
    bin: str = ""
    startup_timeout: int = 300
    setup_commands: tuple[str, ...] = ()
    workspace_excludes: tuple[str, ...] = ()
    egress_endpoints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.backend not in ("openshell", "local"):
            raise ValueError(f"unsupported sandbox backend {self.backend!r}; use openshell or local")
        for _, target in self.uploads:
            if not (target == SANDBOX_ROOT or target.startswith(SANDBOX_ROOT + "/")):
                raise ValueError(f"upload targets must be under {SANDBOX_ROOT}: {target!r}")
        commands = [self.setup_commands] if isinstance(self.setup_commands, str) else self.setup_commands
        if not isinstance(commands, (list, tuple)) or any(
            not isinstance(command, str) or not command.strip() for command in commands
        ):
            raise ValueError("setup_commands must be a command string or a list of non-empty strings")
        object.__setattr__(self, "setup_commands", tuple(commands))
        object.__setattr__(self, "workspace_excludes",
                           path_patterns(self.workspace_excludes, "workspace_excludes"))
        endpoints = [self.egress_endpoints] if isinstance(self.egress_endpoints, str) else self.egress_endpoints
        if not isinstance(endpoints, (list, tuple)):
            raise ValueError("egress_endpoints must be an endpoint or a list of endpoints")
        for endpoint in endpoints:
            network_endpoint(endpoint)
        object.__setattr__(self, "egress_endpoints", tuple(dict.fromkeys(endpoints)))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | str, base: Path) -> "Sandbox":
        if isinstance(data, str):
            data = {"backend": data}
        data = dict(data)

        def path(value: Any) -> Path:
            candidate = Path(str(value)).expanduser()
            return candidate if candidate.is_absolute() else (base / candidate).resolve()

        if data.get("policy"):
            data["policy"] = path(data["policy"])
        for key in ("providers", "env_allowlist"):
            if key in data:
                data[key] = tuple(str(v) for v in data[key] or ())
        if "uploads" in data:
            data["uploads"] = tuple(
                (path(u["source"]), str(u.get("target") or SANDBOX_ROOT)) for u in data["uploads"]
            )
        if "files" in data:
            data["files"] = {str(remote): path(local) for remote, local in data["files"].items()}
        for key in ("cpu", "memory"):
            if key in data:
                data[key] = str(data[key])
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown sandbox field(s): {', '.join(unknown)}")
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend, "image": self.image, "providers": list(self.providers),
            "policy": str(self.policy) if self.policy else None,
            "env_allowlist": list(self.env_allowlist),
            "uploads": [{"source": str(s), "target": t} for s, t in self.uploads],
            "files": {remote: str(local) for remote, local in self.files.items()},
            "cpu": self.cpu, "memory": self.memory, "keep": self.keep,
            **({"setup_commands": list(self.setup_commands)} if self.setup_commands else {}),
            **({"workspace_excludes": list(self.workspace_excludes)} if self.workspace_excludes else {}),
            **({"egress_endpoints": list(self.egress_endpoints)} if self.egress_endpoints else {}),
        }


@dataclass
class Completed:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    failure_kind: str = ""
    oom_killed: bool | None = None
    signal: int | None = None
    resource_error: str = ""


class Box(Protocol):
    workdir: str

    def start(self) -> None: ...
    def inside(self, host_path: Any) -> str: ...
    def run(self, argv: Sequence[str], *, stdin: str | None, env: Mapping[str, str],
            timeout: int) -> Completed: ...
    def fetch(self, path: str, dest: Path, *, excludes: Sequence[str] = ()) -> None: ...
    def mark(self) -> None: ...
    def changed(self) -> list[str]: ...
    def close(self) -> None: ...


def _subprocess(argv: Sequence[str], *, stdin: str | None, env: Mapping[str, str] | None,
                cwd: str | None, timeout: int) -> Completed:
    try:
        with subprocess.Popen(
            list(argv), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        ) as process:
            try:
                stdout, stderr = process.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass  # the process exited between the timeout and the kill
                stdout, stderr = process.communicate()
                return Completed(124, stdout, stderr, timed_out=True)
    except FileNotFoundError as exc:
        return Completed(127, "", f"harness binary not found: {exc.filename or exc}")
    return Completed(process.returncode, stdout, stderr)


def _signal_failure(done: Completed, *, remote: bool = False) -> None:
    number = -done.exit_code if done.exit_code < 0 else (
        done.exit_code - 128 if remote and done.exit_code > 128 else 0
    )
    if number in signal.valid_signals():
        done.signal = number
        done.failure_kind = "cpu_limit" if number == getattr(signal, "SIGXCPU", None) else "signal"


def _copy_ignore(root: Path, patterns: Sequence[str], prefix: str = ""):
    def ignore(folder: str, names: list[str]) -> list[str]:
        relative = Path(folder).relative_to(root)
        return [name for name in names
                if is_excluded((Path(prefix) / relative / name).as_posix(), patterns)]

    return ignore


class LocalBox:
    """Runs the harness on the host, in a private copy of the workspace.

    The copy lives in a neutral temporary directory while the agent runs —
    harnesses tell the model their working directory, and the run directory's
    path names the job and item — and is moved to ``<run_dir>/workspace`` on
    close, as evidence of what the agent changed.
    """

    def __init__(self, sandbox: Sandbox, workspace: Path | None, run_dir: Path) -> None:
        self.sandbox = sandbox
        self.source = workspace
        self.run_dir = run_dir
        self.path: Path | None = None
        self.workdir = ""
        self._snapshot: dict[str, tuple[int, int]] = {}

    def start(self) -> None:
        if self.path is not None:
            if not self.workdir:
                raise SandboxError("sandbox_setup_failed", "workspace copy did not finish; start a new session")
            return
        self.path = Path(tempfile.mkdtemp(prefix="ghostlab-")) / (
            self.source.name if self.source else "workspace")
        if self.source is None:
            self.path.mkdir()
        else:
            shutil.copytree(self.source, self.path, symlinks=True,
                            ignore=_copy_ignore(self.source, self.sandbox.workspace_excludes))
        self.workdir = str(self.path)

    def inside(self, host_path: Any) -> str:
        return str(host_path)

    def run(self, argv: Sequence[str], *, stdin: str | None, env: Mapping[str, str],
            timeout: int) -> Completed:
        merged = {**os.environ, **env}
        done = _subprocess(argv, stdin=stdin, env=merged, cwd=self.workdir, timeout=timeout)
        if not done.timed_out:
            _signal_failure(done)
        return done

    def fetch(self, path: str, dest: Path, *, excludes: Sequence[str] = ()) -> None:
        source = Path(self.workdir) / path
        if not source.exists() and not source.is_symlink():
            raise SandboxError(PATH_MISSING, f"no such file in workspace: {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, dest, symlinks=True, dirs_exist_ok=True,
                            ignore=_copy_ignore(source, excludes, path.strip("/")))
        else:
            shutil.copy2(source, dest)

    def _files(self) -> dict[str, tuple[int, int]]:
        root = Path(self.workdir)
        found: dict[str, tuple[int, int]] = {}
        for folder, _, names in os.walk(root):
            for name in names:
                path = Path(folder) / name
                stat = path.lstat()
                found[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
        return found

    def mark(self) -> None:
        self._snapshot = self._files()

    def changed(self) -> list[str]:
        return sorted(path for path, stamp in self._files().items()
                      if self._snapshot.get(path) != stamp)

    def close(self) -> None:
        if self.path is None:
            return
        kept = self.run_dir / "workspace"
        shutil.rmtree(kept, ignore_errors=True)
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.path), str(kept))
        shutil.rmtree(self.path.parent, ignore_errors=True)
        self.path = None


# --- OpenShell ------------------------------------------------------------- #

# Files that mark the root of an installed program: `build/index.js` needs the
# `node_modules/` beside `package.json`, one level up.
PROJECT_MARKERS = (
    "package.json", "node_modules", "pyproject.toml", "requirements.txt",
    "setup.py", ".venv", "venv", "go.mod", "Cargo.toml", "deno.json",
)
# Language runtimes come from the image, never from the host.
_INTERPRETERS = (
    "node", "nodejs", "npx", "bun", "deno", "python", "python2", "python3",
    "uv", "uvx", "ruby", "sh", "bash", "zsh", "env", "java", "dotnet",
)


def program_root(path: Path) -> Path:
    """The directory to upload so ``path`` can run: the nearest project root
    within two levels, else its own directory — never home or ``/``."""
    start = (path.parent if path.is_file() else path).resolve()
    stop = {Path("/"), Path.home().resolve(), Path("/tmp"), Path("/private/tmp")}
    candidate = start
    for _ in range(2):
        if candidate in stop or candidate.parent == candidate:
            break
        if any((candidate / marker).exists() for marker in PROJECT_MARKERS):
            return candidate
        candidate = candidate.parent
    return start


def _is_interpreter(path: Path) -> bool:
    name = path.name.lower()
    return name in _INTERPRETERS or any(
        name.startswith(n) and name[len(n):].replace(".", "").rstrip("m").isdigit()
        for n in ("python", "node")
    )


def program_uploads(command: Sequence[str]) -> list[Path]:
    """Host directories a stdio MCP command needs inside the sandbox."""
    roots: list[Path] = []
    for part in command:
        if not str(part).startswith(("/", "~")):
            continue
        path = Path(str(part)).expanduser()
        if not path.exists() or (path.is_file() and _is_interpreter(path)):
            continue
        root = program_root(path)
        if root not in roots and root not in (Path("/"), Path.home().resolve()):
            roots.append(root)
    return roots


def render_egress_policy(hosts: Sequence[str], binaries: Sequence[str]) -> str:
    """A least-privilege OpenShell policy for explicit HTTP(S) endpoints."""
    endpoints = "\n".join(
        f"      - host: {json.dumps(host)}\n        port: {port}"
        for host, port in dict.fromkeys(network_endpoint(value) for value in hosts)
    )
    paths = "\n".join(f"      - path: {b}" for b in binaries)
    return (
        "# Generated by Ghostlab: egress for the agent's model provider only.\n"
        "version: 1\n\n"
        "filesystem_policy:\n"
        "  include_workdir: true\n"
        "  read_only: [/usr, /lib, /proc, /sys/fs/cgroup, /dev/urandom, /app, /etc, /var/log]\n"
        "  read_write: [/sandbox, /tmp, /dev/null, /opt/agent]\n\n"
        "landlock:\n"
        "  compatibility: best_effort\n\n"
        "network_policies:\n"
        "  agent_provider:\n"
        "    name: agent-provider\n"
        "    binaries:\n"
        f"{paths}\n"
        "    endpoints:\n"
        f"{endpoints}\n"
    )


def _classify(detail: str) -> str:
    lowered = detail.lower()
    if "gateway" in lowered or "connection refused" in lowered:
        return "sandbox_gateway_unavailable"
    if "policy" in lowered:
        return "sandbox_policy_invalid"
    if "image" in lowered or "pull" in lowered or "manifest" in lowered:
        return "sandbox_image_unavailable"
    return "sandbox_setup_failed"


class OpenShellBox:
    """One OpenShell sandbox holding the harness CLI, its MCPs, and a workspace copy.

    Everything the agent references on the host is uploaded at create time —
    the workspace, stdio MCP programs, and any harness files — and
    :meth:`inside` maps each host path to where it landed.
    """

    def __init__(
        self, sandbox: Sandbox, workspace: Path | None, run_dir: Path, *,
        mcp_commands: Sequence[Sequence[str]] = (), agent_files: Sequence[Path] = (),
        egress: tuple[Sequence[str], Sequence[str]] | None = None, name: str = "ghostlab",
    ) -> None:
        self.sandbox = sandbox
        self.run_dir = run_dir
        self.name = f"{re.sub(r'[^a-z0-9-]+', '-', name.lower()).strip('-') or 'ghostlab'}-{uuid.uuid4().hex[:8]}"
        self.created = False
        self.source = workspace.resolve() if workspace is not None else None
        uploads: list[tuple[Path, str]] = list(sandbox.uploads)
        self.workdir = SANDBOX_ROOT
        if workspace is not None:
            uploads.append((workspace.resolve(), SANDBOX_ROOT))
            self.workdir = f"{SANDBOX_ROOT}/{workspace.resolve().name}"
        for command in mcp_commands:
            uploads += [(root, MCP_ROOT) for root in program_uploads(command)
                        if not self._covered(root, uploads)]
        for path in agent_files:
            folder = (path if path.is_dir() else path.parent).resolve()
            if not self._covered(folder, uploads):
                uploads.append((folder, AGENT_ROOT))
        self.uploads = list(dict.fromkeys(uploads))
        self.policy = sandbox.policy
        if self.policy is None and egress is not None:
            self.policy = run_dir / "egress-policy.yaml"
            run_dir.mkdir(parents=True, exist_ok=True)
            self.policy.write_text(render_egress_policy(*egress), encoding="utf-8")

    @staticmethod
    def _covered(path: Path, uploads: Sequence[tuple[Path, str]]) -> bool:
        return any(path.resolve().is_relative_to(source.resolve()) for source, _ in uploads)

    @property
    def binary(self) -> str:
        found = self.sandbox.bin or shutil.which("openshell")
        if not found:
            raise SandboxError(
                "sandbox_runtime_missing",
                "NVIDIA OpenShell CLI not found; install it and run `openshell status`, "
                "or set sandbox.backend: local to run unsandboxed on this machine",
            )
        return found

    def _call(self, argv: list[str], *, stdin: str | None = None, timeout: int = 120,
              check: bool = True) -> Completed:
        done = _subprocess(argv, stdin=stdin, env=None, cwd=None, timeout=timeout)
        if done.timed_out:
            raise SandboxError("sandbox_timeout", f"timed out: {' '.join(argv[:4])}")
        if check and done.exit_code != 0:
            detail = (done.stderr or done.stdout or "unknown OpenShell error").strip()[-2000:]
            raise SandboxError(_classify(detail), detail)
        return done

    def inside(self, host_path: Any) -> str:
        text = str(host_path)
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            return text
        for source, target in self.uploads:
            source = source.resolve()
            if candidate.resolve().is_relative_to(source):
                relative = candidate.resolve().relative_to(source)
                root = f"{target.rstrip('/')}/{source.name}"
                return root if str(relative) == "." else f"{root}/{relative.as_posix()}"
        return text

    def start(self) -> None:
        if self.created:
            return
        argv = [self.binary, "sandbox", "create", "--name", self.name, "--from", self.sandbox.image]
        for provider in self.sandbox.providers:
            argv += ["--provider", provider]
        if not self.sandbox.providers:
            argv.append("--no-auto-providers")
        if self.sandbox.cpu:
            argv += ["--cpu", self.sandbox.cpu]
        if self.sandbox.memory:
            argv += ["--memory", self.sandbox.memory]
        if self.policy is not None:
            if not Path(self.policy).is_file():
                raise SandboxError("sandbox_policy_missing", str(self.policy))
            argv += ["--policy", str(self.policy)]
        with ExitStack() as stack:
            for source, target in self.uploads:
                if not source.exists():
                    raise SandboxError("sandbox_upload_missing", str(source))
                upload = source
                if source.resolve() == self.source and self.sandbox.workspace_excludes:
                    staging = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ghostlab-upload-")))
                    upload = staging / source.name
                    shutil.copytree(source, upload, symlinks=True,
                                    ignore=_copy_ignore(source, self.sandbox.workspace_excludes))
                argv += ["--upload", f"{upload}:{target}"]
            if self.uploads:
                # Runtime dependencies may be gitignored; exclusions are explicit instead.
                argv.append("--no-git-ignore")
            argv += ["--", "/bin/true"]
            try:
                self._call(argv, timeout=self.sandbox.startup_timeout)
            except SandboxError:
                # Creation can fail after the gateway allocated the sandbox.
                self._call([self.binary, "sandbox", "delete", self.name], timeout=60, check=False)
                raise
        self.created = True
        try:
            for remote, local in self.sandbox.files.items():
                self._put(Path(local), remote)
        except SandboxError:
            self.close()
            raise

    def _put(self, local: Path, remote: str) -> None:
        if not local.is_file():
            raise SandboxError("sandbox_upload_missing", str(local))
        parent = remote.rsplit("/", 1)[0] or "/"
        self._exec(["/bin/mkdir", "-p", parent], stdin=None, env={}, timeout=30, check=True)
        self._call([self.binary, "sandbox", "upload", self.name, str(local), remote,
                    "--no-git-ignore"])
        self._exec(["/bin/chmod", "600", remote], stdin=None, env={}, timeout=30, check=True)

    def _exec(self, argv: Sequence[str], *, stdin: str | None, env: Mapping[str, str],
              timeout: int, check: bool = False) -> Completed:
        call = [self.binary, "sandbox", "exec", "-n", self.name, "--no-tty",
                "--timeout", str(timeout), "--workdir", self.workdir]
        forwarded = {name: os.environ[name] for name in self.sandbox.env_allowlist
                     if name in os.environ}
        for key, value in sorted({**forwarded, **env}.items()):
            call += ["--env", f"{key}={value}"]
        done = _subprocess([*call, "--", *argv], stdin=stdin, env=None, cwd=None,
                           timeout=timeout + 30)
        if check and done.exit_code != 0:
            raise SandboxError("sandbox_setup_failed", (done.stderr or done.stdout).strip()[-500:])
        return done

    def run(self, argv: Sequence[str], *, stdin: str | None, env: Mapping[str, str],
            timeout: int) -> Completed:
        self.start()
        before, probe_error = self._oom_count()
        marker = f"ghostlab-exit-{uuid.uuid4().hex}"
        wrapper = '"$@"; code=$?; printf "\\n' + marker + ':%s\\n" "$code" >&2; exit "$code"'
        done = self._exec(["/bin/sh", "-c", wrapper, "ghostlab", *argv],
                          stdin=stdin, env=env, timeout=timeout)
        match = re.search(rf"\n{marker}:(\d+)\n?$", done.stderr)
        if match:
            done.stderr = done.stderr[:match.start()]
            done.exit_code = int(match.group(1))
            _signal_failure(done, remote=True)
        elif done.exit_code == 124:
            done.timed_out = True
        elif not done.timed_out:
            done.failure_kind = "sandbox_exec_failed"
            if not done.stderr.strip():
                done.stderr = "OpenShell exec ended without a remote completion marker"
        if done.exit_code != 0 and not done.timed_out:
            if before is not None:
                after, probe_error = self._oom_count()
                if after is not None and after >= before:
                    done.oom_killed = after > before
                elif after is not None:
                    probe_error = "OOM counter reset during execution"
            done.resource_error = probe_error
            if done.oom_killed:
                done.failure_kind = "oom_killed"
        return done

    def _oom_count(self) -> tuple[int | None, str]:
        probe = self._exec([
            "/bin/sh", "-c",
            'for file in /sys/fs/cgroup/memory.events /sys/fs/cgroup/memory/memory.oom_control; do '
            'if [ -r "$file" ]; then cat "$file"; exit; fi; done; '
            "echo 'OOM counters unavailable' >&2; exit 1",
        ], stdin=None, env={}, timeout=10)
        match = re.search(r"^oom_kill\s+(\d+)$", probe.stdout, re.MULTILINE)
        if probe.exit_code == 0 and match:
            return int(match.group(1)), ""
        return None, (probe.stderr.strip() or "OOM counter unavailable")[:300]

    def fetch(self, path: str, dest: Path, *, excludes: Sequence[str] = ()) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        remote = path if path.startswith("/") else f"{self.workdir}/{path}"
        if excludes:
            listing = self._exec([
                "/bin/sh", "-c",
                'if [ -d "$1" ] && [ ! -L "$1" ]; then '
                'cd "$1" && find . -type d -print0 && printf "\\0" && '
                'find . \\( -type f -o -type l \\) -print0; else exit 42; fi',
                "sh", remote,
            ], stdin=None, env={}, timeout=120)
            if listing.exit_code == 0:
                dest.mkdir(parents=True, exist_ok=True)
                directories, _, files = listing.stdout.partition("\0\0")
                for folder in directories.split("\0"):
                    if folder and not is_excluded((Path(path.strip("/")) / folder).as_posix(), excludes):
                        (dest / folder).mkdir(parents=True, exist_ok=True)
                for file in files.split("\0"):
                    if not file:
                        continue
                    relative = Path(file)
                    if not is_excluded((Path(path.strip("/")) / relative).as_posix(), excludes):
                        self.fetch(f"{remote}/{relative.as_posix()}", dest / relative)
                return
            if listing.exit_code != 42:
                raise SandboxError("sandbox_download_failed", listing.stderr or "could not list artifact")
        done = self._call([self.binary, "sandbox", "download", self.name, remote, str(dest)],
                          check=False)
        if done.exit_code != 0:
            probe = self._exec(["/bin/sh", "-c", 'test -e "$1" || test -L "$1"', "sh", remote],
                               stdin=None, env={}, timeout=30)
            kind = PATH_MISSING if probe.exit_code == 1 else "sandbox_download_failed"
            raise SandboxError(kind, (done.stderr or done.stdout).strip() or remote)

    def mark(self) -> None:
        self._exec(["/bin/sh", "-c", 'touch "$1"', "sh", TURN_MARKER], stdin=None, env={},
                   timeout=30, check=True)

    def changed(self) -> list[str]:
        done = self._exec(["/bin/sh", "-c", 'find . -type f -newer "$1"', "sh", TURN_MARKER],
                          stdin=None, env={}, timeout=120, check=True)
        paths = {line[2:] if line.startswith("./") else line
                 for line in done.stdout.splitlines() if line.strip()}
        return sorted(p for p in paths if f"{self.workdir}/{p}" != TURN_MARKER)

    def close(self) -> None:
        if not self.created:
            return
        self.created = False
        logs = self._call([self.binary, "logs", self.name, "--since", "1h"], timeout=30,
                          check=False)
        text = "\n".join(p for p in (logs.stdout.strip(), logs.stderr.strip()) if p)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "openshell.log").write_text(text + ("\n" if text else ""), encoding="utf-8")
        if not self.sandbox.keep:
            self._call([self.binary, "sandbox", "delete", self.name], timeout=60, check=False)
