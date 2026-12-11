"""Authoritative default model and cached `opencode models` discovery."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from oc_sdk.types import ModelOption

DEFAULT_MODEL = "google-ai-plan/gemini-4-neon"

# Fallback catalog used only when `opencode models` is unavailable
FALLBACK_MODELS: tuple[ModelOption, ...] = (
    ModelOption(
        id="google-ai-plan/gemini-4-neon",
        label="google-ai-plan / gemini-4-neon",
        is_default=True,
    ),
    ModelOption(
        id="google-ai-plan/gemini-4-hydrogen",
        label="google-ai-plan / gemini-4-hydrogen",
    ),
    ModelOption(
        id="google-ai-plan/gemini-4-carbon",
        label="google-ai-plan / gemini-4-carbon",
    ),
    ModelOption(
        id="anthropic/claude-sonnet-5-5",
        label="anthropic / claude-sonnet-5-5",
    ),
    ModelOption(
        id="openai/gpt-5.4",
        label="openai / gpt-5.4",
    ),
)

ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
# Supports both two-column `<id>\t<label>` and single-column `provider/model[#variant]` lines
_TWO_COL_MODEL_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._/:@#+-]*)(?:\t+|\s{2,})(.+)$")
_ONE_COL_MODEL_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9._/:@#+-]+)$")

CommandRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


def _resolve_command_bin(opencode_bin: str) -> str:
    """Resolve `opencode` to `~/.opencode/bin/opencode` when default name is not on PATH."""
    cleaned = opencode_bin.strip()
    if cleaned == "opencode":
        local_bin = Path.home() / ".opencode" / "bin" / "opencode"
        if local_bin.is_file():
            return str(local_bin)
    return cleaned


def default_command_runner(
    cmd: Sequence[str], timeout_sec: float
) -> subprocess.CompletedProcess[str]:
    """Run a bounded CLI command with DEVNULL stdin (immune to PTY SIGTTIN)."""
    return subprocess.run(
        list(cmd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def _format_model_label(model_id: str) -> str:
    if "/" in model_id:
        provider, rest = model_id.split("/", 1)
        return f"{provider} / {rest}"
    return model_id


def parse_opencode_models_output(raw: str) -> list[ModelOption]:
    """Strip ANSI escape codes and parse `opencode models` lines, placing default first."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    parsed: list[ModelOption] = []
    seen: set[str] = set()

    for line in cleaned.splitlines():
        final_segment = line.strip()
        if not final_segment:
            continue

        model_id: str | None = None
        label: str | None = None

        two_col = _TWO_COL_MODEL_RE.match(final_segment)
        if two_col:
            model_id = two_col.group(1).strip()
            label = two_col.group(2).strip()
        else:
            one_col = _ONE_COL_MODEL_RE.match(final_segment)
            if one_col:
                model_id = one_col.group(1).strip()
                label = _format_model_label(model_id)

        if not model_id or not label or model_id in seen:
            continue
        seen.add(model_id)
        parsed.append(ModelOption(id=model_id, label=label, is_default=(model_id == DEFAULT_MODEL)))

    if not parsed:
        return []

    default_items = [m for m in parsed if m.id == DEFAULT_MODEL]
    other_items = [m for m in parsed if m.id != DEFAULT_MODEL]
    if default_items:
        return [*default_items, *other_items]

    # When DEFAULT_MODEL is absent in the user's configured providers, promote the first live model.
    first = parsed[0]
    return [
        ModelOption(id=first.id, label=first.label, is_default=True),
        *parsed[1:],
    ]


class ModelCatalog:
    """Thread-safe TTL-cached reader for `opencode models`."""

    def __init__(
        self,
        opencode_bin: str = "opencode",
        *,
        cache_ttl_sec: float = 300.0,
        command_timeout_sec: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self._opencode_bin = opencode_bin
        self._cache_ttl_sec = cache_ttl_sec
        self._command_timeout_sec = command_timeout_sec
        self._clock = clock
        self._runner = runner
        self._lock = threading.Lock()
        self._cached_models: list[ModelOption] | None = None
        self._cached_error: str | None = None
        self._cached_at: float | None = None

    def get_models_with_status(
        self, *, force_refresh: bool = False
    ) -> tuple[list[ModelOption], str | None, bool]:
        """Return (models, error, cached) with single-flight TTL protection."""
        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_models is not None
                and self._cached_at is not None
                and (now - self._cached_at) < self._cache_ttl_sec
            ):
                return list(self._cached_models), self._cached_error, True

            models, error = self._fetch_models()
            self._cached_models = models
            self._cached_error = error
            self._cached_at = self._clock()
            return list(models), error, False

    def get_models(self, *, force_refresh: bool = False) -> tuple[list[ModelOption], str | None]:
        models, error, _cached = self.get_models_with_status(force_refresh=force_refresh)
        return models, error

    def _fetch_models(self) -> tuple[list[ModelOption], str | None]:
        exe = (
            _resolve_command_bin(self._opencode_bin)
            if self._runner is default_command_runner
            else self._opencode_bin
        )
        try:
            proc = self._runner([exe, "models"], self._command_timeout_sec)
        except (OSError, subprocess.SubprocessError) as exc:
            return list(FALLBACK_MODELS), f"Failed to execute '{self._opencode_bin} models': {exc}"

        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return (
                list(FALLBACK_MODELS),
                f"'{self._opencode_bin} models' exited with {proc.returncode}: {err_detail}",
            )

        parsed = parse_opencode_models_output(proc.stdout)
        if not parsed:
            return (
                list(FALLBACK_MODELS),
                f"'{self._opencode_bin} models' returned no parseable model entries; "
                "using fallback.",
            )
        return parsed, None


def list_models(
    opencode_bin: str = "opencode",
    *,
    timeout_sec: float = 15.0,
    runner: CommandRunner = default_command_runner,
) -> tuple[list[ModelOption], str | None]:
    """One-shot convenience wrapper around ModelCatalog.get_models()."""
    return ModelCatalog(opencode_bin, command_timeout_sec=timeout_sec, runner=runner).get_models(
        force_refresh=True
    )
