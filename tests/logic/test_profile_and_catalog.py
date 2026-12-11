"""Unit tests for Subtask 1: models, catalog, 3-source mcp_catalog, and zero-leak ProfileStore."""

from __future__ import annotations

import json
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError

from oc_hub.config import HubConfig
from oc_hub.logic.guide import (
    HELP_TITLE,
    MCP_TOOL_COUNT,
    build_help_markdown,
    build_mcp_instructions,
    render_help_html,
)
from oc_hub.logic.models import (
    CreateAgentRequest,
    CreatePresetRequest,
    McpCatalogRef,
    McpCatalogSource,
    McpServerInput,
    McpServerStored,
    McpTransport,
    Origin,
    UpdateAgentRequest,
    UpdatePresetRequest,
    build_wait_command,
    merge_custom_mcp_secrets,
)
from oc_hub.logic.sdk_adapter import (
    SDK_ERROR_STATUS_MAP,
    hub_catalog_ref_to_sdk,
    sdk_catalog_ref_to_hub,
    sdk_catalog_result_to_hub,
    sdk_error_to_hub_error,
)
from oc_sdk.catalog import (
    DEFAULT_MODEL,
    ModelCatalog,
    parse_opencode_models_output,
)
from oc_sdk.errors import OcSdkError, OcValidationError
from oc_sdk.mcp_catalog import (
    discover_mcp_catalog,
    find_project_opencode_mcp_configs,
    resolve_catalog_refs_for_profile,
    resolve_mcp_server_names,
    strip_jsonc_comments,
)
from oc_sdk.profile_store import MAX_SYSTEM_PROMPT_BYTES, ProfileStore
from oc_sdk.types import (
    McpCatalogRef as SdkMcpCatalogRef,
)
from oc_sdk.types import (
    McpCatalogSource as SdkMcpCatalogSource,
)
from oc_sdk.types import (
    McpTransport as SdkMcpTransport,
)


