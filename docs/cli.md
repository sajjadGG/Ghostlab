# CLI

```text
ghostlab exec    run one agent on one task
ghostlab batch   run concurrent rollout groups and emit JSONL results
ghostlab run     run or resume a pipeline
ghostlab status  summarize a pipeline run
```

Exit codes: `0` success, `1` the task or some items failed, `2` invalid
configuration.

## `ghostlab exec`

```bash
ghostlab exec --agent agent.yaml "Draft release notes into RELEASE.md" --collect RELEASE.md
echo "Summarize this" | ghostlab exec --agent agent.yaml -
ghostlab exec --agent agent.yaml "Build the report" --artifact report.md --artifact charts/
```

| Flag | Meaning |
| --- | --- |
| `--agent PATH` | agent config (required) |
| `TASK` / `-` / `--prompt-file PATH` | the task, inline, from stdin, or from a file |
| `--harness`, `--model`, `--timeout`, `--workspace` | override the config |
| `--option KEY=VALUE` | override a harness option (repeatable); parse `VALUE` as JSON when possible, otherwise keep it as text |
| `--sandbox openshell\|local` | override the execution boundary |
| `--provider NAME` | attach an OpenShell provider (repeatable) |
| `--collect PATH` | copy a workspace path into the run dir (repeatable) |
| `--artifact PATH` | extract a file or folder into `turn-1/artifacts/` (repeatable); `all` extracts every file the agent wrote. Replaces the config's `artifacts`; missing ones are listed on stderr and in `missing_artifacts` |
| `--run-dir DIR` | where to keep the trace (default `runs/<timestamp>-<agent>`) |
| `--json` | print the full result instead of the answer |

The answer goes to stdout, and the status line and run directory go to stderr.

The agent config can also select `harness: openai-compatible` for local or
hosted Chat Completions APIs, portable `web_search` controls, setup/exclusion
settings, `output_schema` contracts, and `token_trace` capture. See the
[agent reference](agents.md) for those options. Contract failures exit `1`;
unsupported capabilities are configuration errors (exit `2`). `--json` includes
optional failure metadata and a reference to any captured token trace.

Option overrides merge with the config's `options`; repeated keys use the last
value. Nested values such as `extra_body` are replaced as a whole, not deep-merged:

```bash
ghostlab exec --agent examples/agents/vllm-rollout.yaml "Solve 2x + 3 = 11" \
  --option base_url=http://localhost:8000/v1 \
  --option temperature=0.7 --option seed=3 --option max_tokens=512 --json
```

## `ghostlab batch`

```bash
ghostlab batch --agent examples/agents/vllm-rollout.yaml \
  --input requests.jsonl --concurrency 16 --run-dir runs/rollouts > results.jsonl
```

Each JSONL line describes one input group:

```json
{"prompt":"Solve 2x + 3 = 11","n":8,"options":{"seed":3}}
{"prompt":"What is 7 squared?","model":"Qwen/Qwen3-0.6B","run_dir":"runs/problem-2","n":8,"options":{"seed":4,"temperature":0.8}}
```

| Request field | Meaning |
| --- | --- |
| `prompt` | required non-empty text |
| `model` | optional model override |
| `options` | optional mapping merged over agent options, without deep merging |
| `n` | positive integer sample count; default `1` |
| `run_dir` | optional per-group directory, relative to the current working directory or absolute |

| Flag | Meaning |
| --- | --- |
| `--agent PATH` | agent config (required) |
| `--input PATH` | JSONL rollout specs (required); JSON/YAML lists also work |
| `--concurrency N` | maximum concurrently executing input groups; default `8` |
| `--run-dir DIR` | parent for default group directories; default `runs/<timestamp>-<agent>` |

Stdout contains one JSON `Result` per sample, in input order and then sample
index order, even when requests finish out of order. Results are also persisted
on disk. Groups without their own `run_dir` use `request-000001`, and so on,
under the batch root. A single sample uses `<group>/turn-1`; multiple samples
use `<group>/sample-1/turn-1`, `<group>/sample-2/turn-1`, and so on. Each has its
own prompt, event stream, answer, result, artifacts, and optional token trace.

For `openai-compatible` with `tools: []`, `n > 1` makes **one** Chat Completions
request with native `n`. The provider must support `n` and return exactly that
many uniquely indexed choices. With 16 concurrent groups and `n: 8`, up to 128
samples can be in flight. Local mode with the default interpreter executes
these requests in the existing Python process, without spawning a Python
worker per rollout. API-key values in `agent.env` are supported on this fast
path. A custom `options.bin` or other explicit runtime environment variables
(for example proxy or certificate settings) retain worker-process execution
so their semantics are preserved.

OpenShell always runs the model client inside its sandbox, not on the host.
Native alternatives share one prepared workspace and setup per group, but
each result is extracted and validated independently. Other harnesses and
tool-enabled native agents run independent sessions, sequentially within each
group and concurrently across groups. They do not use provider-native `n`.
The host's working directory and environment are never changed by batch workers.

The request timeout and agent turn timeout are enforced for local HTTP calls,
including responses that keep trickling bytes. An HTTP request timeout is
`model_unavailable`; exhausting the agent's turn timeout is `timed_out`.
OS DNS resolution is synchronous on the in-process path; set `options.bin`
to a Python interpreter if DNS also needs an externally enforced process timeout.
Native groups share one turn-timeout budget.

One failed choice does not change successful choices' statuses. Provider or
setup failures before choices arrive produce a failed result for every sample.
Truncation, contract failures, and resource evidence retain the usual result
semantics. Exit codes are `0` when all samples complete, `1` when any fail, and
`2` for invalid input/configuration. All specs are validated before execution;
per-group directories must be absent or empty and must not overlap, including
through symlinks. A batch does not resume or retry; use `ghostlab run` for
checkpointed pipelines.

## `ghostlab run`

```bash
ghostlab run examples/mcp-eval/pipeline.py --input examples/mcp-eval/targets.jsonl
ghostlab run examples/mcp-eval/pipeline.py                   # resume
ghostlab run pipeline.py:nightly --params params.yaml --param max_turns=6
```

| Flag | Meaning |
| --- | --- |
| `FILE.py[:NAME]` | the module holding the `Pipeline` (`NAME` when it defines several) |
| `--input PATH` | items as `.jsonl`, JSON, or YAML (repeatable); omit to reuse the recorded inputs |
| `--param KEY=VALUE` | a parameter; `VALUE` is parsed as JSON when it can be, otherwise kept as a string |
| `--params PATH` | parameters from a YAML/JSON mapping |
| `--run-dir DIR` | run directory (default `runs/<pipeline name>`, so re-running resumes) |

An agent parameter can be a config path (`--param judge=agents/judge.yaml`) or
inline JSON (`--param 'judge={"harness": "claude", "model": "opus"}'`).

## `ghostlab status`

```bash
ghostlab status runs/mcp-eval
```

Prints done, cached, and failed counts per stage and lists the failed items.
Exits `1` when the run is incomplete or has failures.
