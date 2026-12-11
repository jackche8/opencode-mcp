"""Zero-dependency `opencode` CLI version probe, executable lookup & upgrade runner."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from oc_sdk.catalog import ANSI_ESCAPE_RE, CommandRunner, default_command_runner
from oc_sdk.errors import OcSdkError
from oc_sdk.types import OcUpdateResult, OcUpdaterState, utc_now_iso

_LEADING_OPENCODE_V_RE = re.compile(r"^(?:opencode\s+)?[vV]?(?=\d)", re.IGNORECASE)


def normalize_version_string(raw: str | None) -> str | None:
    """Strip ANSI codes, whitespace, optional `opencode` prefix, and leading `v`."""
    if raw is None:
        return None
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    for line in cleaned.splitlines():
        candidate = line.strip()
        if candidate:
            return _LEADING_OPENCODE_V_RE.sub("", candidate).strip()
    return None


def parse_opencode_version_output(raw: str) -> str | None:
    """Parse stdout of `opencode --version` into a clean version string."""
    return normalize_version_string(raw)


def resolve_opencode_executable(opencode_bin: str = "opencode") -> str | None:
    """Resolve `opencode_bin` to a disk executable path without reading `os.environ` directly."""
    cleaned = opencode_bin.strip()
    if not cleaned:
        return None
    found = shutil.which(cleaned)
    if found:
        return str(Path(found).expanduser())
    candidate = Path(cleaned).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    if cleaned == "opencode":
        local_bin = Path.home() / ".opencode" / "bin" / "opencode"
        if local_bin.is_file():
            return str(local_bin)
    return None


def read_updater_state(global_opencode_dir: Path | str | None) -> OcUpdaterState | None:
    """OpenCode V2 does not maintain a separate updater status file; always returns None."""
    _ = global_opencode_dir
    return None


async def _terminate_process_group(
    proc: asyncio.subprocess.Process,
    pgid: int | None,
    grace_sec: float,
) -> None:
    """Cleanly terminate an isolated subprocess group (SIGTERM -> grace -> SIGKILL)."""
    if proc.returncode is not None:
        return
    _signal_group(proc, pgid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        return
    except TimeoutError:
        pass
    _signal_group(proc, pgid, signal.SIGKILL)
    with suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


def _signal_group(proc: asyncio.subprocess.Process, pgid: int | None, sig: signal.Signals) -> None:
    if proc.returncode is not None:
        return
    if pgid is not None:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
            return
    with suppress(ProcessLookupError, OSError):
        proc.send_signal(sig)


class OcRuntimeClient:
    """Live disk version reader and cancellable `opencode upgrade` runner."""

    def __init__(
        self,
        opencode_bin: str = "opencode",
        *,
        global_opencode_dir: Path | str | None = None,
        version_timeout_sec: float = 10.0,
        update_timeout_sec: float = 120.0,
        terminate_grace_sec: float = 2.0,
        runner: CommandRunner = default_command_runner,
        which: Callable[[str], str | None] = resolve_opencode_executable,
    ) -> None:
        self._opencode_bin = opencode_bin
        self._global_opencode_dir = (
            Path(global_opencode_dir) if global_opencode_dir is not None else None
        )
        self._version_timeout_sec = version_timeout_sec
        self._update_timeout_sec = update_timeout_sec
        self._terminate_grace_sec = terminate_grace_sec
        self._runner = runner
        self._which = which

    @property
    def opencode_bin(self) -> str:
        return self._opencode_bin

    def _effective_bin(self) -> str:
        if self._runner is default_command_runner:
            resolved = self._which(self._opencode_bin)
            if resolved:
                return resolved
        return self._opencode_bin

    def get_executable_path(self) -> str | None:
        return self._which(self._opencode_bin)

    def get_disk_version(self) -> str | None:
        """Probe `[opencode_bin, "--version"]` live from disk without permanent lock-in caching."""
        try:
            proc = self._runner([self._effective_bin(), "--version"], self._version_timeout_sec)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return parse_opencode_version_output(proc.stdout)

    def get_updater_state(self) -> OcUpdaterState | None:
        return read_updater_state(self._global_opencode_dir)

    def run_update(self, *, timeout_sec: float | None = None) -> OcUpdateResult:
        """Execute `opencode upgrade` synchronously with DEVNULL stdin and fail-loud errors."""
        effective_timeout = self._update_timeout_sec if timeout_sec is None else timeout_sec
        previous_version = self.get_disk_version()
        try:
            proc = self._runner([self._effective_bin(), "upgrade"], effective_timeout)
        except subprocess.TimeoutExpired as exc:
            raise OcSdkError(
                "OC_UPDATE_TIMEOUT",
                f"'{self._opencode_bin} upgrade' timed out after {effective_timeout}s.",
                details={"timeout_sec": effective_timeout},
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise OcSdkError(
                "OC_UPDATE_FAILED",
                f"Failed to execute '{self._opencode_bin} upgrade': {exc}",
                details={"cause": str(exc)},
            ) from exc

        stdout_clean = ANSI_ESCAPE_RE.sub("", proc.stdout or "").strip()
        stderr_clean = ANSI_ESCAPE_RE.sub("", proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr_clean or stdout_clean or f"exit {proc.returncode}"
            raise OcSdkError(
                "OC_UPDATE_FAILED",
                f"'{self._opencode_bin} upgrade' exited with {proc.returncode}: {detail}",
                details={
                    "returncode": proc.returncode,
                    "stdout": stdout_clean,
                    "stderr": stderr_clean,
                },
            )

        current_version = self.get_disk_version()
        executable_path = self.get_executable_path()
        changed = bool(
            previous_version and current_version and previous_version != current_version
        )
        return OcUpdateResult(
            previous_version=previous_version,
            current_version=current_version,
            changed=changed,
            executable_path=executable_path,
            stdout=stdout_clean,
            stderr=stderr_clean,
            checked_at=utc_now_iso(),
        )

    async def run_update_async(self, *, timeout_sec: float | None = None) -> OcUpdateResult:
        """Execute `opencode upgrade` in an isolated cancellable process group."""
        if self._runner is not default_command_runner:
            return await asyncio.to_thread(self.run_update, timeout_sec=timeout_sec)

        effective_timeout = self._update_timeout_sec if timeout_sec is None else timeout_sec
        previous_version = await asyncio.to_thread(self.get_disk_version)
        try:
            proc = await asyncio.create_subprocess_exec(
                self._effective_bin(),
                "upgrade",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise OcSdkError(
                "OC_UPDATE_FAILED",
                f"Failed to execute '{self._opencode_bin} upgrade': {exc}",
                details={"cause": str(exc)},
            ) from exc

        pgid: int | None = None
        with suppress(ProcessLookupError, OSError):
            pgid = os.getpgid(proc.pid)

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=effective_timeout
            )
        except TimeoutError as exc:
            cleanup = asyncio.create_task(
                _terminate_process_group(proc, pgid, self._terminate_grace_sec)
            )
            with suppress(BaseException):
                await asyncio.shield(cleanup)
            raise OcSdkError(
                "OC_UPDATE_TIMEOUT",
                f"'{self._opencode_bin} upgrade' timed out after {effective_timeout}s.",
                details={"timeout_sec": effective_timeout},
            ) from exc
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                _terminate_process_group(proc, pgid, self._terminate_grace_sec)
            )
            with suppress(BaseException):
                await asyncio.shield(cleanup)
            raise

        stdout_clean = ANSI_ESCAPE_RE.sub("", stdout_b.decode("utf-8", errors="replace")).strip()
        stderr_clean = ANSI_ESCAPE_RE.sub("", stderr_b.decode("utf-8", errors="replace")).strip()
        if proc.returncode != 0:
            detail = stderr_clean or stdout_clean or f"exit {proc.returncode}"
            raise OcSdkError(
                "OC_UPDATE_FAILED",
                f"'{self._opencode_bin} upgrade' exited with {proc.returncode}: {detail}",
                details={
                    "returncode": proc.returncode,
                    "stdout": stdout_clean,
                    "stderr": stderr_clean,
                },
            )

        current_version = await asyncio.to_thread(self.get_disk_version)
        executable_path = self.get_executable_path()
        changed = bool(
            previous_version and current_version and previous_version != current_version
        )
        return OcUpdateResult(
            previous_version=previous_version,
            current_version=current_version,
            changed=changed,
            executable_path=executable_path,
            stdout=stdout_clean,
            stderr=stderr_clean,
            checked_at=utc_now_iso(),
        )
