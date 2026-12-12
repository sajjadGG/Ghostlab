---
name: ghostlab
description: Run a configured coding agent (Claude Code, Codex, Copilot CLI, OpenCode, or an OpenAI-compatible API) headlessly on a task — locally or sandboxed in NVIDIA OpenShell — or write a Ghostlab pipeline that chains agent calls into a checkpointed, resumable job (evaluations such as MCP or skill evals, dataset labeling, test generation, any batch agent work). Use when asked to run an agent on a task in a sandbox, to run many agent tasks over a dataset, to build an agentic eval, or to resume or inspect a Ghostlab run.
---

# Ghostlab

Ghostlab is infrastructure for headless agent work:

- an **agent** (YAML/JSON or Python) = harness + model + instructions + skills
  + MCPs + workspace + sandbox;
- a **run** of it = `Result` with `status`, `answer`, `tool_calls`, `.json()`;
- a **pipeline** = stages that map, fan out, or gather items, where every item
  and every agent call is checkpointed, so re-running resumes.

## One task

```bash
ghostlab exec --agent agent.yaml "task" [--sandbox local] [--collect OUT.md] [--json]
```

A minimal agent:

```yaml
harness: claude        # claude | codex | copilot | opencode | command | openai-compatible
model: sonnet
instructions: Be concise.
skills: [skills/x]
mcps: {docs: {command: node, args: [docs-mcp.js]}}
workspace: repo        # always a private copy
sandbox: {backend: openshell, providers: [anthropic]}   # or: sandbox: local
```

The answer goes to stdout. The trace is in `runs/<stamp>-<name>/turn-1/`
(`prompt.txt`, `stdout.txt`, `stderr.txt`, `answer.md`, `result.json`).

For local/hosted Chat Completions APIs, select `harness: openai-compatible`,
set `model` and `options.base_url`, and optionally name `options.api_key_env`.
Its default tools are read-only; opt into `write_file` and `run_command`
explicitly. Use `sandbox.egress_endpoints` to allow local model endpoints
inside OpenShell; `localhost` there is the sandbox, not the host.

Optional controls include `web_search`, `sandbox.setup_commands`,
`sandbox.workspace_excludes`, `artifact_excludes`, and `output_schema`
(artifact paths mapped to JSON Schema files). See the
[agent reference](https://sajjadgg.github.io/Ghostlab/agents/) for supported
search modes, schema validation, and exact token-trace capture.

Override harness settings without rewriting the config:

```bash
ghostlab exec --agent vllm.yaml "task" \
  --option temperature=0.7 --option seed=3 --option max_tokens=512 --json
```

`--option KEY=VALUE` is repeatable, parses JSON values, and merges into the
existing options. Native options include `seed`, `top_p`, `logprobs`, and
provider-specific `extra_body`. Native reasoning is saved separately as
`Result.reasoning_content`.

## Tool-free rollout batches

```bash
ghostlab batch --agent vllm.yaml --input requests.jsonl --concurrency 16 > results.jsonl
```

Each input line has `prompt` and optional `model`, `run_dir`, `options`, and
positive sample count `n`. For example:

```json
{"prompt":"Solve 2x + 3 = 11","n":8,"options":{"seed":3}}
```

With `openai-compatible` and `tools: []`, samples use one native `n` request
per input group. Local mode uses an in-process fast path unless a custom
interpreter or runtime environment requires a worker; OpenShell never bypasses
its sandbox. Concurrency limits groups, not individual samples. Results are
JSONL in input/sample order, with separate persisted traces under
`<group>/sample-N/turn-1` (`<group>/turn-1` for one sample). Use fresh,
non-overlapping group directories. Batch does not resume or retry.

For stock vLLM, set `token_trace: true`, `options.logprobs: true`, and
`options.extra_body: {return_token_ids: true}`. Trace construction uses actual
prompt/completion IDs and sampled probabilities, never retokenized text.
Add `chat_template_kwargs: {enable_thinking: false}` to `extra_body` when
appropriate for Qwen3. Top-level option overrides are shallow, so replacing
`extra_body` must retain any provider fields you still need.

## Many tasks: write a pipeline

```python
from ghostlab import Agent, Pipeline, stage

@stage(concurrency=4, retries=1)
def work(ctx, item):
    reply = ctx.run(ctx.agent("worker"), f"... {item['text']} ... Reply with JSON.")
    data = reply.json()                 # raise if the answer is unusable -> retried
    return {**item, **data}

pipeline = Pipeline("job", [work], params={"worker": Agent.load("worker.yaml")})
```

```bash
ghostlab run job.py --input items.jsonl         # results: runs/job/results.jsonl
ghostlab run job.py                             # resume after a crash or a failure
ghostlab status runs/job
```

Building blocks:

- `@stage(fan_out=True)` returns a list, and each element becomes an item;
  `@stage(gather=True)` receives all items at once (for reports); returning
  `None` from a map stage drops the item.
- `ctx.session(agent)` holds a multi-turn conversation that resumes the
  harness session — use it for emulated users.
- `agent.with_(model=..., instructions=...)` and `agent.with_mcp(name, spec)`
  derive variants. Pass agents as params so `--param worker=other.yaml` swaps
  them without code changes.
- Bump `@stage(version="2")` after changing a stage's logic to recompute it.

`examples/mcp-eval/pipeline.py` is a full evaluation pipeline: describe the
MCP → generate scenarios → run emulated-user conversations and judge them →
report.

## Reading failures

`Result.status` separates the causes:

| Status | Meaning — what to do |
| --- | --- |
| `agent_error` | the harness exited non-zero; read `turn-N/stderr.txt` |
| `model_unavailable` | quota, auth, or an unsupported model; change the model or the credentials |
| `timed_out` | raise the agent's `timeout` |
| `sandbox_error` | OpenShell failed (gateway, image, policy); check `openshell status` and `openshell.log` |
| `harness_error` | the CLI binary, provider response, or emitted token trace was invalid |
| `output_contract_failed` | a required JSON artifact was missing, invalid JSON, or failed its schema |

Use `failure_kind` and `failure_phase` to distinguish setup, execution, and
fetch failures before choosing a retry or reward policy. SIGKILL alone is not
OOM evidence; consult `oom_killed` and `resource_error`. With
`token_trace: true`, `result.token_trace` references a validated
`artifacts/token-trace.json` when the producer can supply exact token data.

A failed pipeline item keeps its traceback in `<NN-stage>/<key>/item.json` and
the traces of failed attempts under `attempts/N/`.

## Learnings

OpenShell network rules match real executable paths, not symlink names.
For interpreters, use versioned paths or narrow image-directory globs such
as `/usr/bin/python3*`; see the
[upstream network rules](https://github.com/NVIDIA/OpenShell/blob/main/docs/how-it-works/policies/network-rules.mdx).
