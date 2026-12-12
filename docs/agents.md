# Agents

An agent is a harness plus what it is given to work with. Load one from YAML
or JSON with `Agent.load(path)`, or build it in Python with `Agent(...)`.
Relative paths in a config file resolve against that file.

```yaml
name: reviewer                       # default: the file name
harness: claude                      # claude | codex | copilot | opencode | command | openai-compatible
model: sonnet                        # passed to the harness as-is
instructions: Be concise.            # free text
instruction_files: [AGENTS.md]       # files whose contents are instructions
skills: [skills/review]              # SKILL.md files or their folders
mcps:                                # the `mcpServers` shape every client uses
  docs: {command: node, args: [docs-mcp.js], env: {LEVEL: "1"}}
  hub:  {url: "https://hub.example/mcp", headers: {Authorization: "Bearer ${HUB_TOKEN}"}}
mcp_config: .mcp.json                # or load servers from an existing config file
workspace: repo                      # a directory the agent works on (always a copy)
env: {API_BASE: "${API_BASE}"}       # extra environment; ${VAR} expands on the host
timeout: 900                         # seconds per turn
artifacts: [REVIEW.md, reports/]     # files/folders to extract after each turn, or `all`
artifact_excludes: [__pycache__, "*.pyc"]  # optional; default: no exclusions
output_schema: {reports/result.json: schemas/result.json}  # optional JSON Schema files
options: {}                          # harness-specific settings, below
sandbox: {backend: openshell}        # where it runs, below
```

Agents are immutable. Derive variants with `with_` and `with_mcp`:

```python
judge = helper.with_(model="opus", instructions="You are a strict grader.")
tester = assistant.with_mcp("tiny", {"command": "node", "args": ["tiny-mcp.js"]})
```

## Running

| Call | Does |
| --- | --- |
| `agent.run(prompt, run_dir=None, collect=())` | one task; returns a `Result` |
| `agent.session(run_dir=None)` | a multi-turn `Session`; `session.send(prompt)` per turn |

A session keeps one sandbox and one harness conversation alive. Later turns
resume it with `--resume` (Claude Code), `exec resume` (Codex),
`--session-id`/`--continue` (Copilot), `--session` (OpenCode), or a saved message
history (OpenAI-compatible). Instructions and skills are sent on the first turn only.

`collect` copies workspace paths into the turn directory before the sandbox is
torn down; they are listed in `result.files`.

### Artifacts

`artifacts` names what to extract from the sandbox when a turn finishes. By
default it is empty and nothing is extracted. It takes:

| Value | Extracts |
| --- | --- |
| `REPORT.md` | one file |
| `[REPORT.md, out/data.json]` | a list of files |
| `reports/` | a folder, recursively |
| `all` | every workspace file the agent created or modified during the turn |

Paths are relative to the workspace, or absolute inside the sandbox
(`/tmp/log.txt` lands at `artifacts/tmp/log.txt`); `..` is not allowed, and
`./all` names a file called `all`. Entries can be mixed, e.g.
`[all, /tmp/log.txt]`.

Everything lands under `<run_dir>/turn-N/artifacts/` at the same relative path
and is listed in `result.artifacts`. A requested path that does not exist is
listed in `result.missing_artifacts`; it does not fail the turn, so check that
list when an output is required. In a multi-turn session each turn extracts
into its own directory, and `all` means the files written during that turn.

`artifact_excludes` filters both `all` and explicitly requested folders,
including their descendants. A bare glob (for example `__pycache__` or `*.pyc`)
matches any path component; a glob containing `/` matches the artifact path
relative to the workspace. `**/` also matches at the root. Excluded entries
are not reported as missing. `collect` is a separate, unfiltered copy operation.
Exclusions default to empty to preserve existing extraction behavior.

### Output contracts

`output_schema` maps required JSON artifact paths to JSON Schema files. Schema
paths resolve beside the agent config, and each artifact is automatically
extracted even when not separately listed in `artifacts`. Schemas are checked
before execution. Validation supports JSON Schema dialects recognized by
`jsonschema` and in-document references; external references are never fetched
over the network.

