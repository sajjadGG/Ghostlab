from __future__ import annotations

import json
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from ghostlab import Agent, ConfigError
from ghostlab.harnesses import (
    GHOSTLAB_COPILOT_SESSION_PREFIX,
    HARNESSES,
    codex_mcp_overrides,
)

MCPS = {
    "tiny": {"command": "node", "args": ["/srv/tiny.js"], "env": {"LEVEL": "1"}},
    "hub": {"url": "https://hub.example/mcp", "headers": {"Authorization": "Bearer ${HUB_TOKEN}"}},
}


def identity(value):
    return str(value)


def build(agent: Agent, *, sandboxed: bool = False, inside=identity):
    return HARNESSES[agent.harness].invocation(agent, workdir="/work", inside=inside,
                                               sandboxed=sandboxed)


def agent(harness: str, **extra) -> Agent:
    return Agent.from_dict({"harness": harness, "model": "m-1", "mcps": MCPS, **extra})


def test_prompt_preamble_carries_instructions_files_and_skills(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Never publish.")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/SKILL.md").write_text("Group by Added/Fixed.")
    configured = Agent.from_dict({"harness": "claude", "instructions": "Be concise.",
                                  "instruction_files": ["AGENTS.md"], "skills": ["notes"]},
                                 base=tmp_path)
    prompt = HARNESSES["claude"].prompt(configured, "Draft notes")
    for text in ("Be concise.", "Never publish.", "## Skill: notes", "Task:\nDraft notes"):
        assert text in prompt
    # OpenCode loads files and skills natively, so only free text travels.
    native = HARNESSES["opencode"].prompt(configured.with_(harness="opencode"), "Draft notes")
    assert "Never publish." not in native and "Be concise." in native
    assert HARNESSES["claude"].prompt(Agent(harness="claude"), "hi") == "hi"


def test_claude_command_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_TOKEN", "secret")
    invocation = build(agent("claude", options={"allow_tools": ["Read"], "max_turns": 5}))
    argv = invocation.argv
    assert argv[:2] == ["claude", "-p"] and invocation.stdin
    assert argv[argv.index("--model") + 1] == "m-1"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__tiny,mcp__hub,Read"
    config = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]
    assert config["tiny"] == {"type": "stdio", "command": "node", "args": ["/srv/tiny.js"],
                              "env": {"LEVEL": "1"}}
    assert config["hub"]["headers"] == {"Authorization": "Bearer secret"}
    resumed = HARNESSES["claude"].resume(invocation, "s-1", False)
    assert resumed.argv[-2:] == ["--resume", "s-1"]