def _make_fake_opencode_global(tmp_path: Path) -> Path:
    oc_dir = tmp_path / "fake_opencode_global"
    oc_dir.mkdir(parents=True)
    (oc_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "providers": {"custom": {"settings": {"baseURL": "https://example.invalid"}}},
                "mcp": {
                    "servers": {
                        "codegraph": {
                            "type": "local",
                            "command": ["codegraph", "serve", "--mcp"],
                            "environment": {"CG_API_SECRET": "super-secret-global"},
                        },
                        "shared_name": {
                            "type": "local",
                            "command": ["global-bin", "--from-global"],
                        },
                        "disabled_global": {
                            "type": "local",
                            "command": ["opt-in-bin", "--serve"],
                            "disabled": True,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return oc_dir


def _make_fake_git_workspace(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    nested_cwd = repo_root / "packages" / "svc"
    nested_cwd.mkdir(parents=True)
    (repo_root / ".git").mkdir()
    (repo_root / ".opencode").mkdir()
    (repo_root / ".opencode" / "opencode.jsonc").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "ppwiki": {
                            "type": "local",
                            "command": ["/usr/bin/ppwiki", "--project", str(repo_root)],
                        },
                        "shared_name": {
                            "type": "local",
                            "command": ["oc-project-bin", "--from-project-oc"],
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (repo_root / "opencode.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "legacy_ws": {"type": "local", "command": ["legacy-bin"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (nested_cwd / ".mcp.json").write_text(
        """
        {
          // JSONC line comment with url inside string below
          "remote_api": {
            "serverUrl": "https://example.local/mcp",
            /* block comment */
            "headers": { "Authorization": "Bearer secret-project-token" }
          },
          "shared_name": {
            "command": "mcp-json-bin",
            "args": ["--from-mcp-json"]
          }
        }
        """,
        encoding="utf-8",
    )
    return repo_root, nested_cwd


# ---------------------------------------------------------------------------
# Models & Config Tests
# ---------------------------------------------------------------------------


def test_models_enums_wait_command_and_secret_merge() -> None:
    assert [o.value for o in Origin] == ["mcp", "human", "cli"]
    assert build_wait_command("agt_123", "trn_456") == "oc-agent wait agt_123 --turn trn_456"
    assert build_wait_command("agt_123") == "oc-agent wait agt_123"

    # Transport validation
    with pytest.raises(ValidationError):
        McpServerInput(name="bad_stdio", transport=McpTransport.STDIO, command="")
    with pytest.raises(ValidationError):
        McpServerInput(name="bad_http", transport=McpTransport.HTTP, url="ftp://bad")

    # Secret preservation on PATCH: None preserves, {} clears, dict replaces
    existing = [
        McpServerStored(
            name="api",
            transport=McpTransport.HTTP,
            url="https://api.local/mcp",
            headers={"Authorization": "Bearer keep-me"},
        ),
        McpServerStored(
            name="cli",
            transport=McpTransport.STDIO,
            command="uvx",
            env={"TOKEN": "clear-me"},
        ),
    ]
    incoming = [
        McpServerInput(
            name="api",
            transport=McpTransport.HTTP,
            url="https://api.local/mcp",
            headers=None,
        ),
        McpServerInput(
            name="cli",
            transport=McpTransport.STDIO,
            command="uvx",
            env={},
        ),
    ]
    merged = merge_custom_mcp_secrets(incoming, existing)
    by_name = {m.name: m for m in merged}
    assert by_name["api"].headers == {"Authorization": "Bearer keep-me"}
    assert by_name["cli"].env == {}

    # Public projection never contains secret values
    pub = by_name["api"].to_public()
    assert pub.header_keys == ["Authorization"]
    assert "keep-me" not in pub.model_dump_json()

    cfg = HubConfig(host="127.0.0.1", port=4329)
    assert cfg.hub_url == "http://127.0.0.1:4329"
    assert cfg.db_path.name == "hub.db"


# ---------------------------------------------------------------------------
# Catalog Tests
# ---------------------------------------------------------------------------


def test_default_model_and_sdk_error_status_map() -> None:
    assert DEFAULT_MODEL == "google-ai-plan/gemini-4-neon"
    assert SDK_ERROR_STATUS_MAP["SYSTEM_PROMPT_TOO_LARGE"] == 400
    assert "INVALID_TOOL" not in SDK_ERROR_STATUS_MAP

    # SDK error adapter maps known codes deterministically and fails loud (500) on unknown codes
    assert SDK_ERROR_STATUS_MAP["AGENT_BUSY"] == 409
    assert SDK_ERROR_STATUS_MAP["USAGE_QUERY_TIMEOUT"] == 504
    assert sdk_error_to_hub_error(OcSdkError("UNKNOWN_FUTURE_CODE", "boom")).status_code == 500


def test_parse_opencode_models_strips_ansi_cr_and_ttl_caches() -> None:
    # Single-column `opencode models` format with provider/model & #variant
    raw = (
        "\r\x1b[36m⠋ Fetching available models...\x1b[0m\n"
        "deepseek/deepseek-v4-pro\n"
        "\x1b[1mgoogle-ai-plan/gemini-4-neon\x1b[0m\n"
        "anthropic/claude-sonnet-5-5#high\n"
    )
    parsed = parse_opencode_models_output(raw)
    assert [m.id for m in parsed] == [
        "google-ai-plan/gemini-4-neon",
        "deepseek/deepseek-v4-pro",
        "anthropic/claude-sonnet-5-5#high",
    ]
    assert parsed[0].is_default is True
    assert parsed[1].is_default is False

    # Two-column TSV format also supported
    tsv_raw = (
        "deepseek/deepseek-v4-pro\tDeepSeek V4 Pro\n"
        "google-ai-plan/gemini-4-neon\tGemini 4 Neon\n"
        "anthropic/claude-sonnet-5-5\tClaude Sonnet 5.5\n"
    )
    tsv_parsed = parse_opencode_models_output(tsv_raw)
    assert [(m.id, m.label, m.is_default) for m in tsv_parsed] == [
        ("google-ai-plan/gemini-4-neon", "Gemini 4 Neon", True),
        ("deepseek/deepseek-v4-pro", "DeepSeek V4 Pro", False),
        ("anthropic/claude-sonnet-5-5", "Claude Sonnet 5.5", False),
    ]

    # TTL cache + failure fallback surfacing models_error
    now = [100.0]
    calls = [0]

    def fake_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls[0] += 1
        if calls[0] == 1:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=raw, stderr="")
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="network down")

    cat = ModelCatalog("opencode", cache_ttl_sec=300.0, clock=lambda: now[0], runner=fake_runner)
    models1, err1 = cat.get_models()
    assert err1 is None
    assert models1[0].id == DEFAULT_MODEL
    assert calls[0] == 1

    # Within TTL -> cache hit
    now[0] = 250.0
    models2, err2 = cat.get_models()
    assert err2 is None
    assert len(models2) == 3
    assert calls[0] == 1

    # Expired TTL -> refetch fails -> returns fallback + models_error
    now[0] = 450.0
    models3, err3 = cat.get_models()
    assert err3 is not None and "network down" in err3
    assert models3[0].id == DEFAULT_MODEL
    assert len(models3) >= 3
    assert calls[0] == 2


# ---------------------------------------------------------------------------
# 3-Source MCP Catalog Tests
# ---------------------------------------------------------------------------


def test_mcp_catalog_three_sources_precedence_and_redaction(tmp_path: Path) -> None:
    oc_global = _make_fake_opencode_global(tmp_path)
    repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)

    # Config placed ABOVE .git root must NEVER be traversed
    (tmp_path / ".opencode").mkdir()
    (tmp_path / ".opencode" / "opencode.jsonc").write_text(
        '{"mcp":{"servers":{"outside_repo":{"type":"local","command":["escape"]}}}}',
        encoding="utf-8",
    )

    found = find_project_opencode_mcp_configs(nested_cwd)
    assert repo_root / ".opencode" / "opencode.jsonc" in found
    assert repo_root / "opencode.json" in found
    assert tmp_path / ".opencode" / "opencode.jsonc" not in found

    # JSONC comment stripping keeps https:// URLs intact
    stripped = strip_jsonc_comments('{"url": "https://a.b/c" /* ok */}\n// tail')
    assert json.loads(stripped) == {"url": "https://a.b/c"}

    resp = discover_mcp_catalog(oc_global, nested_cwd)
    assert resp.warnings == ()
    dumped = sdk_catalog_result_to_hub(resp).model_dump_json()
    assert "super-secret-global" not in dumped
    assert "secret-project-token" not in dumped

    by_key = {(i.name, i.source): i for i in resp.items}
    assert by_key[("codegraph", SdkMcpCatalogSource.GLOBAL)].env_keys == ("CG_API_SECRET",)
    assert by_key[("ppwiki", SdkMcpCatalogSource.PROJECT_OPENCODE)].command == "/usr/bin/ppwiki"
    assert by_key[("legacy_ws", SdkMcpCatalogSource.PROJECT_OPENCODE)].command == "legacy-bin"
    assert (
        by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].transport == SdkMcpTransport.HTTP
    )
    assert (
        by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].url == "https://example.local/mcp"
    )
    assert by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].header_keys == ("Authorization",)

    # Deterministic precedence: project_opencode > project_mcp > global
    refs = resolve_mcp_server_names(
        ["shared_name", "remote_api", "codegraph"], oc_global, nested_cwd
    )
    assert [(r.name, r.source) for r in refs] == [
        ("shared_name", SdkMcpCatalogSource.PROJECT_OPENCODE),
        ("remote_api", SdkMcpCatalogSource.PROJECT_MCP),
        ("codegraph", SdkMcpCatalogSource.GLOBAL),
    ]

    # Unknown name fails closed
    with pytest.raises(OcValidationError) as exc_info:
        resolve_mcp_server_names(["does_not_exist"], oc_global, nested_cwd)
    assert exc_info.value.code == "UNKNOWN_MCP_SERVER"
    assert sdk_error_to_hub_error(exc_info.value).status_code == 400

    # Corrupt .mcp.json emits warning without breaking healthy global/project_opencode sources
    (nested_cwd / ".mcp.json").write_text("{broken json", encoding="utf-8")
    resp_warn = discover_mcp_catalog(oc_global, nested_cwd)
    assert len(resp_warn.warnings) == 1
    assert any(i.name == "codegraph" for i in resp_warn.items)
    assert any(i.name == "ppwiki" for i in resp_warn.items)

    # Vanished catalog ref fails closed with MCP_CATALOG_MISSING
    with pytest.raises(OcValidationError) as missing_exc:
        resolve_catalog_refs_for_profile(
            [SdkMcpCatalogRef(name="remote_api", source=SdkMcpCatalogSource.PROJECT_MCP)],
            oc_global,
            nested_cwd,
        )
    assert missing_exc.value.code == "MCP_CATALOG_MISSING"
    assert sdk_error_to_hub_error(missing_exc.value).status_code == 400