A missing file, invalid JSON, or schema mismatch sets
`status: output_contract_failed` and records path-specific `output_errors`.
If the agent already failed, its original status is preserved and validation
errors are attached. Without `output_schema`, missing artifacts still do not
fail a turn. Required contract outputs cannot also be excluded.
For cached pipelines, use a fresh run directory after changing schema files;
the existing cache keys include their paths, not their contents.

### Result

| Field | Meaning |
| --- | --- |
| `status` | `completed`, `agent_error`, `timed_out`, `model_unavailable`, `sandbox_error`, `harness_error`, `output_contract_failed` |
| `ok` | `status == "completed"` |
| `answer` | the agent's final message |
| `reasoning_content` | optional OpenAI-compatible reasoning text, kept separate from the answer |
| `json()` | the JSON value in the answer (tolerates prose and code fences) |
| `check()` | returns the result, or raises `AgentError` if it did not complete |
| `tool_calls` / `builtin_calls` | MCP calls and built-in tool calls: server, tool, status, arguments, result, error |
| `artifacts` / `missing_artifacts` | paths extracted into `artifacts/`, and requested paths that did not exist |
| `output_errors` | optional mapping of artifact path to contract validation error |
| `token_trace` / `load_token_trace()` | optional turn-relative trace path and its validated `TokenTrace` |
| `failure_kind` / `failure_phase` | optional structured failure cause and `setup`, `exec`, or `fetch` phase |
| `oom_killed` / `signal` / `resource_error` | optional resource evidence, termination signal, or reason evidence was unavailable |
| `session_id`, `turn`, `duration`, `exit_code`, `error`, `files`, `dir` | the rest of the trace |

Each turn writes `prompt.txt`, `stdout.txt`, `stderr.txt`, `answer.md`,
`result.json`, `files/`, and `artifacts/` under `<run_dir>/turn-N/`.

### Token-level traces

Set `token_trace: true` to capture an exact trace from a capable producer.
Ghostlab supplies `GHOSTLAB_TOKEN_TRACE_PATH`, a fresh absolute JSON output path
for each turn. A `command` wrapper can write to it using its backend's original
token IDs and generation log probabilities:

```json
{
  "token_ids": [10, 20, 30],
  "logprobs": [0.0, -0.2, -0.05],
  "assistant_mask": [false, true, true]
}
```

The arrays must have equal lengths. Token IDs are unsigned 32-bit integers,
log probabilities are finite non-positive numbers, and masks are booleans.
The producer must supply the actual sampled IDs/probabilities and mark only
model-generated tokens `true`; prompt and tool/environment observations are
`false` with ignored log-probability entries (conventionally `0.0`). Ghostlab
never retokenizes answers or invents missing generation probabilities.

A valid trace is saved as `artifacts/token-trace.json`, added to `artifacts`,
and referenced by `result.token_trace`. Use `result.load_token_trace()` or
`TokenTrace.load(path)` to read it. The artifact name is reserved while capture
is enabled. A missing trace is optional and omitted, not reused from an earlier
turn. A malformed trace fails an otherwise successful turn with `harness_error`
and `failure_kind: invalid_token_trace`; its raw file is retained for diagnosis.
Harnesses without token data leave no trace field.
Trace capture is independent of `artifact_excludes`.

This shape matches Sama's `TokenTrace`. Its existing Ghostlab adapter can use
`token_trace_artifact: "token-trace.json"` to consume the standard artifact;
enable capture in the Ghostlab agent config as well.

### Failure details

Existing execution statuses remain intact; additional fields let consumers
choose their own retry, exclusion, or reward policy:

- `setup`: sandbox creation, policy, upload, workspace copy, or setup-command
  failure. For example, `sandbox_gateway_unavailable` or
  `sandbox_setup_command_failed`.
- `exec`: a harness failure, timeout, resource termination, or loss of the
  OpenShell execution channel. `oom_killed` means the sandbox's cgroup OOM-kill
  counter increased during a failed execution. `cpu_limit` means SIGXCPU.
  OpenShell CPU quotas normally throttle rather than send SIGXCPU.
- `fetch`: failure to list/download outputs, an invalid token trace, or an
  output-contract violation. Ordinary missing optional artifacts remain nonfatal.

