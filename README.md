<p align="center"><img src="static/ghostlablogo.png" alt="Ghostlab" width="160"></p>

# Ghostlab

**A headless runner for coding agents, and a Python SDK for composing them
into checkpointed, resumable jobs.**

Define an agent once — harness, model, instructions, skills, MCP servers,
workspace — and run it in **Claude Code, Codex, GitHub Copilot CLI,
OpenCode, or an OpenAI-compatible model API**, on your machine or inside an **NVIDIA OpenShell** sandbox. Then
chain agent calls into pipelines for evaluations, labeling, testing, or any
batch job: every item and every agent call is checkpointed, so an interrupted
run picks up where it stopped.

Ghostlab is infrastructure. It has no opinion about what your job does — an
MCP evaluation is just [one example pipeline](examples/mcp-eval/pipeline.py).

```bash
pip install ghostlab
```

## Run an agent

```yaml
# agent.yaml
name: reviewer
harness: claude            # claude | codex | copilot | opencode | command | openai-compatible
model: sonnet
instructions: Be concise.
skills: [skills/review]
mcps:
  docs: {command: node, args: [docs-mcp.js]}
workspace: repo            # the agent works on a private copy
artifacts: [REVIEW.md]     # extracted after the run (default: none); `all` = every file it wrote
web_search: false         # optional portable control; omit to keep harness defaults
sandbox: {backend: openshell, providers: [anthropic]}
```

```bash
ghostlab exec --agent agent.yaml "Review src/app.py"   # REVIEW.md lands in <run>/turn-1/artifacts/
```

```python
from ghostlab import Agent

agent = Agent.load("agent.yaml")
result = agent.run("Review src/app.py and reply with JSON")
result.status, result.answer, result.tool_calls, result.json()

with agent.session() as chat:          # multi-turn: the harness session resumes
    chat.send("Find the bug")
    chat.send("Now fix it")
```

For prepared workspaces and validated outputs, add optional
`sandbox.setup_commands`, `sandbox.workspace_excludes`, `artifact_excludes`,
and `output_schema` (artifact path to JSON Schema file). See the
[agent reference](docs/agents.md) for configuration and failure semantics.

Local Ollama, LM Studio, llama.cpp, and vLLM servers work through
`harness: openai-compatible` with `options.base_url` and a model name; no coding
CLI is needed. Start from [the native API example](examples/agents/openai-compatible.yaml).
For training consumers, `token_trace: true` captures exact token traces,
including stock vLLM token IDs and sampled log probabilities, while structured failure fields distinguish setup errors from
execution/resource failures without guessing that every SIGKILL was OOM.

## Batch rollouts

Use [the vLLM rollout config](examples/agents/vllm-rollout.yaml) for tool-free
sampling with exact token traces:

```bash
printf '%s\n' '{"prompt":"Solve 2x + 3 = 11","n":8,"options":{"seed":3}}' > requests.jsonl
ghostlab batch --agent examples/agents/vllm-rollout.yaml \
  --input requests.jsonl --concurrency 16 > results.jsonl

ghostlab exec --agent examples/agents/vllm-rollout.yaml "Solve 2x + 3 = 11" \
  --option base_url=http://localhost:8000/v1 --option temperature=0.7 --option seed=3 --json
```

Local, tool-free batches use one Python process and provider-native `n`,
with a separate persisted `Result` and trace for each sample. OpenShell
requests stay inside their sandbox; custom interpreters and runtime
environments retain process isolation. Sampling options and provider
`extra_body` fields can be overridden per group, and `reasoning_content`
is preserved separately from the final answer. See the
[batch CLI reference](docs/cli.md#ghostlab-batch) for input, concurrency,
directory, timeout, and failure semantics.

## Compose a pipeline

```python
from ghostlab import Agent, Pipeline, stage

@stage                                   # one output per item
def describe(ctx, target):
    explorer = ctx.agent("assistant").with_mcp(target["id"], target["mcp"])
    return {**target, "capabilities": ctx.run(explorer, "What can this MCP do? JSON.").json()}

@stage(fan_out=True)                     # a list: each element becomes an item
def scenarios(ctx, target):
    return ctx.run(ctx.agent("planner"), f"Write test goals for {target}. JSON list.").json()

@stage(concurrency=4, retries=1)         # parallel, retried on failure
def evaluate(ctx, scenario):
    ...

@stage(gather=True)                      # every surviving item at once
def report(ctx, results):
    ...

pipeline = Pipeline("mcp-eval", [describe, scenarios, evaluate, report],
                    params={"assistant": Agent.load("agents/assistant.yaml"),
                            "planner": Agent.load("agents/planner.yaml")})
```

```bash
ghostlab run pipeline.py --input targets.jsonl                  # run
ghostlab run pipeline.py                                        # resume
ghostlab run pipeline.py --param assistant=agents/codex.yaml    # swap an agent
ghostlab status runs/mcp-eval
```

- **Checkpointed:** each item's outcome is saved as it finishes. So is each
  agent call inside an item, so an item that failed halfway reuses the calls
  that completed.
- **Resumable:** re-running skips done items and retries failed ones. A changed
  input, parameter, or stage `version` recomputes only what it affects.
- **Classified failures:** `timed_out`, `model_unavailable`, `sandbox_error`,
  `harness_error`, and `agent_error` are kept apart, so "the agent got it wrong"
  never looks like "the infrastructure broke".

## Examples

| Example | What it shows |
| --- | --- |
| [`examples/mcp-eval`](examples/mcp-eval/pipeline.py) | describe an MCP → generate scenarios → emulated-user conversations judged by an agent → report |
| [`examples/llm-visibility`](examples/llm-visibility/pipeline.py) | do AI assistants recommend a business, and how differently do they answer? customer personas → their queries → five model/harness pairs → graded recommendations and answer diversity |
| [`examples/batch-label`](examples/batch-label/pipeline.py) | label a dataset with eight agents in parallel, validating every answer |
| [`examples/release-notes`](examples/release-notes/agent.yaml) | one configured agent with instructions, a skill, and a workspace |
| [`examples/agents`](examples/agents) | a starting config for each harness |

## Documentation

<https://sajjadgg.github.io/Ghostlab/> — [getting started](docs/getting-started.md),
[agents](docs/agents.md), [pipelines](docs/pipelines.md), [CLI](docs/cli.md).

## License

MIT
