"""Thermal cooldown gate enforcing battery discharging state, conditional Auto-Home, and resume verification."""

from __future__ import annotations

import logging
import math
import re
import shlex
import time
from collections import deque
from typing import Callable

from pydantic import BaseModel

from lab import SafetyAbortError, SensorReadError
from lab.adb_bridge import AdbBridge
from lab.discovery import DeviceCapabilities
from lab.telemetry_stream import TelemetryStream

logger = logging.getLogger(__name__)

_TASK_ID_PATTERNS = (
    re.compile(r"Task\{[^}]*#(\d+)[^}]*%s"),
    re.compile(r"taskId=(\d+)[^}\n]*%s"),
)


class CooldownConfig(BaseModel):
    """Thresholds, stability window, and conditional Auto-Home configuration."""

    target_batt_c: float = 36.5
    target_skin_c: float | None = None
    max_wait_s: float = 600.0
    poll_interval_s: float = 5.0
    stable_window_samples: int = 3
    stable_tolerance_c: float = 0.4
    start_temp_c: float | None = None
    start_temp_tolerance_c: float = 0.5
    auto_home: bool = True
    target_package: str | None = None
    quick_stable_wait_s: float = 2.0
    live_poll_interval_s: float = 2.0
    resume_settle_s: float = 3.0
    resume_gpu_busy_threshold_pct: float = 20.0
    resume_gpu_busy_check_s: float = 8.0
    resume_manual_timeout_s: float = 30.0


class CooldownResult(BaseModel):
    """Result returned by ``CooldownGate.wait_until_cool``."""

    passed: bool
    waited_s: float
    final_batt_c: float
    final_skin_c: float
    timed_out: bool
    used_auto_home: bool = False
    pause_detected: bool = False
    resumed_gpu_busy_pct: float | None = None


def _validate_temp_c(value: float | None, sensor_name: str, max_valid_c: float = 80.0) -> float:
    if value is None:
        raise SensorReadError(f"Missing {sensor_name} temperature reading (None)")
    if math.isnan(value) or math.isinf(value):
        raise SensorReadError(f"Non-finite {sensor_name} temperature reading: {value!r}")
    if value == -999.0 or value <= 0.0 or value >= max_valid_c:
        raise SensorReadError(
            f"Out-of-range {sensor_name} temperature reading: {value}°C"
        )
    return float(value)


def _parse_gpu_busy_text(raw: str) -> float | None:
    cleaned = raw.replace("%", " ").strip()
    if not cleaned:
        return None
    tokens = cleaned.split()
    try:
        if len(tokens) >= 2:
            busy = float(tokens[0])
            total = float(tokens[1])
            if total > 0:
                return max(0.0, min(100.0, 100.0 * busy / total))
        val = float(tokens[0])
        return max(0.0, min(100.0, val))
    except ValueError:
        return None