Exit code 137 / SIGKILL alone is **not** proof of OOM. Such a termination has
`failure_kind: signal`; `oom_killed` is `false` only when unchanged counters
were observed, and omitted (Python `None`) when unknown. `resource_error`
explains unavailable/reset counters. Local execution reports signals but does
not attribute host-wide OOM events to one agent. OpenShell uses a per-execution
completion marker to distinguish remote program exits from runtime/transport
failures (`sandbox_exec_failed`). If the entire sandbox disappears and counters
cannot be read, the cause remains unknown rather than guessing OOM.

Fetch/cleanup failures never overwrite an earlier agent failure: fetch details
are appended to its error, and cleanup exceptions produce a warning. An OOM during
setup is still a setup failure, not evidence that the model exhausted resources.
On POSIX hosts a turn timeout also terminates the invocation's process group,
including child tool commands.

## Harnesses

Instruction files and skills are rendered into a preamble ahead of the task
for every harness except OpenCode, which loads them natively. Every harness
accepts `options.bin` (host binary; Python interpreter for OpenAI-compatible).
CLI harnesses also accept `options.extra_args` (appended verbatim); the native
API runner uses the documented options instead.

| Harness | Command | MCPs via | Options |
| --- | --- | --- | --- |
| `claude` | `claude -p --output-format stream-json` | `--mcp-config` (pre-approved) | `permission_mode`, `max_turns`, `allow_tools`, `deny_tools` |
| `codex` | `codex exec --json` | `-c mcp_servers.<name>.*` | `sandbox_mode`, `approval`, `reasoning_effort` |
| `copilot` | `copilot --output-format json --prompt` | `--additional-mcp-config` | `agent`, `reasoning_effort`, `mode`, `allow_all`, `allow_all_tools`, `allow_tools`, `deny_tools`, `available_tools`, `excluded_tools`, `add_dirs`, `allow_urls`, `deny_urls`, `plugin_dirs`, ... |
| `opencode` | `opencode run --format json` | its own config (`OPENCODE_CONFIG_CONTENT`) | `default_agent`, `config` (merged into `opencode.json`) |
| `command` | `options.command` | — | `command` (argv), `prompt` (`stdin` or `arg`), `output` (`text`, or a harness name to parse its stream) |
| `openai-compatible` | bundled Python HTTP/tool runner | not supported; fails explicitly if configured | `base_url`, `api_key_env`, `tools`, `max_turns`, `max_tokens`, `request_timeout`, `temperature`, `seed`, `top_p`, `logprobs`, `extra_body` |

Codex reads `Bearer ${VAR}` and `${VAR}` headers from the environment itself,
so those secrets never appear in its argv. OpenCode denies `bash`, `edit`, and
`webfetch` unless `options.config.permission` allows them.

### Local models and OpenAI-compatible APIs

No coding CLI or OpenAI SDK is required. Point the native harness at an
OpenAI-compatible **Chat Completions** API, such as Ollama, LM Studio, llama.cpp,
vLLM, or an API-key provider:

```yaml
harness: openai-compatible
model: my-local-model
options:
  base_url: http://localhost:11434/v1
  # api_key_env: OPENAI_API_KEY       # optional; omitted means no Authorization header
  tools: [read_file, list_files, write_file, run_command]
  max_turns: 16                     # maximum completion requests per agent turn
  max_tokens: 4096                  # maximum generated tokens per request
  request_timeout: 60               # seconds per HTTP request, bounded by agent.timeout
sandbox: local                     # explicitly unsandboxed; use only with trusted models
```

`model` and `base_url` are required. `/chat/completions` is appended to the base
URL. `api_key_env` names a host or agent environment variable, not an inline
secret; it is forwarded into OpenShell when configured. Credentials in URLs
are rejected, and HTTP redirects are not followed. `temperature` is omitted
unless explicitly set.

Sampling options are forwarded only when supplied: `temperature` is between
0 and 2, `seed` is an integer, `top_p` is greater than 0 and at most 1, and
`logprobs` is a boolean. `extra_body` is a JSON mapping merged into the request,
not sent as a nested `extra_body` field. It accepts provider-specific settings
such as `chat_template_kwargs` and `return_token_ids`, but cannot override
managed fields: `model`, `messages`, `tools`, `tool_choice`, `stream`, `n`,
`max_tokens`, `temperature`, `seed`, `top_p`, or `logprobs`.