def test_codex_maps_mcps_and_resumes_after_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_TOKEN", "secret")
    invocation = build(agent("codex", options={"reasoning_effort": "high"}))
    argv = invocation.argv
    assert 'mcp_servers.tiny.command="node"' in argv
    assert 'mcp_servers.tiny.args=["/srv/tiny.js"]' in argv
    assert 'mcp_servers.hub.bearer_token_env_var="HUB_TOKEN"' in argv
    assert invocation.env["HUB_TOKEN"] == "secret"  # read inside codex, not baked into argv
    assert invocation.env["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] == "ghostlab"
    assert argv[-4:] == ["exec", "--json", "--skip-git-repo-check", "-"]
    resumed = HARNESSES["codex"].resume(invocation, "th-1", False).argv
    assert resumed[resumed.index("exec"):][:3] == ["exec", "resume", "th-1"]


def test_codex_header_shapes() -> None:
    hub = Agent.from_dict({"harness": "codex", "mcps": {
        "k": {"url": "u", "headers": {"X-Key": "${API_KEY}", "X-Team": "qa"}}}})
    args, _ = codex_mcp_overrides(hub.mcps, identity)
    assert 'mcp_servers.k.env_http_headers.X-Key="API_KEY"' in args
    assert 'mcp_servers.k.http_headers.X-Team="qa"' in args


def test_copilot_tags_sessions_locally_and_continues_in_a_sandbox() -> None:
    local = build(agent("copilot", options={"agent": "notes", "deny_tools": ["shell"],
                                            "reasoning_effort": "low",
                                            "available_tools": ["web_fetch", "view"]}))
    argv = local.argv
    assert not local.stdin and argv[-1] == "--prompt"
    assert argv[argv.index("--session-id") + 1].startswith(GHOSTLAB_COPILOT_SESSION_PREFIX)
    assert argv[argv.index("--reasoning-effort") + 1] == "low"
    assert ["--agent", "notes"] == argv[argv.index("--agent"):argv.index("--agent") + 2]
    assert ["--deny-tool", "shell"] == argv[argv.index("--deny-tool"):argv.index("--deny-tool") + 2]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--available-tools"] == ["web_fetch", "view"]
    assert json.loads(argv[argv.index("--additional-mcp-config") + 1])["mcpServers"]["tiny"]["type"] == "local"
    assert HARNESSES["copilot"].resume(local, "x", False) is local
    boxed = build(agent("copilot"), sandboxed=True)
    assert "--session-id" not in boxed.argv and "--no-remote" not in boxed.argv
    resumed = HARNESSES["copilot"].resume(boxed, "x", True).argv
    assert resumed[-2:] == ["--continue", "--prompt"]


def test_opencode_config_travels_inline_with_sandbox_paths(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/SKILL.md").write_text("x")
    configured = Agent.from_dict({
        "harness": "opencode", "model": "anthropic/claude", "skills": ["notes"], "mcps": MCPS,
        "options": {"config": {"permission": {"edit": "allow"}}},
    }, base=tmp_path)
    invocation = build(configured, sandboxed=True,
                       inside=lambda p: str(p).replace(str(tmp_path), "/sandbox/agent"))
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert config["permission"]["edit"] == "allow" and config["permission"]["bash"] == "deny"
    assert config["skills"]["paths"] == ["/sandbox/agent/notes"]
    assert config["mcp"]["tiny"]["command"] == ["node", "/srv/tiny.js"]
    assert config["mcp"]["hub"]["type"] == "remote"
    assert invocation.env["XDG_DATA_HOME"] == "/opt/agent/share"
    assert HARNESSES["opencode"].egress(configured)[0][-1] == "api.anthropic.com"


def test_command_harness_prompt_modes() -> None:
    by_arg = Agent(harness="command", options={"command": ["my-agent", "--go"], "prompt": "arg"})
    assert not build(by_arg).stdin
    with pytest.raises(ValueError, match="options.output"):
        build(by_arg.with_(options={"command": ["x"], "output": "xml"}))


def test_web_search_maps_to_native_controls() -> None:
    enabled = build(agent("claude", web_search=True, options={"allow_tools": ["Read"]})).argv
    assert enabled[enabled.index("--allowedTools") + 1] == "mcp__tiny,mcp__hub,Read,WebSearch"
    disabled = build(agent("claude", web_search=False)).argv
    assert disabled[disabled.index("--disallowedTools") + 1] == "WebSearch,WebFetch"
    for setting, mode in ((True, "live"), (False, "disabled"), ({"mode": "cached"}, "cached")):
        assert f'web_search="{mode}"' in build(agent("codex", web_search=setting)).argv
    assert not any("web_search=" in arg for arg in build(agent("codex")).argv)
    copilot = build(agent("copilot", web_search=False)).argv
    assert [copilot[i + 1] for i, arg in enumerate(copilot) if arg == "--excluded-tools"] == [
        "web_search", "web_fetch",
    ]


def test_opencode_search_enables_headless_permission_and_egress() -> None:
    configured = agent("opencode", model="anthropic/claude", web_search=True)
    invocation = build(configured)
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert invocation.env["OPENCODE_ENABLE_EXA"] == "1"
    assert config["permission"]["websearch"] == "allow"
    assert config["tools"]["websearch"] is True
    assert "mcp.exa.ai" in HARNESSES["opencode"].egress(configured)[0]
    disabled = build(configured.with_(web_search=False))
    config = json.loads(disabled.env["OPENCODE_CONFIG_CONTENT"])
    assert disabled.env["OPENCODE_ENABLE_EXA"] == "0"
    assert config["permission"]["websearch"] == "deny"
    assert config["tools"]["websearch"] is False
    assert config["permission"]["webfetch"] == "deny"


@pytest.mark.parametrize("harness, options", [
    ("claude", {"deny_tools": ["Web*"]}),
    ("claude", {"extra_args": ["--tools", ""]}),
    ("codex", {"extra_args": ["-c", 'web_search="disabled"']}),
    ("opencode", {"config": {"permission": {"websearch": "deny"}}}),
])
def test_web_search_rejects_conflicting_native_options(harness, options) -> None:
    with pytest.raises(ConfigError, match="conflicts"):
        build(agent(harness, web_search=True, options=options))


def test_failed_search_is_not_a_successful_turn() -> None:
    configured = agent("claude", web_search=True)
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "search", "name": "WebSearch", "input": {"query": "x"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "search", "is_error": True,
             "content": "permission denied"}]}},
        {"type": "result", "subtype": "success", "result": "I could not search."},
    ]
    parsed = HARNESSES["claude"].parse(build(configured), "\n".join(map(json.dumps, events)), configured)
    assert parsed.errors == ["web_search failed: permission denied"]


