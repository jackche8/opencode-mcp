"""Zero-pollution per-Agent isolated XDG_CONFIG_HOME/opencode profile builder & cleaner."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from oc_sdk.errors import OcValidationError
from oc_sdk.mcp_catalog import (
    list_workspace_opencode_server_names,
    resolve_agent_mcp_mounts,
    strip_jsonc_comments,
)
from oc_sdk.types import McpCatalogRef, McpServerConfig, McpTransport, SystemPromptMode

SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_SYSTEM_PROMPT_BYTES = 24_000
PROFILE_RULES_FILENAME = "AGENTS.md"

# Non-secret, non-rule global OpenCode config sections safely carried into isolated profiles
# so custom providers, model preferences, compaction, and formatting keep working.
_CARRIED_GLOBAL_CONFIG_KEYS: tuple[str, ...] = (
    "provider",
    "providers",
    "model",
    "compaction",
    "formatter",
    "websearch",
    "shell",
    "worktree",
    "media",
    "tool_output",
)


def validate_system_prompt(system_prompt: str) -> str:
    """Return the trimmed body for `system_prompt`; reject bodies exceeding the safety cap."""
    body = system_prompt.strip()
    size = len(body.encode("utf-8"))
    if size > MAX_SYSTEM_PROMPT_BYTES:
        raise OcValidationError(
            "SYSTEM_PROMPT_TOO_LARGE",
            f"system_prompt is {size} UTF-8 bytes after trimming; the limit is "
            f"{MAX_SYSTEM_PROMPT_BYTES} bytes.",
            details={"received_bytes": size, "max_bytes": MAX_SYSTEM_PROMPT_BYTES},
        )
    return body


def launch_custom_agent(
    agent_id: str, system_prompt: str, mode: SystemPromptMode
) -> str | None:
    """Custom agent mode ID to select via `session/set_mode`, or None to stay on `build`."""
    has_body = bool(validate_system_prompt(system_prompt))
    return agent_id if mode is SystemPromptMode.REPLACE and has_body else None


def _render_custom_agent(agent_id: str, body: str) -> str:
    safe_desc = json.dumps(f"Isolated OpenCode Hub agent {agent_id}", ensure_ascii=False)
    frontmatter = "\n".join(
        [
            "---",
            f"description: {safe_desc}",
            "mode: primary",
            "---",
            "",
        ]
    )
    return f"{frontmatter}{body}\n"


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _remove_entry(path: Path) -> None:
    """Remove a profile entry without ever following a symlink outside the profile dir."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _strip_trailing_commas(text: str) -> str:
    out: list[str] = []
    in_string = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _read_global_opencode_config(global_opencode_dir: Path) -> dict[str, Any]:
    for filename in ("opencode.jsonc", "opencode.json"):
        cfg_path = global_opencode_dir / filename
        if not cfg_path.is_file():
            continue
        try:
            raw_text = cfg_path.read_text(encoding="utf-8")
            parsed = json.loads(_strip_trailing_commas(strip_jsonc_comments(raw_text)))
            if isinstance(parsed, dict):
                return parsed
        except (OSError, json.JSONDecodeError):
            continue
    return {}


def _serialize_opencode_mcp_server(spec: McpServerConfig) -> dict[str, Any]:
    """Serialize McpServerConfig into OpenCode V2 native `mcp.servers` schema."""
    if spec.transport == McpTransport.HTTP:
        data: dict[str, Any] = {
            "type": "remote",
            "url": spec.url,
            "oauth": False,
        }
        if spec.headers:
            data["headers"] = dict(spec.headers)
        return data

    cmd_list = [spec.command or "", *spec.args]
    data = {
        "type": "local",
        "command": [part for part in cmd_list if part],
    }
    if spec.env:
        data["environment"] = dict(spec.env)
    if spec.cwd:
        data["cwd"] = spec.cwd
    return data