`message.reasoning_content`, when present, is saved in the event stream,
conversation history, and `result.reasoning_content`, without changing
`result.answer`. Multiple reasoning messages within a tool turn are joined
with blank lines. Reasoning-only responses are supported.

Only `read_file` and `list_files` are enabled by default. `tools: []` disables
tools. `write_file` and `run_command` require explicit opt-in. File tools reject
paths (including symlinks) escaping the private workspace. Shell commands
have the authority of the execution backend: they are **not** confined by the
file-tool path checks. Use OpenShell for untrusted models. Command output is
limited to 64 KiB, file reads to 65,536 characters, and directory listings to
200 entries, with explicit truncation indicators. Failures remain visible in
`builtin_calls` and in the next model request.

Completed conversations resume across `session.send()` calls. Internal history
is excluded from extracted artifacts. HTTP/provider outages are
`model_unavailable`; malformed responses are `harness_error`; hitting the
request or token budget is `agent_error`, not a successful truncated answer.
The agent's overall timeout still bounds the entire tool loop.

For stock vLLM token traces, enable `token_trace` and request both sampled
log probabilities and actual token IDs:

```yaml
token_trace: true
options:
  base_url: http://localhost:8000/v1
  tools: []
  logprobs: true
  extra_body:
    return_token_ids: true
    chat_template_kwargs: {enable_thinking: false}
```

Ghostlab combines response-level `prompt_token_ids`, the selected choice's
`token_ids`, and `logprobs.content[*].logprob`. Prompt tokens receive `false`
masks and ignored `0.0` scores; generated tokens receive `true` masks and the
actual sampled scores. Missing data leaves the trace absent. Inconsistent
token/score counts fail explicitly. For tool loops, each subsequent prompt
must extend the previous exact token sequence; missing data leaves the trace
absent, and rewritten prefixes fail rather than guessing an alignment.
Truncated generations retain available traces and remain `agent_error`.

A backend may instead return a nonstandard top-level `token_trace` object on
its final response using the schema above. This takes priority for single-sample
requests and must describe the **complete current turn**, including tool
observations, with exact IDs and masks supplied by the backend. A top-level
trace is ambiguous with native `n > 1` and fails explicitly when capture is
enabled; use vLLM's per-choice token data instead. Ordinary Chat Completions
log probabilities without actual token IDs are never retokenized.