# ---------------------------------------------------------------------------
# Zero-Leak ProfileStore Tests (OpenCode V2 XDG_CONFIG_HOME + policies)
# ---------------------------------------------------------------------------


def test_profile_store_zero_mcp_and_shadow_disable_isolation(tmp_path: Path) -> None:
    oc_global = _make_fake_opencode_global(tmp_path)
    repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)
    profiles_dir = tmp_path / "profiles"
    store = ProfileStore(profiles_dir=profiles_dir, global_opencode_dir=oc_global)

    global_cfg_before = (oc_global / "opencode.jsonc").read_text(encoding="utf-8")
    ws_cfg_before = (repo_root / ".opencode" / "opencode.jsonc").read_text(encoding="utf-8")

    def _read_cfg(prof: Path) -> dict[str, object]:
        return dict(
            json.loads(
                (prof / "xdg_config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
            )
        )

    # Case 1: 0 enabled MCP servers -> workspace servers shadow-disabled & policies deny all
    prof_zero = store.build_profile(
        agent_id="agt_zero",
        cwd=nested_cwd,
        system_prompt="You are concise.",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
    )
    oc_zero = prof_zero / "xdg_config" / "opencode"
    assert (oc_zero / "AGENTS.md").read_text(encoding="utf-8") == "You are concise.\n"
    cfg_zero = _read_cfg(prof_zero)
    shadow = {"type": "local", "command": ["/bin/false"], "disabled": True}
    assert cfg_zero["policies"] == [{"action": "mcp.use", "resource": "*", "effect": "deny"}]
    assert cfg_zero["mcp"] == {
        "servers": {"legacy_ws": shadow, "ppwiki": shadow, "shared_name": shadow}
    }

    # Case 2: >=1 MCP selected (codegraph) & inherit_mcp=False -> policies allow only codegraph
    prof_iso = store.build_profile(
        agent_id="agt_iso",
        cwd=nested_cwd,
        system_prompt="Use codegraph only.",
        inherit_mcp=False,
        catalog_refs=[SdkMcpCatalogRef(name="codegraph", source=SdkMcpCatalogSource.GLOBAL)],
        mcp_servers=[],
    )
    cfg_file = prof_iso / "xdg_config" / "opencode" / "opencode.jsonc"
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    cfg_iso = json.loads(cfg_file.read_text(encoding="utf-8"))
    mcp_data = cfg_iso["mcp"]["servers"]
    assert mcp_data["codegraph"]["command"] == ["codegraph", "serve", "--mcp"]
    assert mcp_data["codegraph"]["environment"] == {"CG_API_SECRET": "super-secret-global"}
    assert cfg_iso["policies"] == [
        {"action": "mcp.use", "resource": "*", "effect": "deny"},
        {"action": "mcp.use", "resource": "codegraph", "effect": "allow"},
    ]
    for unselected in ("ppwiki", "shared_name", "legacy_ws"):
        assert mcp_data[unselected] == shadow

    # Case 3: Selected ppwiki runs normally while unselected workspace servers stay disabled
    prof_ws = store.build_profile(
        agent_id="agt_ws",
        cwd=nested_cwd,
        system_prompt="Use ppwiki.",
        inherit_mcp=False,
        catalog_refs=[SdkMcpCatalogRef(name="ppwiki", source=SdkMcpCatalogSource.PROJECT_OPENCODE)],
        mcp_servers=[],
    )
    ws_mcp = json.loads(
        (prof_ws / "xdg_config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
    )["mcp"]["servers"]
    assert ws_mcp["ppwiki"]["command"][0] == "/usr/bin/ppwiki"
    assert "disabled" not in ws_mcp["ppwiki"]
    assert ws_mcp["legacy_ws"] == shadow

    # Case 4: inherit_mcp=True merges global + project_opencode without shadow-disable entries
    prof_inh = store.build_profile(
        agent_id="agt_inh",
        cwd=nested_cwd,
        system_prompt="Use all inherited MCPs.",
        inherit_mcp=True,
        catalog_refs=[],
        mcp_servers=[],
    )
    inh_mcp = json.loads(
        (prof_inh / "xdg_config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
    )["mcp"]["servers"]
    assert inh_mcp["codegraph"]["command"][0] == "codegraph"
    assert inh_mcp["ppwiki"]["command"][0] == "/usr/bin/ppwiki"
    assert inh_mcp["shared_name"]["command"][0] == "oc-project-bin"
    assert "disabled_global" not in inh_mcp
    assert all("disabled" not in v for v in inh_mcp.values())

    # Case 5: Explicitly selecting a globally disabled catalog_ref MUST still mount it
    prof_optin = store.build_profile(
        agent_id="agt_optin",
        cwd=nested_cwd,
        system_prompt="Use disabled_global.",
        inherit_mcp=False,
        catalog_refs=[
            SdkMcpCatalogRef(name="disabled_global", source=SdkMcpCatalogSource.GLOBAL)
        ],
        mcp_servers=[],
    )
    optin_mcp = json.loads(
        (prof_optin / "xdg_config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
    )["mcp"]["servers"]
    assert optin_mcp["disabled_global"] == {"type": "local", "command": ["opt-in-bin", "--serve"]}
    assert "disabled" not in optin_mcp["disabled_global"]

    # Zero pollution of global ~/.config/opencode and project .opencode/opencode.jsonc
    assert (oc_global / "opencode.jsonc").read_text(encoding="utf-8") == global_cfg_before
    assert (repo_root / ".opencode" / "opencode.jsonc").read_text(encoding="utf-8") == ws_cfg_before
    assert not (oc_global / "agents").exists()

    # remove_profile deletes isolated profile WITHOUT touching global config
    store.remove_profile("agt_iso")
    assert not prof_iso.exists()
    assert (oc_global / "opencode.jsonc").is_file()

    # Invalid cwd & unsafe agent_id fail closed
    with pytest.raises(OcValidationError) as bad_cwd:
        store.build_profile(
            agent_id="agt_badcwd",
            cwd=tmp_path / "missing_dir",
            system_prompt="",
            inherit_mcp=False,
            catalog_refs=[],
            mcp_servers=[],
        )
    assert bad_cwd.value.code == "INVALID_CWD"

    with pytest.raises(OcValidationError) as bad_id:
        store.profile_dir("../escape")
    assert bad_id.value.code == "INVALID_AGENT_ID"


def test_models_standard_mcp_json_and_guide_single_source() -> None:
    assert SDK_ERROR_STATUS_MAP["RECURSIVE_MCP_FORBIDDEN"] == 400
    assert SDK_ERROR_STATUS_MAP["INVALID_MCP_CONFIG"] == 400

    # Standard {"mcpServers": {...}} JSON string & dict on Agent/Preset requests
    req_agent = CreateAgentRequest.model_validate(
        {
            "cwd": "/tmp/ws",
            "mcp_servers": '{"mcpServers": {"ext": {"command": "uvx", "args": ["srv"]}}}',
        }
    )
    assert req_agent.mcp_servers is not None and len(req_agent.mcp_servers) == 1
    assert req_agent.mcp_servers[0].name == "ext"
    assert req_agent.mcp_servers[0].env is None

    # PATCH secret preservation via standard JSON format: omitted env -> None (keep); {} -> clear
    patch_req = UpdateAgentRequest.model_validate(
        {
            "mcp_servers": {
                "mcpServers": {
                    "keep_srv": {"command": "bin-a"},
                    "clear_srv": {"command": "bin-b", "env": {}},
                }
            },
        }
    )
    assert patch_req.mcp_servers is not None
    merged = merge_custom_mcp_secrets(
        patch_req.mcp_servers,
        [
            McpServerStored(name="keep_srv", command="bin-a", env={"SECRET": "stay"}),
            McpServerStored(name="clear_srv", command="bin-b", env={"SECRET": "gone"}),
        ],
    )
    merged_map = {m.name: m for m in merged}
    assert merged_map["keep_srv"].env == {"SECRET": "stay"}
    assert merged_map["clear_srv"].env == {}

    # Preset request supports flat mcpServers map; None keeps PATCH untouched
    p_create = CreatePresetRequest.model_validate(
        {
            "name": "Coder Preset",
            "mcp_servers": {"api": {"url": "https://example.test/mcp"}},
        }
    )
    assert p_create.mcp_servers[0].transport == McpTransport.HTTP
    p_patch = UpdatePresetRequest.model_validate({"mcp_servers": None})
    assert p_patch.mcp_servers is None

    # Invalid JSON/blank string propagates OcValidationError("INVALID_MCP_CONFIG") -> HTTP 400
    with pytest.raises(OcValidationError) as bad_mcp:
        CreateAgentRequest.model_validate({"cwd": "/tmp/ws", "mcp_servers": ""})
    assert bad_mcp.value.code == "INVALID_MCP_CONFIG"
    assert sdk_error_to_hub_error(bad_mcp.value).status_code == 400

    # Single-source guide.py: zero top-level oc_sdk import, dynamic metadata, safe HTML
    guide_src = (
        Path(__file__).resolve().parents[2] / "src" / "oc_hub" / "logic" / "guide.py"
    ).read_text(encoding="utf-8")
    assert "oc_sdk" not in guide_src.split('"""', 2)[-1] or "import oc_sdk" not in guide_src
    assert MCP_TOOL_COUNT == 4

    instr = build_mcp_instructions(hub_url="http://127.0.0.1:4329", default_model=DEFAULT_MODEL)
    assert "agent(op='list')" in instr and "oc-agent wait" in instr and "hub(op='guide')" in instr
    assert "agent_list()" not in instr and "help()" not in instr

    md = build_help_markdown(
        hub_url="http://127.0.0.1:4329/",
        default_model=DEFAULT_MODEL,
        max_system_prompt_bytes=MAX_SYSTEM_PROMPT_BYTES,
    )
    assert HELP_TITLE in md
    assert DEFAULT_MODEL in md
    assert "RECURSIVE_MCP_FORBIDDEN" in md
    assert "SYSTEM_PROMPT_TOO_LARGE" in md and str(MAX_SYSTEM_PROMPT_BYTES) in md
    assert "tool_profile" not in md and "exclude_default_components" not in md
    assert "oc-agent mcps" in md and "compact" in md
    assert "mcp_list_available" not in md and "agent_session_list" not in md

    html_doc = render_help_html(
        hub_url="http://127.0.0.1:4329/<script>",
        default_model=DEFAULT_MODEL,
        max_system_prompt_bytes=MAX_SYSTEM_PROMPT_BYTES,
    )
    assert "/static/styles/theme.css" in html_doc
    assert "https://cdn" not in html_doc
    assert "<script>" not in html_doc and "&lt;script&gt;" in html_doc


def test_profile_store_disabled_shadows_zero_enabled_and_adapter_enabled_roundtrip(
    tmp_path: Path,
) -> None:
    """ProfileStore writes disabled shadows for stopped mounts, also when 0 servers are enabled."""
    oc_global = _make_fake_opencode_global(tmp_path)
    _repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)
    store = ProfileStore(profiles_dir=tmp_path / "profiles", global_opencode_dir=oc_global)

    # Adapter propagates McpCatalogRef.enabled both ways
    hub_ref = McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=False)
    sdk_ref = hub_catalog_ref_to_sdk(hub_ref)
    assert sdk_ref.enabled is False
    assert sdk_catalog_ref_to_hub(sdk_ref) == hub_ref

    # Stopping inherited ppwiki while keeping codegraph writes disabled shadow for ppwiki
    prof_partial = store.build_profile(
        agent_id="agt_partial_stop",
        cwd=nested_cwd,
        system_prompt="",
        inherit_mcp=True,
        catalog_refs=[],
        mcp_servers=[],
        disabled_inherited_mcps=["ppwiki"],
    )
    shadow = {"type": "local", "command": ["/bin/false"], "disabled": True}
    partial_cfg = json.loads(
        (prof_partial / "xdg_config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
    )
    partial_mcp = partial_cfg["mcp"]["servers"]
    assert partial_mcp["codegraph"]["command"][0] == "codegraph"
    assert partial_mcp["ppwiki"] == shadow

    # Stopping ALL mounted MCPs still shadow-disables every workspace and stopped server
    prof_all_stopped = store.build_profile(
        agent_id="agt_all_stop",
        cwd=nested_cwd,
        system_prompt="",
        inherit_mcp=False,
        catalog_refs=[
            SdkMcpCatalogRef(name="codegraph", source=SdkMcpCatalogSource.GLOBAL, enabled=False)
        ],
        mcp_servers=[],
    )
    all_stopped_cfg = json.loads(
        (prof_all_stopped / "xdg_config" / "opencode" / "opencode.jsonc").read_text(
            encoding="utf-8"
        )
    )
    assert all_stopped_cfg["policies"] == [{"action": "mcp.use", "resource": "*", "effect": "deny"}]
    assert all_stopped_cfg["mcp"]["servers"] == {
        "codegraph": shadow,
        "legacy_ws": shadow,
        "ppwiki": shadow,
        "shared_name": shadow,
    }