def test_google_and_explicit_local_provider_egress() -> None:
    from ghostlab import Sandbox, SandboxError
    from ghostlab.sandbox import render_egress_policy
    import yaml

    google = Agent(harness="opencode", model="google/gemini")
    assert "generativelanguage.googleapis.com" in HARNESSES["opencode"].egress(google)[0]
    local = Agent(harness="opencode", model="local/model", options={"config": {
        "provider": {"local": {"options": {"baseURL": "http://host.docker.internal:11434/v1"}}},
    }})
    with pytest.raises(SandboxError, match="sandbox_policy_missing"):
        HARNESSES["opencode"].egress(local)
    local = local.with_(sandbox=Sandbox(egress_endpoints=["http://host.docker.internal:11434"]))
    hosts, binaries = HARNESSES["opencode"].egress(local)
    policy = yaml.safe_load(render_egress_policy(hosts, binaries))
    assert {"host": "host.docker.internal", "port": 11434} in policy["network_policies"]["agent_provider"]["endpoints"]


def test_native_harness_requires_opt_in_for_local_sandbox_endpoints(monkeypatch) -> None:
    from ghostlab import Sandbox, SandboxError

    native = Agent(harness="openai-compatible", model="local",
                   options={"base_url": "http://127.0.0.1:8000/v1", "api_key_env": "MODEL_KEY"})
    with pytest.raises(SandboxError, match="local/private"):
        HARNESSES["openai-compatible"].egress(native)
    native = native.with_(sandbox=Sandbox(egress_endpoints=["http://127.0.0.1:8000"]))
    endpoints, binaries = HARNESSES["openai-compatible"].egress(native)
    assert endpoints[0] == "http://127.0.0.1:8000/v1"
    for executable in ("/usr/bin/python3.12", "/usr/local/bin/python3.13"):
        assert any(fnmatchcase(executable, pattern) for pattern in binaries)
    monkeypatch.setenv("MODEL_KEY", "test-only-secret")
    invocation = build(native)
    assert invocation.env["MODEL_KEY"] == "test-only-secret"
    assert not any("test-only-secret" in value for value in invocation.argv)


@pytest.mark.parametrize("options, match", [
    ({"base_url": "file:///tmp/model"}, "HTTP"),
    ({"base_url": "https://user:secret@example.com/v1"}, "credentials"),
    ({"base_url": "http://localhost:0/v1"}, "ports"),
    ({"base_url": "http://localhost/v1", "max_turns": 0}, "max_turns"),
    ({"base_url": "http://localhost/v1", "tools": ["unknown"]}, "tools"),
    ({"base_url": "http://localhost/v1", "api_key": "inline-key"}, "unknown"),
])
def test_native_config_rejects_invalid_or_ignored_options(options, match) -> None:
    with pytest.raises(ConfigError, match=match):
        Agent(harness="openai-compatible", model="local", options=options)


def test_codex_search_failures_do_not_silently_succeed() -> None:
    configured = agent("codex", web_search=True)
    event = {"type": "item.completed", "item": {"type": "web_search", "status": "failed",
                                               "error": "permission denied"}}
    parsed = HARNESSES["codex"].parse(build(configured), json.dumps(event), configured)
    assert parsed.errors == ["web_search failed: permission denied"]


def test_opencode_search_permissions_take_precedence_over_wildcards() -> None:
    configured = agent("opencode", web_search=True, options={
        "config": {"permission": {"websearch": "allow", "*": "deny"}},
    })
    permissions = json.loads(build(configured).env["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert list(permissions)[-1] == "websearch" and permissions["websearch"] == "allow"
    disabled = configured.with_(web_search=False, options={
        "config": {"permission": {"websearch": "allow", "*": "allow"}},
    })
    permissions = json.loads(build(disabled).env["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert list(permissions)[-3:] == ["websearch", "webfetch", "codesearch"]
    assert permissions["websearch"] == "deny"
