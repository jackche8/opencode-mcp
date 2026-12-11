"""Profile layout for append/replace prompt modes: AGENTS.md vs agents/<id>.md & V2 policies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from oc_hub.logic.sdk_adapter import sdk_error_to_hub_error
from oc_sdk.acp_client import AcpClient
from oc_sdk.errors import OcValidationError
from oc_sdk.profile_store import (
    MAX_SYSTEM_PROMPT_BYTES,
    ProfileStore,
    launch_custom_agent,
    validate_system_prompt,
)
from oc_sdk.types import McpServerConfig, McpTransport, SystemPromptMode

SUPERVISOR_PROMPT = "You are the supervisor."
GLOBAL_AGENTS_RULES = "Global AGENTS rules."


def _make_global_opencode(tmp_path: Path) -> Path:
    oc_dir = tmp_path / "opencode_global"
    oc_dir.mkdir(parents=True)
    (oc_dir / "AGENTS.md").write_text(GLOBAL_AGENTS_RULES, encoding="utf-8")
    (oc_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "providers": {"custom": {"settings": {"baseURL": "https://example.invalid/v1"}}},
                "mcp": {
                    "servers": {
                        "user_global_mcp": {"type": "local", "command": ["echo", "global"]}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return oc_dir


def _make_workspace_with_self_hub(tmp_path: Path) -> Path:
    cwd = tmp_path / "ws"
    (cwd / ".opencode").mkdir(parents=True)
    (cwd / ".git").mkdir()
    (cwd / ".opencode" / "opencode.jsonc").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "oc-hub": {"type": "local", "command": ["oc-agent", "mcp"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return cwd


def _build(
    store: ProfileStore,
    cwd: Path,
    prompt: str,
    mode: SystemPromptMode = SystemPromptMode.APPEND,
) -> Path:
    return store.build_profile(
        agent_id="agt_rules",
        cwd=cwd,
        system_prompt=prompt,
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
        system_prompt_mode=mode,
    )


def test_acp_argv_launches_opencode_acp_with_isolated_xdg(tmp_path: Path) -> None:
    prof = tmp_path / "prof"
    client = AcpClient(
        opencode_bin="/opt/bin/opencode", profile_dir=prof, agent_id="agt_x", custom_agent=None
    )
    argv = client.build_argv()
    assert "--agent" not in argv
    assert f"XDG_CONFIG_HOME={prof / 'xdg_config'}" in argv
    assert "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1" in argv
    assert argv[-2:] == ["/opt/bin/opencode", "acp"]


def test_profile_writes_mode_specific_prompt_and_v2_policy_shield(tmp_path: Path) -> None:
    oc_global = _make_global_opencode(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", oc_global)

    # Append mode: writes isolated AGENTS.md, no agents/<id>.md, carries over providers, locks MCPs
    prof = _build(store, cwd, "  Review code only.\n", SystemPromptMode.APPEND)
    oc_dir = prof / "xdg_config" / "opencode"
    rules = oc_dir / "AGENTS.md"
    custom_md = oc_dir / "agents" / "agt_rules.md"
    assert rules.is_file() and not rules.is_symlink()
    assert rules.read_text(encoding="utf-8") == "Review code only.\n"
    assert not custom_md.exists()

    cfg = json.loads((oc_dir / "opencode.jsonc").read_text(encoding="utf-8"))
    assert "providers" in cfg and "custom" in cfg["providers"]
    assert cfg["policies"] == [{"action": "mcp.use", "resource": "*", "effect": "deny"}]
    assert cfg["mcp"]["servers"]["oc-hub"] == {
        "type": "local",
        "command": ["/bin/false"],
        "disabled": True,
    }
    assert "user_global_mcp" not in cfg["mcp"]["servers"]

    # Replace mode: removes AGENTS.md and writes V2 agents/<id>.md; allowed MCP appears in policies
    prof_rep = store.build_profile(
        agent_id="agt_rules",
        cwd=cwd,
        system_prompt="Review with tool.",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[
            McpServerConfig(name="helper", transport=McpTransport.STDIO, command="helper-bin")
        ],
        system_prompt_mode=SystemPromptMode.REPLACE,
    )
    oc_dir_rep = prof_rep / "xdg_config" / "opencode"
    assert not (oc_dir_rep / "AGENTS.md").exists()
    custom_text = (oc_dir_rep / "agents" / "agt_rules.md").read_text(encoding="utf-8")
    assert "mode: primary\n" in custom_text
    assert custom_text.endswith("---\nReview with tool.\n")

    cfg_rep = json.loads((oc_dir_rep / "opencode.jsonc").read_text(encoding="utf-8"))
    assert cfg_rep["policies"] == [
        {"action": "mcp.use", "resource": "*", "effect": "deny"},
        {"action": "mcp.use", "resource": "helper", "effect": "allow"},
    ]
    assert cfg_rep["mcp"]["servers"]["helper"] == {"type": "local", "command": ["helper-bin"]}
    assert cfg_rep["mcp"]["servers"]["oc-hub"]["disabled"] is True

    # Empty prompt -> neither AGENTS.md nor agents/ exists
    prof_empty = _build(store, cwd, "   \n", SystemPromptMode.APPEND)
    oc_empty = prof_empty / "xdg_config" / "opencode"
    assert not (oc_empty / "AGENTS.md").exists()
    assert not (oc_empty / "agents").exists()

    # Global AGENTS.md is never modified or leaked
    assert (oc_global / "AGENTS.md").read_text(encoding="utf-8") == GLOBAL_AGENTS_RULES


def test_launch_custom_agent_four_combinations() -> None:
    assert launch_custom_agent("agt_1", "Be concise.", SystemPromptMode.APPEND) is None
    assert launch_custom_agent("agt_1", "   \n", SystemPromptMode.APPEND) is None
    assert launch_custom_agent("agt_1", "Be concise.", SystemPromptMode.REPLACE) == "agt_1"
    assert launch_custom_agent("agt_1", "   \n", SystemPromptMode.REPLACE) is None


def test_rebuild_cleans_stale_prompt_and_agents_layout(tmp_path: Path) -> None:
    oc_global = _make_global_opencode(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", oc_global)

    oc_dir = store.opencode_config_dir("agt_rules")
    (oc_dir / "agents").mkdir(parents=True)
    (oc_dir / "agents" / "stale_other.md").write_text("---\nmode: primary\n---\n", "utf-8")
    (oc_dir / "AGENTS.md").symlink_to(oc_global / "AGENTS.md")

    _build(store, cwd, "", SystemPromptMode.APPEND)
    assert not (oc_dir / "AGENTS.md").exists() and not (oc_dir / "AGENTS.md").is_symlink()
    assert not (oc_dir / "agents").exists()

    _build(store, cwd, "Own prompt.", SystemPromptMode.REPLACE)
    assert not (oc_dir / "AGENTS.md").exists()
    assert sorted(p.name for p in (oc_dir / "agents").iterdir()) == ["agt_rules.md"]
    assert (oc_global / "AGENTS.md").read_text(encoding="utf-8") == GLOBAL_AGENTS_RULES


def test_validate_system_prompt_enforces_24kb_limit() -> None:
    ok_prompt = "a" * MAX_SYSTEM_PROMPT_BYTES
    assert validate_system_prompt(f"  {ok_prompt}  ") == ok_prompt

    too_big = "a" * (MAX_SYSTEM_PROMPT_BYTES + 1)
    with pytest.raises(OcValidationError) as exc_info:
        validate_system_prompt(too_big)
    assert exc_info.value.code == "SYSTEM_PROMPT_TOO_LARGE"
    assert sdk_error_to_hub_error(exc_info.value).status_code == 400