class ProfileStore:
    """Materializes and cleans isolated `XDG_CONFIG_HOME/opencode` profiles per Agent.

    Isolation guarantees:
    - Each Agent runs with `XDG_CONFIG_HOME=<profile>/xdg_config` and
      `OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1`, preventing leakage of global `AGENTS.md`,
      `CLAUDE.md`, or unrelated MCP servers.
    - User `provider`/`providers` settings are carried over into the isolated `opencode.jsonc`
      while `mcp`, `agents`, and `instructions` are rebuilt strictly from Agent config.
    - Global `policies` enforce `mcp.use: * -> deny` followed by explicit `allow` entries for
      authorized non-recursive servers; because OpenCode V2 global policies outrank project
      configs, workspace `opencode.jsonc` files cannot bypass isolation or mount self-hub MCPs.
    """

    def __init__(self, profiles_dir: Path, global_opencode_dir: Path) -> None:
        self._profiles_dir = profiles_dir
        self._global_opencode_dir = global_opencode_dir

    def profile_dir(self, agent_id: str) -> Path:
        if not SAFE_AGENT_ID_RE.match(agent_id):
            raise OcValidationError(
                "INVALID_AGENT_ID",
                f"Invalid agent_id '{agent_id}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$",
                details={"agent_id": agent_id},
            )
        return self._profiles_dir / agent_id

    def xdg_config_dir(self, agent_id: str) -> Path:
        return self.profile_dir(agent_id) / "xdg_config"

    def opencode_config_dir(self, agent_id: str) -> Path:
        return self.xdg_config_dir(agent_id) / "opencode"

    def build_profile(
        self,
        *,
        agent_id: str,
        cwd: Path,
        system_prompt: str,
        inherit_mcp: bool,
        catalog_refs: Sequence[McpCatalogRef],
        mcp_servers: Sequence[McpServerConfig],
        disabled_inherited_mcps: Sequence[str] = (),
        system_prompt_mode: SystemPromptMode = SystemPromptMode.APPEND,
    ) -> Path:
        """Create/refresh isolated OpenCode V2 profile enforcing 3-layer anti-recursion."""
        resolved_cwd = cwd.expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise OcValidationError(
                "INVALID_CWD",
                f"Agent cwd does not exist or is not a directory: {cwd}",
                details={"cwd": str(cwd)},
            )

        rules_body = validate_system_prompt(system_prompt)

        # Single-source 3-layer MCP resolution (fail-closed before any profile writes).
        plan = resolve_agent_mcp_mounts(
            self._global_opencode_dir,
            resolved_cwd,
            inherit_mcp=inherit_mcp,
            catalog_refs=catalog_refs,
            mcp_servers=mcp_servers,
            disabled_inherited_mcps=disabled_inherited_mcps,
            strict=True,
        )
        effective_servers = plan.effective_servers

        prof_dir = self.profile_dir(agent_id)
        oc_dir = self.opencode_config_dir(agent_id)
        oc_dir.mkdir(parents=True, exist_ok=True)

        # Write system prompt cleanly for the active mode (avoiding duplicate injection).
        rules_path = oc_dir / PROFILE_RULES_FILENAME
        agents_dir = oc_dir / "agents"
        _remove_entry(agents_dir)
        if rules_body:
            if system_prompt_mode is SystemPromptMode.REPLACE:
                _remove_entry(rules_path)
                agents_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(
                    agents_dir / f"{agent_id}.md",
                    _render_custom_agent(agent_id, rules_body),
                    mode=0o644,
                )
            else:
                _atomic_write_text(rules_path, rules_body + "\n", mode=0o644)
        else:
            _remove_entry(rules_path)

        # Build isolated opencode.jsonc preserving user providers while locking MCP access.
        global_cfg = _read_global_opencode_config(self._global_opencode_dir)
        isolated_cfg: dict[str, Any] = {
            "$schema": "https://opencode.ai/config.json",
        }
        for key in _CARRIED_GLOBAL_CONFIG_KEYS:
            if key in global_cfg:
                isolated_cfg[key] = global_cfg[key]

        # Carry over non-mcp.use user policies, then append strict mcp.use allowlist shield.
        policies: list[dict[str, str]] = []
        raw_policies = global_cfg.get("policies")
        if isinstance(raw_policies, list):
            for stmt in raw_policies:
                if isinstance(stmt, dict) and stmt.get("action") != "mcp.use":
                    policies.append(
                        {
                            "action": str(stmt.get("action", "")),
                            "resource": str(stmt.get("resource", "")),
                            "effect": str(stmt.get("effect", "")),
                        }
                    )

        policies.append({"action": "mcp.use", "resource": "*", "effect": "deny"})
        for srv_name in sorted(effective_servers.keys()):
            policies.append({"action": "mcp.use", "resource": srv_name, "effect": "allow"})
        isolated_cfg["policies"] = policies

        # Populate V2 `mcp.servers` with effective servers + shadow-disabled workspace names.
        mcp_servers_map: dict[str, Any] = {
            srv_name: _serialize_opencode_mcp_server(srv_spec)
            for srv_name, srv_spec in effective_servers.items()
        }
        shadow_names = list_workspace_opencode_server_names(resolved_cwd) | set(
            plan.explicitly_disabled_names
        )
        for ws_name in sorted(shadow_names):
            if ws_name not in effective_servers:
                mcp_servers_map[ws_name] = {
                    "type": "local",
                    "command": ["/bin/false"],
                    "disabled": True,
                }

        isolated_cfg["mcp"] = {"servers": mcp_servers_map}

        _atomic_write_text(
            oc_dir / "opencode.jsonc",
            json.dumps(isolated_cfg, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
        return prof_dir

    def remove_profile(self, agent_id: str) -> None:
        """Delete isolated profile dir without following symlinks outside the profile dir."""
        prof_dir = self.profile_dir(agent_id)
        if not prof_dir.exists() and not prof_dir.is_symlink():
            return
        if prof_dir.is_symlink():
            prof_dir.unlink()
            return
        shutil.rmtree(prof_dir)