Use [`ghostlab batch`](cli.md#ghostlab-batch) for concurrent rollout groups
and provider-native `n` sampling without a pipeline file. The local, tool-free
fast path runs requests in the host Python process; OpenShell still executes
the model client inside its sandbox.

### Web search

Set `web_search: true`, `web_search: false`, or `web_search: {mode: cached}` on
an agent. Omitting it preserves the harness's existing settings and defaults.

| Harness | `true` / `{mode: live}` | `false` | Cached |
| --- | --- | --- | --- |
| Claude | pre-approves `WebSearch` | denies `WebSearch` and `WebFetch` | unsupported |
| Codex | `web_search="live"` | `web_search="disabled"` | `web_search="cached"` |
| Copilot | explicit configuration error (headless search is not reliably supported) | excludes and denies `web_search` and `web_fetch` | unsupported |
| OpenCode | enables Exa search, allows `websearch`, and adds its endpoint to generated egress | disables `websearch`, `webfetch`, and `codesearch` | unsupported |
| Command | explicit configuration error: Ghostlab cannot control an arbitrary program's search | same | unsupported |
| OpenAI-compatible | explicit configuration error: no standard search API | no native search tools exposed | unsupported |

Unsupported modes and conflicting native search settings fail explicitly.
Reported search-tool failures make the turn fail instead of silently returning
a successful no-search answer. Existing `builtin_calls` contain search activity.
These settings control native web tools, not networking through shell commands
or user-supplied MCPs. For a strict offline experiment, also restrict those
capabilities and the sandbox's network policy.

Coding-agent sessions are tagged as synthetic: Codex gets
`originator: ghostlab`, and Copilot session ids start with Ghostlab's reserved
UUID prefix, so rollout collectors can exclude them.

## Sandbox

```yaml
sandbox:
  backend: openshell                 # or local
  image: base                        # an OpenShell image or Dockerfile
  providers: [anthropic]             # OpenShell providers holding credentials
  policy: egress.yaml                # an OpenShell policy file
  env_allowlist: [GH_TOKEN]          # host variables forwarded into the sandbox
  uploads: [{source: data, target: /sandbox/data}]
  files: {/opt/agent/share/opencode/auth.json: ~/.local/share/opencode/auth.json}
  setup_commands: ["make build"]     # run once, before the first agent turn
  workspace_excludes: [.git, __pycache__, "*.pyc"]
  # egress_endpoints: [http://host.docker.internal:11434]
  cpu: "2"
  memory: 4Gi
  keep: false                        # leave the sandbox running for debugging
```

`sandbox: local` is shorthand for `{backend: local}`.

`setup_commands` are shell strings run in order with `/bin/sh -c`, inside the
workspace copy after uploads and private files are ready. They receive the
agent's environment and run once per session, before the artifact snapshot.
Each command has `startup_timeout` seconds (default 300). Output is saved in
`setup-N.stdout.txt` and `setup-N.stderr.txt` at the run root. A failed or timed
out setup is a `sandbox_error`; no agent turn runs and partial setup is not
automatically retried within that session.

`workspace_excludes` uses the same glob rules as `artifact_excludes` when
copying the initial workspace, on both backends. OpenShell uploads a filtered
staging copy without changing host-to-sandbox path mappings. Other explicitly
uploaded programs are not filtered. Exclusions default to empty; add
`artifact_excludes` separately to omit caches created during execution.

**OpenShell** (the default) creates one sandbox per session. It uploads the
workspace to `/sandbox/<name>`, every stdio MCP's program to `/sandbox/mcp`,
and any files the harness reads by path to `/sandbox/agent`. Paths in the
command are rewritten to those locations. `files` are copied in after creation
with mode 600, so credentials can live outside the workspace. With no
providers the sandbox is created with `--no-auto-providers`. For OpenCode,
when no `policy` is given, Ghostlab generates a least-privilege egress policy
for the model's provider. The sandbox log is saved as `openshell.log`, and the
sandbox is deleted unless `keep` is set. OpenShell failures are reported as
`sandbox_error` and never fall back to local execution.

Generated egress supports Google's `generativelanguage.googleapis.com` as well
as the existing OpenCode providers. For a custom OpenCode provider, configure
its `options.config.provider.<name>.options.baseURL` and explicitly allow the
endpoint in `sandbox.egress_endpoints`. Endpoints are HTTP(S) URLs (or hostnames,
defaulting to port 443); their actual ports are preserved, and only those
host/port pairs are added.

OpenAI-compatible runs generate egress for their configured API endpoint.
Interpreter rules cover versioned Python 3 executables in `/usr/bin` and
`/usr/local/bin`, because OpenShell identifies real executable paths rather
than symlink names. Other interpreter locations need a custom policy.
Local/private IPs and local hostnames require `sandbox.egress_endpoints` or a
custom `sandbox.policy`. For a host model server reachable at port 11434:

```yaml
options:
  base_url: http://host.docker.internal:11434/v1
sandbox:
  backend: openshell
  egress_endpoints: [http://host.docker.internal:11434]
```

The hostname must resolve and be reachable from the sandbox; Ghostlab does not
expose host ports or rewrite `localhost` (which refers to the sandbox itself).
A supplied policy always takes precedence over generated egress.

**Local** runs the harness on the host, in a private copy of the workspace,
with the full host environment. The copy sits in a neutral temporary directory
while the agent runs — harnesses tell the model their working directory, and a
run directory's path names the job and item — and is moved to
`<run_dir>/workspace` afterwards. Setup commands and workspace exclusions also
apply locally. `uploads`, `files`,
and the other OpenShell settings do not apply. Use it only for agents and MCPs
you trust.

The image in [`docker/agent-sandbox.Dockerfile`](https://github.com/sajjadGG/Ghostlab/blob/main/docker/agent-sandbox.Dockerfile)
pins OpenCode and Copilot CLI builds and keeps their state outside the workspace.
