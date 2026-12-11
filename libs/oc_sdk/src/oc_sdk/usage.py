"""Usage quota client for OpenCode V2 (`opencode api get /api/experimental/usage/limits`)."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from oc_sdk.catalog import ANSI_ESCAPE_RE, CommandRunner, default_command_runner
from oc_sdk.errors import OcSdkError
from oc_sdk.runtime import resolve_opencode_executable
from oc_sdk.types import UsageBucket, UsageReport, UsageWindow, utc_now_iso

_USAGE_LINE_RE = re.compile(
    r"^(.+?)(?:\t+|\s{2,})(Five\s+Hour|Weekly)\s+Limit\s+Remaining\s+(\d{1,3})%\s*(.*)$",
    re.IGNORECASE,
)


def _derive_short_label(group: str) -> str:
    head = group.strip().split()[0] if group.strip() else group
    return f"{head} 5h" if head else "5h"


def _parse_json_usage_limits(payload: Any) -> tuple[list[UsageBucket], list[str]] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data", payload)
    if data is None:
        return [], ["OpenCode reported no active usage limit meters for current providers."]
    if not isinstance(data, dict):
        return None

    buckets: list[UsageBucket] = []
    raw_lines: list[str] = []

    # Parse OpenCode V2 UsageLimits.Info meters/budgets when present
    meters = data.get("meters")
    if isinstance(meters, list):
        for idx, meter in enumerate(meters):
            if not isinstance(meter, dict):
                continue
            name = str(meter.get("name") or meter.get("id") or f"Meter {idx + 1}").strip()
            pct_raw = meter.get("remainingPct")
            if pct_raw is None:
                used = meter.get("used")
                limit = meter.get("limit")
                if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit > 0:
                    pct_raw = max(0, min(100, int(round((1.0 - used / limit) * 100))))
            if not isinstance(pct_raw, (int, float)):
                continue
            pct = max(0, min(100, int(pct_raw)))
            resets = str(meter.get("resetsAt") or meter.get("resetAt") or "").strip()
            window = UsageWindow(remaining_pct=pct, resets_at=resets, depleted=(pct == 0))
            buckets.append(
                UsageBucket(
                    group=name,
                    short_label=_derive_short_label(name),
                    window_5h=window,
                    window_weekly=None,
                )
            )
            raw_lines.append(f"{name}: {pct}% remaining {resets}".strip())

    if not raw_lines:
        raw_lines.append("OpenCode reported no active usage limit meters for current providers.")
    return buckets, raw_lines


def parse_opencode_usage_output(raw: str) -> tuple[list[UsageBucket], list[str]]:
    """Parse OpenCode JSON usage limits or legacy tabular quota lines into UsageBucket records."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw).strip()
    if cleaned.startswith("{"):
        try:
            parsed_json = json.loads(cleaned)
        except json.JSONDecodeError:
            parsed_json = None
        if parsed_json is not None:
            json_result = _parse_json_usage_limits(parsed_json)
            if json_result is not None:
                return json_result

    raw_lines: list[str] = []
    grouped: dict[str, dict[str, UsageWindow]] = {}
    group_order: list[str] = []

    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        raw_lines.append(stripped)
        match = _USAGE_LINE_RE.match(stripped)
        if not match:
            continue

        group = match.group(1).strip()
        window_kind = " ".join(match.group(2).lower().split())
        pct = max(0, min(100, int(match.group(3))))
        resets_at = match.group(4).strip()

        if group not in grouped:
            grouped[group] = {}
            group_order.append(group)

        window = UsageWindow(remaining_pct=pct, resets_at=resets_at, depleted=(pct == 0))
        if window_kind.startswith("five"):
            grouped[group]["5h"] = window
        else:
            grouped[group]["weekly"] = window

    buckets = [
        UsageBucket(
            group=group,
            short_label=_derive_short_label(group),
            window_5h=grouped[group].get("5h"),
            window_weekly=grouped[group].get("weekly"),
        )
        for group in group_order
    ]
    return buckets, raw_lines


class UsageClient:
    """Thread-safe single-flight TTL client for OpenCode V2 usage limits."""

    def __init__(
        self,
        opencode_bin: str = "opencode",
        *,
        cache_ttl_sec: float = 60.0,
        command_timeout_sec: float = 45.0,
        clock: Callable[[], float] = time.monotonic,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self._opencode_bin = opencode_bin
        self._cache_ttl_sec = cache_ttl_sec
        self._command_timeout_sec = command_timeout_sec
        self._clock = clock
        self._runner = runner
        self._lock = threading.Lock()
        self._cached_report: UsageReport | None = None
        self._cached_at: float | None = None

    def get_usage(self, *, force_refresh: bool = False) -> UsageReport:
        """Query quota buckets with 60s TTL cache and single-flight lock."""
        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_report is not None
                and self._cached_at is not None
                and (now - self._cached_at) < self._cache_ttl_sec
            ):
                return UsageReport(
                    fetched_at=self._cached_report.fetched_at,
                    cached=True,
                    buckets=self._cached_report.buckets,
                    raw_lines=self._cached_report.raw_lines,
                )

            report = self._fetch_usage()
            self._cached_report = report
            self._cached_at = self._clock()
            return report

    def _fetch_usage(self) -> UsageReport:
        exe = (
            resolve_opencode_executable(self._opencode_bin) or self._opencode_bin
            if self._runner is default_command_runner
            else self._opencode_bin
        )
        cmd = [exe, "api", "get", "/api/experimental/usage/limits"]
        try:
            proc = self._runner(cmd, self._command_timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise OcSdkError(
                "USAGE_QUERY_TIMEOUT",
                f"'{self._opencode_bin} api get /api/experimental/usage/limits' timed out "
                f"after {self._command_timeout_sec}s.",
                details={"timeout_sec": self._command_timeout_sec},
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise OcSdkError(
                "USAGE_QUERY_FAILED",
                f"Failed to execute '{self._opencode_bin} api get /api/experimental/usage/limits': "
                f"{exc}",
                details={"cause": str(exc)},
            ) from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise OcSdkError(
                "USAGE_QUERY_FAILED",
                f"'{self._opencode_bin} api get /api/experimental/usage/limits' exited with "
                f"{proc.returncode}: {detail}",
                details={"returncode": proc.returncode, "stderr": detail},
            )

        raw_stripped = ANSI_ESCAPE_RE.sub("", proc.stdout or "").strip()
        is_json_payload = False
        if raw_stripped.startswith("{"):
            try:
                is_json_payload = isinstance(json.loads(raw_stripped), dict)
            except json.JSONDecodeError:
                is_json_payload = False

        buckets, raw_lines = parse_opencode_usage_output(proc.stdout)
        if not buckets and not is_json_payload:
            raise OcSdkError(
                "USAGE_PARSE_FAILED",
                f"'{self._opencode_bin}' returned no parseable quota rows.",
                details={"raw_lines": raw_lines},
            )

        return UsageReport(
            fetched_at=utc_now_iso(),
            cached=False,
            buckets=tuple(buckets),
            raw_lines=tuple(raw_lines),
        )


def get_usage(
    opencode_bin: str = "opencode",
    *,
    timeout_sec: float = 45.0,
    runner: CommandRunner = default_command_runner,
) -> UsageReport:
    """One-shot convenience wrapper around UsageClient.get_usage()."""
    return UsageClient(opencode_bin, command_timeout_sec=timeout_sec, runner=runner).get_usage(
        force_refresh=True
    )
