"""Real-time safety watchdog, GPU dmesg fault scanner, and stock sysfs rollback."""

from __future__ import annotations

import logging
import re
import shlex
import signal
import threading
import time
from typing import Any, Callable

from pydantic import BaseModel

from lab import (
    AdbConnectionError,
    GpuFaultError,
    K70PLabError,
    PreflightError,
    SafetyAbortError,
    SensorReadError,
)
from lab.adb_bridge import AdbBridge
from lab.discovery import DeviceCapabilities, StockBaseline
from lab.telemetry_stream import TelemetrySample, TelemetryStream

logger = logging.getLogger(__name__)

GPU_FAULT_PATTERN = re.compile(
    r"kgsl.*fault|page fault|gpu hang|snapshot|recovery|fence timeout|adreno.*err|gmu.*err",
    re.IGNORECASE,
)


class SafetyThresholds(BaseModel):
    """Hard safety abort limits for battery, skin, SoC, heartbeat, and NA streaks."""

    max_batt_c: float = 45.5
    max_skin_c: float | None = 65.0
    max_soc_c: float = 90.0
    heartbeat_timeout_s: float = 10.0
    min_batt_pct: int = 10
    max_consec_na: int = 10


class SafetyGuard:
    """Monitors telemetry, scans dmesg for GPU faults, and restores stock baseline on abort."""

    def __init__(
        self,
        adb: AdbBridge,
        caps: DeviceCapabilities,
        baseline: StockBaseline | None = None,
        thresholds: SafetyThresholds | None = None,
        on_abort: Callable[[str], None] | None = None,
        watchdog_interval_s: float = 0.25,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.baseline = baseline
        self.thresholds = thresholds or SafetyThresholds()
        self.on_abort = on_abort
        self.watchdog_interval_s = watchdog_interval_s

        self._lock = threading.Lock()
        self._consec_na = 0
        self._last_heartbeat_mono = time.monotonic()
        self._last_seen_ts_ms: int | None = None

        self.aborted = False
        self.abort_reason: str | None = None
        self.restore_calls: list[str] = []
        self.restore_errors: list[str] = []

        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._signals_installed = False

    def _trigger_emergency(
        self,
        reason: str,
        callback: Callable[[str], None] | None = None,
    ) -> None:
        first_trigger = False
        with self._lock:
            if not self.aborted:
                self.aborted = True
                self.abort_reason = reason
                first_trigger = True

        if first_trigger:
            self.emergency_restore(reason)
            cb = callback or self.on_abort
            if cb is not None:
                try:
                    cb(reason)
                except Exception as exc:
                    logger.error("SafetyGuard on_abort callback failed: %s", exc)

    def check_sample(self, sample: TelemetrySample) -> None:
        """Validate a single ``TelemetrySample`` against all hard safety thresholds."""
        with self._lock:
            self._last_heartbeat_mono = time.monotonic()
            self._last_seen_ts_ms = sample.ts_ms

        th = self.thresholds
        if sample.t_batt_c is not None and sample.t_batt_c >= th.max_batt_c:
            reason = f"Battery temperature {sample.t_batt_c:.2f}°C >= {th.max_batt_c:.2f}°C"
            self._trigger_emergency(reason)
            raise SafetyAbortError(reason)

        if sample.t_soc_c is not None and sample.t_soc_c >= th.max_soc_c:
            reason = f"SoC temperature {sample.t_soc_c:.2f}°C >= {th.max_soc_c:.2f}°C"
            self._trigger_emergency(reason)
            raise SafetyAbortError(reason)

        if th.max_skin_c is not None and sample.t_skin_c is not None and sample.t_skin_c >= th.max_skin_c:
            reason = f"Skin temperature {sample.t_skin_c:.2f}°C >= {th.max_skin_c:.2f}°C"
            self._trigger_emergency(reason)
            raise SafetyAbortError(reason)

        if sample.batt_pct is not None and sample.batt_pct < th.min_batt_pct:
            reason = f"Battery capacity {sample.batt_pct}% < {th.min_batt_pct}%"
            self._trigger_emergency(reason)
            raise SafetyAbortError(reason)

        all_key_missing = (
            sample.t_batt_c is None
            and sample.t_soc_c is None
            and sample.power_mw is None
        )
        with self._lock:
            if all_key_missing:
                self._consec_na += 1
            else:
                self._consec_na = 0
            na_streak = self._consec_na

        if na_streak >= th.max_consec_na:
            reason = f"Consecutive missing telemetry sensors ({na_streak} >= {th.max_consec_na})"
            self._trigger_emergency(reason)
            raise SafetyAbortError(reason)

    def reset_state(self) -> None:
        """Reset per-run abort and heartbeat state while preserving restore audit history."""
        with self._lock:
            self.aborted = False
            self.abort_reason = None
            self._consec_na = 0
            self._last_seen_ts_ms = None
            self._last_heartbeat_mono = time.monotonic()

    def start_watchdog(
        self,
        stream: TelemetryStream | None = None,
        on_abort: Callable[[str], None] | None = None,
    ) -> None:
        """Start background watchdog thread checking stream health and thresholds."""
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return

        with self._lock:
            self._last_heartbeat_mono = time.monotonic()
            self._last_seen_ts_ms = None
            self._watchdog_stop.clear()

        def _loop() -> None:
            while not self._watchdog_stop.is_set():
                if stream is not None:
                    latest = stream.get_latest()
                    if latest is not None:
                        with self._lock:
                            is_new = (
                                self._last_seen_ts_ms is None
                                or latest.ts_ms != self._last_seen_ts_ms
                            )
                        if is_new:
                            try:
                                self.check_sample(latest)
                            except SafetyAbortError as exc:
                                if on_abort is not None and on_abort is not self.on_abort:
                                    try:
                                        on_abort(str(exc))
                                    except Exception:
                                        pass
                                return

                with self._lock:
                    elapsed = time.monotonic() - self._last_heartbeat_mono
                if elapsed > self.thresholds.heartbeat_timeout_s:
                    reason = (
                        f"Telemetry stream heartbeat lost for {elapsed:.2f}s "
                        f"(> {self.thresholds.heartbeat_timeout_s:.2f}s)"
                    )
                    self._trigger_emergency(reason, callback=on_abort)
                    return

                self._watchdog_stop.wait(self.watchdog_interval_s)

        self._watchdog_thread = threading.Thread(
            target=_loop,
            name="safety-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        """Stop the background safety watchdog thread cleanly."""
        self._watchdog_stop.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=2.0)
            self._watchdog_thread = None

    def raise_if_aborted(self) -> None:
        """Raise ``SafetyAbortError`` if the guard has already triggered an abort."""
        if self.aborted:
            raise SafetyAbortError(self.abort_reason or "Safety abort triggered")

    def scan_dmesg_gpu_faults(
        self,
        dmesg_text: str,
        since_marker: str | None = None,
    ) -> list[str]:
        """Return lines matching GPU fault/hang patterns after ``since_marker``."""
        lines = dmesg_text.splitlines()
        if since_marker:
            marker_idx = -1
            for idx, line in enumerate(lines):
                if since_marker in line:
                    marker_idx = idx
            if marker_idx >= 0:
                lines = lines[marker_idx + 1 :]

        return [
            line.strip()
            for line in lines
            if line.strip() and GPU_FAULT_PATTERN.search(line)
        ]

    def assert_no_gpu_faults(
        self,
        dmesg_text: str,
        since_marker: str | None = None,
    ) -> None:
        """Raise ``GpuFaultError`` if any GPU fault is found in ``dmesg_text``."""
        faults = self.scan_dmesg_gpu_faults(dmesg_text, since_marker=since_marker)
        if faults:
            raise GpuFaultError(
                f"Detected {len(faults)} GPU fault(s) in kernel dmesg: {faults[0]}"
            )

    def _safe_write(self, path: str, value: str | int | float, verify: bool = False) -> None:
        try:
            self.adb.write_sysfs(path, value, verify=verify, su=True)
        except Exception as exc:
            msg = f"Failed to restore {path}={value!r}: {exc}"
            logger.error(msg)
            self.restore_errors.append(msg)

    def emergency_restore(self, reason: str) -> None:
        """Restore stock CPU, GPU, WALT, uclamp, display, and Android settings."""
        logger.critical("SafetyGuard emergency_restore triggered: %s", reason)
        self.restore_calls.append(reason)

        if self.baseline is None:
            for key, pol in self.caps.cpu_policies.items():
                if pol.scaling_available_frequencies:
                    self._safe_write(pol.scaling_max_freq_path, pol.scaling_available_frequencies[-1])
                    self._safe_write(pol.scaling_min_freq_path, pol.scaling_available_frequencies[0])
            if self.caps.gpu.pwrlevel_table:
                lvls = [entry.pwrlevel for entry in self.caps.gpu.pwrlevel_table]
                if self.caps.gpu.freq_direction == "descending_pwrlevel":
                    self._safe_write(self.caps.gpu.max_pwrlevel_path, min(lvls))
                    self._safe_write(self.caps.gpu.min_pwrlevel_path, max(lvls))
                else:
                    self._safe_write(self.caps.gpu.min_pwrlevel_path, min(lvls))
                    self._safe_write(self.caps.gpu.max_pwrlevel_path, max(lvls))
            return

        base = self.baseline

        # 1. CPU min/max frequencies per policy (write max first, fallback min-then-max)
        for key, pol_snap in base.cpu_policies.items():
            pol_cap = self.caps.cpu_policies.get(key)
            if pol_cap is None:
                continue
            try:
                self.adb.write_sysfs(
                    pol_cap.scaling_max_freq_path,
                    pol_snap.scaling_max_freq,
                    verify=False,
                    su=True,
                )
                self.adb.write_sysfs(
                    pol_cap.scaling_min_freq_path,
                    pol_snap.scaling_min_freq,
                    verify=False,
                    su=True,
                )
            except Exception:
                self._safe_write(pol_cap.scaling_min_freq_path, pol_snap.scaling_min_freq)
                self._safe_write(pol_cap.scaling_max_freq_path, pol_snap.scaling_max_freq)

        # 2. GPU KGSL min/max pwrlevel + bus_split
        self._safe_write(self.caps.gpu.min_pwrlevel_path, base.gpu.min_pwrlevel)
        self._safe_write(self.caps.gpu.max_pwrlevel_path, base.gpu.max_pwrlevel)
        if base.gpu.bus_split is not None and self.caps.gpu.bus_split_path:
            self._safe_write(self.caps.gpu.bus_split_path, base.gpu.bus_split)

        # 3. WALT parameters per policy
        for key, walt_snap in base.walt.items():
            pol_cap = self.caps.cpu_policies.get(key)
            if pol_cap is None:
                continue
            if walt_snap.up_rate_limit_us is not None and pol_cap.walt_paths.up_rate_limit_us:
                self._safe_write(
                    pol_cap.walt_paths.up_rate_limit_us, walt_snap.up_rate_limit_us
                )
            if walt_snap.down_rate_limit_us is not None and pol_cap.walt_paths.down_rate_limit_us:
                self._safe_write(
                    pol_cap.walt_paths.down_rate_limit_us, walt_snap.down_rate_limit_us
                )
            if walt_snap.hispeed_load is not None and pol_cap.walt_paths.hispeed_load:
                self._safe_write(pol_cap.walt_paths.hispeed_load, walt_snap.hispeed_load)

        # 4. Uclamp top-app
        self._safe_write(self.caps.uclamp.top_app_min_path, base.uclamp.top_app_min)
        self._safe_write(self.caps.uclamp.top_app_max_path, base.uclamp.top_app_max)

        # 5. Display dfps_enable
        if base.dfps_enable is not None and self.caps.display.dfps_enable_path:
            self._safe_write(self.caps.display.dfps_enable_path, base.dfps_enable)

        # 6. Android settings namespace
        for ns, kv in base.android_settings.items():
            for skey, sval in kv.items():
                try:
                    self.adb.shell(
                        f"settings put {ns} {skey} {shlex.quote(str(sval))}",
                        su=True,
                        check=False,
                    )
                except Exception as exc:
                    msg = f"Failed to restore setting {ns}.{skey}={sval!r}: {exc}"
                    logger.error(msg)
                    self.restore_errors.append(msg)

    def _handle_signal(self, signum: int, frame: Any) -> None:
        reason = f"Signal {signum} received"
        self._trigger_emergency(reason)
        if signum == signal.SIGINT:
            raise KeyboardInterrupt(reason)
        raise SafetyAbortError(reason)

    def __enter__(self) -> "SafetyGuard":
        if threading.current_thread() is threading.main_thread():
            self._prev_sigint = signal.getsignal(signal.SIGINT)
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
            self._signals_installed = True
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop_watchdog()
        if self._signals_installed and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, self._prev_sigint)
            signal.signal(signal.SIGTERM, self._prev_sigterm)
            self._signals_installed = False

        if exc_type is not None:
            reason = f"Exception rollback ({exc_type.__name__}): {exc_val}"
            if not self.aborted:
                self._trigger_emergency(reason)


__all__ = [
    "GPU_FAULT_PATTERN",
    "SafetyThresholds",
    "SafetyGuard",
    "K70PLabError",
    "AdbConnectionError",
    "PreflightError",
    "SensorReadError",
    "SafetyAbortError",
    "GpuFaultError",
]