class CooldownGate:
    """Blocks trial execution until battery & skin temperatures are cool and stable."""

    def __init__(
        self,
        adb: AdbBridge,
        caps: DeviceCapabilities,
        config: CooldownConfig | None = None,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.config = config or CooldownConfig()

    def _read_status_and_temps(
        self,
        telemetry: TelemetryStream | None,
    ) -> tuple[str, float, float]:
        if telemetry is not None:
            sample = telemetry.get_latest()
            if sample is not None:
                status = (
                    sample.batt_status
                    if sample.batt_status is not None
                    else self.adb.read_sysfs(self.caps.power_calibration.status_path, su=True)
                )
                batt_c = _validate_temp_c(sample.t_batt_c, "battery", max_valid_c=80.0)
                skin_c = _validate_temp_c(sample.t_skin_c, "skin", max_valid_c=95.0)
                return status, batt_c, skin_c

        status = self.adb.read_sysfs(self.caps.power_calibration.status_path, su=True)
        try:
            batt_raw = float(
                self.adb.read_sysfs(self.caps.thermal_zones.battery.zone_path, su=True)
            )
            skin_raw = float(
                self.adb.read_sysfs(self.caps.thermal_zones.skin.zone_path, su=True)
            )
        except ValueError as exc:
            raise SensorReadError(f"Non-numeric thermal sysfs value: {exc}") from exc

        if batt_raw == -999 or skin_raw == -999:
            raise SensorReadError("Thermal sysfs returned invalid sentinel -999")

        batt_c = _validate_temp_c(
            batt_raw * self.caps.thermal_zones.battery.scale_to_c, "battery", max_valid_c=80.0
        )
        skin_c = _validate_temp_c(
            skin_raw * self.caps.thermal_zones.skin.scale_to_c, "skin", max_valid_c=95.0
        )
        return status, batt_c, skin_c

    def _find_task_id(self, package: str) -> int | None:
        try:
            res = self.adb.shell("dumpsys activity activities", su=True, timeout_s=10.0, check=False)
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout:
            return None

        esc_pkg = re.escape(package)
        pat_task = re.compile(rf"Task\{{[^\n}}]*#(\d+)[^\n}}]*{esc_pkg}")
        pat_tid = re.compile(rf"taskId=(\d+)[^\n]*{esc_pkg}")
        pat_rev = re.compile(rf"{esc_pkg}[^\n]*taskId=(\d+)")
        for line in res.stdout.splitlines():
            for pat in (pat_task, pat_tid, pat_rev):
                m = pat.search(line)
                if m:
                    return int(m.group(1))
        return None

    def _read_gpu_busy_pct(self) -> float | None:
        candidates: list[str] = []
        if self.caps.gpu.busy_path:
            candidates.append(self.caps.gpu.busy_path)
        for fallback in (
            "/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage",
            "/sys/class/kgsl/kgsl-3d0/gpubusy",
        ):
            if fallback not in candidates:
                candidates.append(fallback)

        for path in candidates:
            try:
                raw = self.adb.read_sysfs(path, su=True)
            except Exception:
                continue
            parsed = _parse_gpu_busy_text(raw)
            if parsed is not None:
                return parsed
        return None

    def _resume_target_app(self, package: str, task_id: int | None) -> None:
        if task_id is not None:
            res = self.adb.shell(
                f"am task move-to-front {int(task_id)}",
                su=True,
                timeout_s=10.0,
                check=False,
            )
            if res.returncode == 0:
                return

        pkg_q = shlex.quote(package)
        comp_res = self.adb.shell(
            f"cmd package resolve-activity --brief {pkg_q} 2>/dev/null | tail -n 1",
            su=True,
            timeout_s=10.0,
            check=False,
        )
        comp = comp_res.stdout.strip()
        if comp and "/" in comp:
            res = self.adb.shell(
                f"am start --activity-reorder-to-front -n {shlex.quote(comp)}",
                su=True,
                timeout_s=10.0,
                check=False,
            )
            if res.returncode == 0:
                return

        self.adb.shell(
            f"monkey -p {pkg_q} -c android.intent.category.LAUNCHER 1",
            su=True,
            timeout_s=15.0,
            check=False,
        )

    def _verify_gpu_resumed(
        self,
        emit: Callable[[str], None],
    ) -> tuple[bool, float | None]:
        cfg = self.config
        if cfg.resume_settle_s > 0:
            time.sleep(cfg.resume_settle_s)

        last_busy = self._read_gpu_busy_pct()
        if last_busy is None:
            return False, None

        check_deadline = time.monotonic() + max(0.0, cfg.resume_gpu_busy_check_s)
        while last_busy is not None and last_busy < cfg.resume_gpu_busy_threshold_pct:
            if time.monotonic() >= check_deadline:
                break
            time.sleep(min(1.0, max(0.05, check_deadline - time.monotonic())))
            last_busy = self._read_gpu_busy_pct()

        if last_busy is None or last_busy >= cfg.resume_gpu_busy_threshold_pct:
            return False, last_busy

        emit(
            "\a[ALERT] App appears PAUSED after resume "
            f"(gpu_busy={last_busy:.1f}% < {cfg.resume_gpu_busy_threshold_pct:.0f}%). "
            "Tap Resume on the phone now..."
        )
        manual_deadline = time.monotonic() + max(0.0, cfg.resume_manual_timeout_s)
        while time.monotonic() < manual_deadline:
            time.sleep(min(1.0, max(0.05, manual_deadline - time.monotonic())))
            cur_busy = self._read_gpu_busy_pct()
            if cur_busy is not None:
                last_busy = cur_busy
                if cur_busy >= cfg.resume_gpu_busy_threshold_pct:
                    emit(f"[Cooldown] Workload resumed (gpu_busy={cur_busy:.1f}%).")
                    return True, cur_busy

        emit(
            "[WARN] Workload remained below GPU busy threshold after resume timeout "
            f"(last gpu_busy={last_busy:.1f}%)."
        )
        return True, last_busy

    def wait_until_cool(
        self,
        telemetry: TelemetryStream | None = None,
        target_package: str | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> CooldownResult:
        """Poll temperatures until cool & stable within tolerance, using Auto-Home only when hot."""
        cfg = self.config
        eff_pkg = target_package or cfg.target_package
        emit: Callable[[str], None] = on_status or (lambda msg: print(msg, flush=True))

        batt_target = (
            cfg.start_temp_c + cfg.start_temp_tolerance_c
            if cfg.start_temp_c is not None
            else cfg.target_batt_c
        )
        window_size = max(1, int(cfg.stable_window_samples))
        batt_window: deque[float] = deque(maxlen=window_size)
        t0 = time.monotonic()
        last_batt_c = 0.0
        last_skin_c = 0.0
        used_auto_home = False
        task_id: int | None = None
        first_reading = True
        temp_history: list[tuple[float, float]] = []

        while True:
            status, batt_c, skin_c = self._read_status_and_temps(telemetry)
            last_batt_c = batt_c
            last_skin_c = skin_c
            now = time.monotonic()
            temp_history.append((now, batt_c))

            if status != "Discharging":
                raise SafetyAbortError(
                    f"Cooldown aborted: battery status is {status!r} (expected 'Discharging')."
                )

            skin_ok = cfg.target_skin_c is None or skin_c <= cfg.target_skin_c
            is_cool_now = batt_c <= batt_target and skin_ok

            if first_reading:
                first_reading = False
                if is_cool_now and eff_pkg is not None and cfg.auto_home:
                    # Already cool: DO NOT press Home; confirm stability quickly then proceed.
                    if cfg.quick_stable_wait_s > 0:
                        time.sleep(cfg.quick_stable_wait_s)
                        status2, batt_c2, skin_c2 = self._read_status_and_temps(telemetry)
                        if status2 != "Discharging":
                            raise SafetyAbortError(
                                f"Cooldown aborted: battery status is {status2!r} (expected 'Discharging')."
                            )
                        skin_ok2 = cfg.target_skin_c is None or skin_c2 <= cfg.target_skin_c
                        if batt_c2 <= batt_target and skin_ok2 and abs(batt_c2 - batt_c) <= cfg.stable_tolerance_c:
                            return CooldownResult(
                                passed=True,
                                waited_s=round(time.monotonic() - t0, 3),
                                final_batt_c=batt_c2,
                                final_skin_c=skin_c2,
                                timed_out=False,
                                used_auto_home=False,
                            )
                        last_batt_c = batt_c2
                        last_skin_c = skin_c2
                        is_cool_now = batt_c2 <= batt_target and skin_ok2
                        batt_c = batt_c2
                    else:
                        return CooldownResult(
                            passed=True,
                            waited_s=round(time.monotonic() - t0, 3),
                            final_batt_c=batt_c,
                            final_skin_c=skin_c,
                            timed_out=False,
                            used_auto_home=False,
                        )

                if not is_cool_now and eff_pkg is not None and cfg.auto_home:
                    task_id = self._find_task_id(eff_pkg)
                    self.adb.shell("input keyevent KEYCODE_HOME", su=True, timeout_s=10.0, check=False)
                    used_auto_home = True
                    emit(
                        f"[Cooldown] T_batt={batt_c:.1f}C > {batt_target:.1f}C -> "
                        f"Auto-Home triggered (saved task_id={task_id})"
                    )

            if is_cool_now:
                batt_window.append(batt_c)
                if (
                    len(batt_window) == window_size
                    and (max(batt_window) - min(batt_window)) <= cfg.stable_tolerance_c
                ):
                    pause_detected = False
                    resumed_busy: float | None = None
                    if used_auto_home and eff_pkg is not None:
                        self._resume_target_app(eff_pkg, task_id)
                        pause_detected, resumed_busy = self._verify_gpu_resumed(emit)
                    return CooldownResult(
                        passed=True,
                        waited_s=round(time.monotonic() - t0, 3),
                        final_batt_c=batt_c,
                        final_skin_c=skin_c,
                        timed_out=False,
                        used_auto_home=used_auto_home,
                        pause_detected=pause_detected,
                        resumed_gpu_busy_pct=resumed_busy,
                    )
            else:
                batt_window.clear()

            elapsed = time.monotonic() - t0
            if used_auto_home:
                rate_c_min = 0.0
                if len(temp_history) >= 2 and (temp_history[-1][0] - temp_history[0][0]) > 0:
                    dt_min = (temp_history[-1][0] - temp_history[0][0]) / 60.0
                    rate_c_min = (temp_history[-1][1] - temp_history[0][1]) / dt_min
                emit(
                    f"[Cooldown] T_batt={batt_c:.1f}/{batt_target:.1f}C | "
                    f"T_skin={skin_c:.1f}C | rate={rate_c_min:+.2f} C/min | elapsed={elapsed:.0f}s"
                )

            if elapsed >= cfg.max_wait_s:
                pause_detected = False
                resumed_busy = None
                if used_auto_home and eff_pkg is not None:
                    self._resume_target_app(eff_pkg, task_id)
                    pause_detected, resumed_busy = self._verify_gpu_resumed(emit)
                return CooldownResult(
                    passed=False,
                    waited_s=round(elapsed, 3),
                    final_batt_c=last_batt_c,
                    final_skin_c=last_skin_c,
                    timed_out=True,
                    used_auto_home=used_auto_home,
                    pause_detected=pause_detected,
                    resumed_gpu_busy_pct=resumed_busy,
                )

            poll_step = min(cfg.poll_interval_s, cfg.live_poll_interval_s) if used_auto_home else cfg.poll_interval_s
            sleep_for = min(poll_step, max(0.0, cfg.max_wait_s - elapsed))
            if sleep_for > 0:
                time.sleep(sleep_for)


__all__ = ["CooldownConfig", "CooldownResult", "CooldownGate"]