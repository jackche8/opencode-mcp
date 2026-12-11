"""Live end-to-end smoke test against real local OpenCode V2 (`--live-opencode`)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from oc_hub.api.app import create_app
from oc_hub.biz.agent_service import AgentService
from oc_hub.config import HubConfig
from oc_hub.logic.event_bus import EventBus
from oc_hub.logic.models import (
    CreateAgentRequest,
    Origin,
    SendMessageRequest,
    TurnStatus,
)
from oc_hub.logic.sqlite_store import SQLiteStore
from oc_sdk.catalog import DEFAULT_MODEL, ModelCatalog
from oc_sdk.profile_store import ProfileStore
from oc_sdk.runtime import resolve_opencode_executable
from oc_sdk.usage import UsageClient

REPO_ROOT = Path(__file__).resolve().parents[2]


def _snapshot_dir(path: Path) -> dict[str, bytes | str]:
    snap: dict[str, bytes | str] = {}
    if not path.is_dir():
        return snap
    for p in sorted(path.iterdir()):
        if p.is_file() and not p.is_symlink():
            snap[p.name] = p.read_bytes()
        elif p.is_dir():
            snap[p.name] = f"dir:{sorted(c.name for c in p.iterdir())}"
    return snap


async def test_live_opencode_isolated_multiturn_resume_and_zero_pollution(tmp_path: Path) -> None:
    opencode_bin = resolve_opencode_executable("opencode")
    if opencode_bin is None:
        pytest.skip("opencode CLI not found")

    global_oc = Path.home() / ".config" / "opencode"
    global_cfg_before = _snapshot_dir(global_oc)

    # Verify live ModelCatalog parses real `opencode models`
    live_models, err = ModelCatalog(opencode_bin).get_models(force_refresh=True)
    assert err is None, f"opencode models failed: {err}"
    assert len(live_models) >= 1
    chosen_model = (
        DEFAULT_MODEL
        if any(m.id == DEFAULT_MODEL for m in live_models)
        else live_models[0].id
    )

    store = SQLiteStore(tmp_path / "live.db")
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", global_oc)
    svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_opencode_dir=global_oc,
        opencode_bin=opencode_bin,
        control_rpc_timeout_sec=30.0,
        cancel_grace_timeout_sec=5.0,
    )
    try:
        agent = svc.create_agent(
            CreateAgentRequest(
                name="Live Smoke Pure Chat",
                cwd=str(REPO_ROOT),
                model=chosen_model,
                system_prompt=(
                    "You are a terse verification assistant. "
                    "Do not call any tools. Reply ONLY with the exact token requested."
                ),
                inherit_mcp=False,
                created_by=Origin.HUMAN,
            )
        )
        assert agent.model == chosen_model

        # Turn 1
        r1 = await svc.send_message(
            agent.agent_id,
            SendMessageRequest(
                prompt="Reply with exact token: OC_LIVE_ONE",
                source=Origin.HUMAN,
                wait=True,
                timeout_sec=90.0,
            ),
        )
        assert r1.status == TurnStatus.COMPLETED
        assert "OC_LIVE_ONE" in r1.turn.assistant_markdown
        sid = svc.get_agent_detail(agent.agent_id).conversation_id
        assert sid is not None

        # Turn 2 in SAME persistent session remembering Turn 1
        r2 = await svc.send_message(
            agent.agent_id,
            SendMessageRequest(
                prompt="Repeat the exact token you replied in the previous turn.",
                source=Origin.HUMAN,
                wait=True,
                timeout_sec=90.0,
            ),
        )
        assert r2.status == TurnStatus.COMPLETED
        assert "OC_LIVE_ONE" in r2.turn.assistant_markdown
        assert svc.get_agent_detail(agent.agent_id).conversation_id == sid

        # Restart AgentService -> verify session/resume + session/set_config_option on real opencode
        await svc.shutdown_all_sessions()
        svc2 = AgentService(
            store=store,
            profile_store=profiles,
            event_bus=bus,
            global_opencode_dir=global_oc,
            opencode_bin=opencode_bin,
            control_rpc_timeout_sec=30.0,
            cancel_grace_timeout_sec=5.0,
        )
        try:
            r3 = await svc2.send_message(
                agent.agent_id,
                SendMessageRequest(
                    prompt="Reply with exact token: OC_LIVE_RESUMED",
                    source=Origin.CLI,
                    wait=True,
                    timeout_sec=90.0,
                ),
            )
            assert r3.status == TurnStatus.COMPLETED
            assert "OC_LIVE_RESUMED" in r3.turn.assistant_markdown
            assert svc2.get_agent_detail(agent.agent_id).conversation_id == sid

            await svc2.delete_agent(agent.agent_id)
            assert not profiles.profile_dir(agent.agent_id).exists()
        finally:
            await svc2.shutdown_all_sessions()
    finally:
        await svc.shutdown_all_sessions()

    # Strict zero pollution proof on real ~/.config/opencode/
    assert _snapshot_dir(global_oc) == global_cfg_before


async def test_live_opencode_usage_sdk_and_daemon_api(tmp_path: Path) -> None:
    """Verify real OpenCode V2 usage endpoint via UsageClient and Daemon /api/usage."""
    opencode_bin = resolve_opencode_executable("opencode")
    if opencode_bin is None:
        pytest.skip("opencode CLI not found")

    sdk_client = UsageClient(opencode_bin=opencode_bin, command_timeout_sec=45.0)
    report = sdk_client.get_usage()
    assert report.cached is False
    assert isinstance(report.buckets, tuple)

    cached_report = sdk_client.get_usage()
    assert cached_report.cached is True
    assert len(cached_report.buckets) == len(report.buckets)

    cfg = HubConfig(
        data_dir=tmp_path / "usage_hub_data",
        global_opencode_dir=Path.home() / ".config" / "opencode",
        opencode_bin=opencode_bin,
        auto_update_on_startup=False,
    )
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1",
            timeout=httpx.Timeout(60.0),
        ) as http:
            resp = await http.get("/api/usage")
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["cached"] is False
            assert isinstance(data["buckets"], list)

            resp2 = await http.get("/api/usage")
            assert resp2.status_code == 200
            assert resp2.json()["cached"] is True
