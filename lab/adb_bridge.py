"""ADB transport bridge with root escalation, Wi-Fi ADB helpers, and process tracking."""

from __future__ import annotations

import base64
import logging
import posixpath
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from lab import (
    AdbConnectionError,
    GpuFaultError,
    K70PLabError,
    PreflightError,
    SafetyAbortError,
    SensorReadError,
)

logger = logging.getLogger(__name__)

_UID_RE = re.compile(r"uid=(\d+)")
_IPV4_SRC_RE = re.compile(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})\b")
_IPV4_INET_RE = re.compile(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})/")


def _quote_single_sh(cmd: str) -> str:
    """Escape a shell string for wrapping inside single quotes."""
    return cmd.replace("'", "'\"'\"'")


class CommandResult(BaseModel):
    """Result of an executed ADB command."""

    returncode: int
    stdout: str
    stderr: str
    duration_s: float


class AdbBridge:
    """Thread-safe wrapper over the host ``adb`` CLI with tracked subprocesses."""

    def __init__(
        self,
        serial: str | None = None,
        adb_bin: str = "adb",
        default_timeout_s: float = 15.0,
    ) -> None:
        self.serial = serial
        self.adb_bin = adb_bin
        self.default_timeout_s = default_timeout_s
        self._active_procs: set[subprocess.Popen[Any]] = set()
        self._proc_lock = threading.Lock()

    def _base_cmd(self) -> list[str]:
        if self.serial:
            return [self.adb_bin, "-s", self.serial]
        return [self.adb_bin]

    def _register_proc(self, proc: subprocess.Popen[Any]) -> None:
        with self._proc_lock:
            self._active_procs.add(proc)

    def _unregister_proc(self, proc: subprocess.Popen[Any]) -> None:
        with self._proc_lock:
            self._active_procs.discard(proc)

    def cleanup_processes(self) -> int:
        """Terminate and reap all tracked active ADB subprocesses."""
        with self._proc_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()

        cleaned = 0
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
                cleaned += 1
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.debug("Error cleaning up process %s: %s", proc, exc)
        return cleaned

    def run(
        self,
        args: list[str],
        timeout_s: float | None = None,
        check: bool = True,
    ) -> CommandResult:
        """Execute an ``adb`` command with timeout and active-process tracking."""
        timeout = self.default_timeout_s if timeout_s is None else timeout_s
        cmd = self._base_cmd() + args
        t0 = time.monotonic()

        try:
            proc: subprocess.Popen[str] = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise AdbConnectionError(f"Failed to launch {self.adb_bin}: {exc}") from exc

        self._register_proc(proc)
        try:
            try:
                stdout_raw, stderr_raw = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                try:
                    proc.communicate(timeout=2.0)
                except Exception:
                    pass
                raise AdbConnectionError(
                    f"ADB command timed out after {timeout:.1f}s: {' '.join(cmd)}"
                ) from exc
        finally:
            self._unregister_proc(proc)

        duration_s = time.monotonic() - t0
        stdout = (stdout_raw or "").replace("\r\n", "\n")
        stderr = (stderr_raw or "").replace("\r\n", "\n")
        result = CommandResult(
            returncode=int(proc.returncode or 0),
            stdout=stdout,
            stderr=stderr,
            duration_s=duration_s,
        )

        if check and result.returncode != 0:
            detail = stderr.strip() or stdout.strip() or f"exit code {result.returncode}"
            raise AdbConnectionError(f"ADB command failed ({' '.join(args)}): {detail}")
        return result

    def shell(
        self,
        cmd: str,
        su: bool = False,
        timeout_s: float | None = None,
        check: bool = True,
    ) -> CommandResult:
        """Run a shell command on the device, optionally escalated via ``su -c``."""
        remote_cmd = f"su -c '{_quote_single_sh(cmd)}'" if su else cmd
        return self.run(["shell", remote_cmd], timeout_s=timeout_s, check=check)

    def verify_root(self) -> int:
        """Verify ``su -c id`` reports ``uid=0`` and return ``0``."""
        res = self.shell("id", su=True, check=True)
        match = _UID_RE.search(res.stdout)
        if not match or int(match.group(1)) != 0:
            raise AdbConnectionError(
                f"Root check failed; expected uid=0, got: {res.stdout.strip()!r}"
            )
        return 0

    def get_serial(self) -> str:
        """Return configured serial or query ``adb get-serialno``."""
        if self.serial:
            return self.serial
        res = self.run(["get-serialno"], check=True)
        serial = res.stdout.strip()
        if not serial or serial.lower() == "unknown":
            raise AdbConnectionError(f"Invalid ADB serial returned: {serial!r}")
        return serial

    def enable_tcpip(self, port: int = 5555) -> CommandResult:
        """Switch ADB daemon on device to listen on TCP/IP port."""
        return self.run(["tcpip", str(port)], check=True)

    def detect_wlan_ip(self) -> str:
        """Detect the device's active Wi-Fi IPv4 address."""
        res = self.shell(
            "ip -4 route get 1.1.1.1 2>/dev/null || ip -4 addr show wlan0 2>/dev/null",
            su=False,
            check=False,
        )
        for pattern in (_IPV4_SRC_RE, _IPV4_INET_RE):
            match = pattern.search(res.stdout)
            if match and match.group(1) != "127.0.0.1":
                return match.group(1)

        prop_res = self.shell("getprop dhcp.wlan0.ipaddress", su=False, check=False)
        ip = prop_res.stdout.strip()
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip) and ip != "127.0.0.1":
            return ip

        raise AdbConnectionError(
            f"Unable to detect device WLAN IPv4 address from output: {res.stdout.strip()!r}"
        )

    def connect_wifi(self, ip: str, port: int = 5555) -> str:
        """Connect to device over Wi-Fi ADB and bind this bridge to that target."""
        target = f"{ip}:{port}"
        res = self.run(["connect", target], check=True)
        combined = f"{res.stdout}\n{res.stderr}".lower()
        if "connected to" not in combined:
            raise AdbConnectionError(f"Failed to connect to {target}: {res.stdout.strip()}")
        self.serial = target
        return target

    def read_sysfs(self, path: str, su: bool = True) -> str:
        """Read a sysfs or proc file and return stripped contents."""
        res = self.shell(f"cat {shlex.quote(path)}", su=su, check=False)
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or f"rc={res.returncode}"
            raise SensorReadError(f"Failed to read {path}: {detail}")
        return res.stdout.strip()

    def write_sysfs(
        self,
        path: str,
        value: str | int | float,
        verify: bool = True,
        su: bool = True,
    ) -> None:
        """Write a value to sysfs and optionally verify readback."""
        val_str = str(value).strip()
        cmd = f"printf '%s' {shlex.quote(val_str)} > {shlex.quote(path)}"
        res = self.shell(cmd, su=su, check=False)
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or f"rc={res.returncode}"
            raise AdbConnectionError(f"Failed to write {val_str!r} to {path}: {detail}")

        if verify:
            actual = self.read_sysfs(path, su=su)
            if actual != val_str and not _numeric_values_equal(actual, val_str):
                raise SensorReadError(
                    f"Sysfs write verification failed for {path}: "
                    f"wrote {val_str!r}, read {actual!r}"
                )

    def push(
        self,
        local_path: Path | str,
        remote_path: str,
        timeout_s: float = 60.0,
    ) -> None:
        """Push a local file to the device."""
        self.run(["push", str(local_path), remote_path], timeout_s=timeout_s, check=True)

    def pull(
        self,
        remote_path: str,
        local_path: Path | str,
        timeout_s: float = 60.0,
    ) -> None:
        """Pull a remote file from the device."""
        self.run(["pull", remote_path, str(local_path)], timeout_s=timeout_s, check=True)

    def push_via_su(
        self,
        local_path: Path | str,
        remote_path: str,
        mode: str = "644",
        timeout_s: float = 60.0,
    ) -> None:
        """Upload a file via ``su`` stdin base64 pipe (bypasses /data/local/tmp shell restrictions)."""
        raw_bytes = Path(local_path).read_bytes()
        b64_payload = base64.b64encode(raw_bytes).decode("ascii")
        parent = posixpath.dirname(remote_path) or "/"
        tmp_remote = f"{remote_path}.tmp"
        script = (
            f"mkdir -p {shlex.quote(parent)} && "
            f"base64 -d > {shlex.quote(tmp_remote)} && "
            f"chmod {shlex.quote(mode)} {shlex.quote(tmp_remote)} && "
            f"mv -f {shlex.quote(tmp_remote)} {shlex.quote(remote_path)}"
        )
        cmd = self._base_cmd() + ["shell", f"su -c '{_quote_single_sh(script)}'"]

        try:
            proc: subprocess.Popen[str] = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise AdbConnectionError(f"Failed to launch {self.adb_bin} push_via_su: {exc}") from exc

        self._register_proc(proc)
        try:
            try:
                stdout_raw, stderr_raw = proc.communicate(input=b64_payload, timeout=timeout_s)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                try:
                    proc.communicate(timeout=2.0)
                except Exception:
                    pass
                raise AdbConnectionError(
                    f"ADB push_via_su timed out after {timeout_s:.1f}s for {remote_path}"
                ) from exc
        finally:
            self._unregister_proc(proc)

        if int(proc.returncode or 0) != 0:
            detail = (stderr_raw or "").strip() or (stdout_raw or "").strip() or f"rc={proc.returncode}"
            raise AdbConnectionError(f"ADB push_via_su failed ({remote_path}): {detail}")

    def pull_via_su(
        self,
        remote_path: str,
        local_path: Path | str,
        timeout_s: float = 60.0,
    ) -> None:
        """Download a remote file via ``adb exec-out su -c cat`` as raw bytes."""
        script = f"cat {shlex.quote(remote_path)}"
        cmd = self._base_cmd() + ["exec-out", f"su -c '{_quote_single_sh(script)}'"]

        try:
            proc: subprocess.Popen[bytes] = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
            )
        except OSError as exc:
            raise AdbConnectionError(f"Failed to launch {self.adb_bin} pull_via_su: {exc}") from exc

        self._register_proc(proc)
        try:
            try:
                stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                try:
                    proc.communicate(timeout=2.0)
                except Exception:
                    pass
                raise AdbConnectionError(
                    f"ADB pull_via_su timed out after {timeout_s:.1f}s for {remote_path}"
                ) from exc
        finally:
            self._unregister_proc(proc)

        if int(proc.returncode or 0) != 0:
            detail = (stderr_bytes or b"").decode("utf-8", errors="replace").strip() or f"rc={proc.returncode}"
            raise AdbConnectionError(f"ADB pull_via_su failed ({remote_path}): {detail}")

        dest = Path(local_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(stdout_bytes or b"")

    def popen_su_stream(self, remote_cmd: str) -> subprocess.Popen[str]:
        """Start a persistent ``adb shell su -c`` streaming subprocess."""
        cmd = self._base_cmd() + ["shell", f"su -c '{_quote_single_sh(remote_cmd)}'"]
        try:
            proc: subprocess.Popen[str] = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise AdbConnectionError(f"Failed to start ADB stream: {exc}") from exc
        self._register_proc(proc)
        return proc

    def close_stream(self, proc: subprocess.Popen[Any]) -> None:
        """Terminate and unregister a streaming subprocess opened by ``popen_su_stream``."""
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        finally:
            self._unregister_proc(proc)

    def get_dmesg_tail(self, lines: int = 200) -> str:
        """Return the tail of kernel ``dmesg`` output."""
        res = self.shell(f"dmesg | tail -n {int(lines)}", su=True, check=True)
        return res.stdout

    def write_kmsg_marker(self, marker: str) -> None:
        """Write an anchor marker to ``/dev/kmsg`` for delta dmesg scanning."""
        self.shell(
            f"printf '%s\\n' {shlex.quote(marker)} > /dev/kmsg",
            su=True,
            check=True,
        )


def _numeric_values_equal(lhs: str, rhs: str) -> bool:
    try:
        return abs(float(lhs) - float(rhs)) <= 1e-6
    except ValueError:
        return False


__all__ = [
    "CommandResult",
    "AdbBridge",
    "K70PLabError",
    "AdbConnectionError",
    "PreflightError",
    "SensorReadError",
    "SafetyAbortError",
    "GpuFaultError",
]
