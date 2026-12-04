"""Konabess GPU V/F step auditor with dmesg fault detection and bus_min anomaly analysis."""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from lab import GpuFaultError, SafetyAbortError
from lab.adb_bridge import AdbBridge
from lab.cooldown_gate import CooldownGate
from lab.discovery import DeviceCapabilities, GpuPwrLevel, StockBaseline
from lab.perfetto_runner import (
    PerfettoConfig,
    PerfettoMetrics,
    PerfettoRunner,
    compute_gpu_adherence_from_samples,
    evaluate_data_quality_flags,
)
from lab.safety import SafetyGuard
from lab.telemetry_stream import TelemetryStream, TelemetrySummary, TelemetryTarget

logger = logging.getLogger(__name__)

GPU_FAULT_PATTERN = re.compile(
    r"(kgsl.*fault|page fault|gpu hang|snapshot|recovery|fence timeout|adreno.*err|gmu.*err)",
    re.IGNORECASE,
)


class KonabessLevelResult(BaseModel):
    """Audit metrics and stability outcome for a single KGSL pwrlevel."""

    pwrlevel: int
    freq_mhz: int
    actual_gpu_mean_mhz: float | None = None
    actual_gpu_min_mhz: int | None = None
    freq_adherence_pct: float | None = None
    gpu_busy_mean_pct: float | None = None
    gpu_bus_mean_mhz: float | None = None
    avg_fps: float
    low_1pct_fps: float
    low_0_1pct_fps: float
    p99_frame_ms: float
    frametime_cv: float = 0.0
    jank_ratio_pct: float = 0.0
    avg_power_w: float
    power_median_w: float = 0.0
    power_std_w: float = 0.0
    fps_per_watt: float
    t_batt_start_c: float = 0.0
    t_batt_peak_c: float = 0.0
    t_batt_end_c: float = 0.0
    t_skin_peak_c: float = 0.0
    t_soc_peak_c: float = 0.0
    dt_dt_c_per_min: float
    batt_pct_end: int | None = None
    batt_voltage_mean_mv: float | None = None
    cpu_mean_mhz: dict[str, float] = Field(default_factory=dict)
    daemon_override_pct: float = 0.0
    stability_status: Literal["STABLE", "UNSTABLE_UNDERVOLT", "INVALID"]
    dmesg_faults: list[str] = Field(default_factory=list)
    data_quality_flags: list[str] = Field(default_factory=list)
    bus_min_anomaly_warning: bool = False
    invalid_reason: str | None = None


class KonabessAuditReport(BaseModel):
    """Complete Konabess GPU powerlevel sweep report."""

    schema_version: str = "1.0.0"
    audited_at: str
    device_info: dict[str, str | int]
    dmesg_start_marker: str
    levels: list[KonabessLevelResult]
    vf_knee_levels: list[dict[str, int | float | str]] = Field(default_factory=list)
    bus_min_anomalies: list[dict[str, int | float | str]] = Field(default_factory=list)

    def save(self, path: Path) -> None:
        """Persist the audit report deterministically with LF line endings."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.model_dump(), indent=2) + "\n"
        path.write_text(payload, encoding="utf-8", newline="\n")

    @classmethod
    def load(cls, path: Path) -> "KonabessAuditReport":
        """Load a KonabessAuditReport from JSON on disk."""
        return cls.model_validate_json(path.read_text(encoding="utf-8"))


class KonabessAuditor:
    """Sweeps KGSL pwrlevels individually to validate Konabess V/F stability & efficiency."""

    def __init__(
        self,
        adb: AdbBridge,
        caps: DeviceCapabilities,
        telemetry_cls: type[TelemetryStream] | Any = TelemetryStream,
        perfetto_runner: PerfettoRunner | None = None,
        safety: SafetyGuard | None = None,
        cooldown: CooldownGate | None = None,
        baseline: StockBaseline | None = None,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.telemetry_cls = telemetry_cls
        self.perfetto_runner = perfetto_runner or PerfettoRunner(adb=adb)
        self.safety = safety
        self.cooldown = cooldown
        self.baseline = baseline or (safety.baseline if safety is not None else None)

    def _baseline_pwrlevels(self) -> tuple[int, int]:
        """Return baseline (min_pwrlevel, max_pwrlevel) bounds."""
        if self.baseline is not None:
            return int(self.baseline.gpu.min_pwrlevel), int(self.baseline.gpu.max_pwrlevel)
        pwrlevels = [lvl.pwrlevel for lvl in self.caps.gpu.pwrlevel_table]
        if not pwrlevels:
            return 5, 0
        if self.caps.gpu.freq_direction == "descending_pwrlevel":
            return max(pwrlevels), min(pwrlevels)
        return min(pwrlevels), max(pwrlevels)

    def _lock_gpu_pwrlevel(self, level: int) -> None:
        """Lock KGSL min_pwrlevel and max_pwrlevel to a single pwrlevel safely."""
        min_path = self.caps.gpu.min_pwrlevel_path
        max_path = self.caps.gpu.max_pwrlevel_path
        try:
            self.adb.write_sysfs(min_path, level, verify=False)
            self.adb.write_sysfs(max_path, level, verify=True)
            self.adb.write_sysfs(min_path, level, verify=True)
        except Exception:
            # Retry in reverse order in case current min < target < current max or vice versa.
            self.adb.write_sysfs(max_path, level, verify=False)
            self.adb.write_sysfs(min_path, level, verify=True)
            self.adb.write_sysfs(max_path, level, verify=True)

    def _restore_gpu_baseline(self) -> None:
        """Restore baseline GPU min/max pwrlevels regardless of write ordering."""
        base_min, base_max = self._baseline_pwrlevels()
        min_path = self.caps.gpu.min_pwrlevel_path
        max_path = self.caps.gpu.max_pwrlevel_path
        errors: list[Exception] = []
        try:
            self.adb.write_sysfs(min_path, base_min, verify=False)
            self.adb.write_sysfs(max_path, base_max, verify=False)
            self.adb.write_sysfs(min_path, base_min, verify=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            try:
                self.adb.write_sysfs(max_path, base_max, verify=False)
                self.adb.write_sysfs(min_path, base_min, verify=False)
            except Exception as inner_exc:  # noqa: BLE001
                errors.append(inner_exc)
        if errors:
            logger.warning("GPU baseline restore encountered errors: %s", errors[-1])

    @staticmethod
    def _extract_dmesg_delta(
        pre_dmesg: str,
        post_dmesg: str,
        step_marker: str,
        start_marker: str,
    ) -> str:
        """Extract only new dmesg lines emitted after step_marker or pre_dmesg."""
        if step_marker and step_marker in post_dmesg:
            return post_dmesg.split(step_marker, maxsplit=1)[1]
        if start_marker and start_marker in post_dmesg:
            after_start = post_dmesg.split(start_marker, maxsplit=1)[1]
            if step_marker in after_start:
                return after_start.split(step_marker, maxsplit=1)[1]
            post_lines = after_start.splitlines()
        else:
            post_lines = post_dmesg.splitlines()

        if not pre_dmesg:
            return "\n".join(post_lines)

        pre_lines = pre_dmesg.splitlines()
        if pre_lines and post_lines[: len(pre_lines)] == pre_lines:
            return "\n".join(post_lines[len(pre_lines) :])

        pre_set = set(pre_lines)
        delta_lines = [ln for ln in post_lines if ln not in pre_set]
        return "\n".join(delta_lines)

    def _scan_gpu_faults(self, delta_text: str) -> list[str]:
        """Scan kernel dmesg delta for KGSL/Adreno/GMU faults and hangs."""
        faults: list[str] = []
        seen: set[str] = set()

        if self.safety is not None:
            for item in self.safety.scan_dmesg_gpu_faults(delta_text, since_marker=None):
                cleaned = item.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    faults.append(cleaned)

        for raw_line in delta_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if GPU_FAULT_PATTERN.search(line) and line not in seen:
                seen.add(line)
                faults.append(line)

        return faults

    def _summarize_telemetry(
        self,
        samples: list[Any],
        target: TelemetryTarget,
        warmup_s: float = 0.0,
    ) -> TelemetrySummary:
        """Summarize telemetry samples using telemetry_cls.summarize or TelemetryStream.summarize."""
        summarizer = getattr(self.telemetry_cls, "summarize", None)
        if callable(summarizer):
            try:
                sig = inspect.signature(summarizer)
                if "warmup_s" in sig.parameters:
                    return summarizer(samples, target=target, warmup_s=warmup_s)
            except (TypeError, ValueError):
                pass
            return summarizer(samples, target=target)
        return TelemetryStream.summarize(samples, target=target, warmup_s=warmup_s)

    def _wait_cooldown(self, target_package: str) -> None:
        if self.cooldown is None:
            return
        try:
            sig = inspect.signature(self.cooldown.wait_until_cool)
            if "target_package" in sig.parameters:
                self.cooldown.wait_until_cool(target_package=target_package)
                return
        except (TypeError, ValueError):
            pass
        self.cooldown.wait_until_cool()

    @staticmethod
    def select_levels(
        table: list[GpuPwrLevel],
        *,
        order: Literal["ascending", "descending"] = "ascending",
        levels: list[int] | None = None,
        fast: bool = False,
    ) -> list[GpuPwrLevel]:
        """Select and order KGSL pwrlevels for sweeping (ascending freq by default)."""
        by_pwr = {lvl.pwrlevel: lvl for lvl in table}
        if levels is not None:
            selected: list[GpuPwrLevel] = []
            for pwr in levels:
                if pwr not in by_pwr:
                    raise ValueError(
                        f"Requested GPU pwrlevel {pwr} not found in capabilities ({sorted(by_pwr)})"
                    )
                selected.append(by_pwr[pwr])
            return selected

        sorted_asc = sorted(table, key=lambda x: (x.freq_mhz, -x.pwrlevel))
        if not fast or len(sorted_asc) <= 6:
            return sorted_asc if order == "ascending" else list(reversed(sorted_asc))

        gaming = [lvl for lvl in sorted_asc if lvl.freq_mhz >= 480]
        pool = gaming if len(gaming) >= 6 else sorted_asc
        if len(pool) <= 6:
            picked = list(pool)
        else:
            # Anchor lowest gaming freq + top 2 peak freqs, evenly space middle slots by MHz
            n = len(pool)
            chosen_indices = {0, n - 2, n - 1}
            f_low = pool[0].freq_mhz
            f_mid_hi = pool[n - 3].freq_mhz
            for k in (1, 2, 3):
                target_f = f_low + k * (f_mid_hi - f_low) / 3.0
                avail = [i for i in range(1, n - 2) if i not in chosen_indices]
                if avail:
                    best_i = min(avail, key=lambda i: (abs(pool[i].freq_mhz - target_f), -i))
                    chosen_indices.add(best_i)
            picked = [pool[i] for i in sorted(chosen_indices)[:6]]

        return picked if order == "ascending" else list(reversed(picked))

    @staticmethod
    def _detect_bus_min_anomalies(
        levels: list[KonabessLevelResult],
    ) -> list[dict[str, int | float | str]]:
        """Flag low-frequency pwrlevels drawing anomalously high power (>=90% of higher freq)."""
        anomalies: list[dict[str, int | float | str]] = []
        stable_levels = sorted(
            (lvl for lvl in levels if lvl.stability_status == "STABLE" and lvl.avg_power_w > 0),
            key=lambda x: x.freq_mhz,
        )
        for i, low in enumerate(stable_levels):
            flagged = False
            for high in stable_levels[i + 1 :]:
                if high.freq_mhz >= low.freq_mhz * 1.25 and (high.freq_mhz - low.freq_mhz) >= 150:
                    ratio = low.avg_power_w / high.avg_power_w
                    if ratio >= 0.90:
                        low.bus_min_anomaly_warning = True
                        anomalies.append(
                            {
                                "pwrlevel": low.pwrlevel,
                                "freq_mhz": low.freq_mhz,
                                "avg_power_w": round(low.avg_power_w, 3),
                                "compared_pwrlevel": high.pwrlevel,
                                "compared_freq_mhz": high.freq_mhz,
                                "compared_power_w": round(high.avg_power_w, 3),
                                "power_ratio": round(ratio, 3),
                                "reason": (
                                    f"{low.freq_mhz} MHz draws {ratio * 100:.1f}% power of "
                                    f"{high.freq_mhz} MHz; bus_min may be pinned too high in Konabess"
                                ),
                            }
                        )
                        flagged = True
                        break
            if not flagged and low.freq_mhz <= 350 and low.avg_power_w >= 4.5:
                low.bus_min_anomaly_warning = True
                anomalies.append(
                    {
                        "pwrlevel": low.pwrlevel,
                        "freq_mhz": low.freq_mhz,
                        "avg_power_w": round(low.avg_power_w, 3),
                        "reason": (
                            f"Low GPU frequency {low.freq_mhz} MHz draws {low.avg_power_w:.2f}W "
                            "(>= 4.5W threshold); bus_min likely pinned too high"
                        ),
                    }
                )
        return anomalies

    @staticmethod
    def _identify_vf_knees(
        levels: list[KonabessLevelResult],
    ) -> list[dict[str, int | float | str]]:
        """Identify V/F efficiency sweetspots (peak FPS/W and marginal efficiency knee)."""
        stable = sorted(
            (lvl for lvl in levels if lvl.stability_status == "STABLE" and lvl.avg_power_w > 0),
            key=lambda x: x.freq_mhz,
        )
        if not stable:
            return []

        knees: list[dict[str, int | float | str]] = []
        seen_pwrlevels: set[int] = set()

        best_eff = max(stable, key=lambda x: (x.fps_per_watt, x.avg_fps))
        knees.append(
            {
                "pwrlevel": best_eff.pwrlevel,
                "freq_mhz": best_eff.freq_mhz,
                "fps_per_watt": round(best_eff.fps_per_watt, 3),
                "avg_fps": round(best_eff.avg_fps, 2),
                "avg_power_w": round(best_eff.avg_power_w, 3),
                "reason": "Peak FPS/Watt efficiency",
            }
        )
        seen_pwrlevels.add(best_eff.pwrlevel)

        max_fps = max(lvl.avg_fps for lvl in stable)
        for idx, cur in enumerate(stable[:-1]):
            nxt = stable[idx + 1]
            dp = nxt.avg_power_w - cur.avg_power_w
            dfps = nxt.avg_fps - cur.avg_fps
            if (
                cur.pwrlevel not in seen_pwrlevels
                and not cur.bus_min_anomaly_warning
                and cur.avg_fps >= 0.90 * max_fps
                and dp > 0.5
                and (dfps / dp) < 0.5 * cur.fps_per_watt
            ):
                knees.append(
                    {
                        "pwrlevel": cur.pwrlevel,
                        "freq_mhz": cur.freq_mhz,
                        "fps_per_watt": round(cur.fps_per_watt, 3),
                        "avg_fps": round(cur.avg_fps, 2),
                        "avg_power_w": round(cur.avg_power_w, 3),
                        "reason": "Diminishing marginal FPS/W above this V/F knee",
                    }
                )
                seen_pwrlevels.add(cur.pwrlevel)

        knees.sort(key=lambda item: float(item["fps_per_watt"]), reverse=True)
        return knees

    def run_audit(
        self,
        target_package: str,
        step_duration_s: float = 45.0,
        warmup_s: float = 5.0,
        output_dir: Path | None = None,
        stop_on_fault: bool = False,
        order: Literal["ascending", "descending"] = "ascending",
        levels: list[int] | None = None,
        fast: bool = False,
        on_step_complete: Callable[[KonabessLevelResult], None] | None = None,
    ) -> KonabessAuditReport:
        """Sweep selected KGSL pwrlevels, checking Perfetto FPS, power, dT/dt, and dmesg faults."""
        trace_dir = output_dir or Path("runs/konabess_traces")
        trace_dir.mkdir(parents=True, exist_ok=True)

        start_marker = f"K70P_AUDIT_START_{int(time.time())}"
        self.adb.write_kmsg_marker(start_marker)

        levels_sorted = self.select_levels(
            self.caps.gpu.pwrlevel_table,
            order=order,
            levels=levels,
            fast=fast,
        )
        results: list[KonabessLevelResult] = []

        for lvl in levels_sorted:
            self._wait_cooldown(target_package)

            step_marker = f"{start_marker}_PWR_{lvl.pwrlevel}"
            pre_dmesg = ""
            telemetry = self.telemetry_cls(self.adb, self.caps)
            telemetry_started = False
            watchdog_started = False
            step_aborted = False
            step_result: KonabessLevelResult | None = None

            try:
                pre_dmesg = self.adb.get_dmesg_tail(lines=500)
                self.adb.write_kmsg_marker(step_marker)
                self._lock_gpu_pwrlevel(lvl.pwrlevel)

                if self.safety is not None and hasattr(self.safety, "reset_state"):
                    self.safety.reset_state()

                telemetry.start()
                telemetry_started = True

                if (
                    self.safety is not None
                    and hasattr(self.safety, "start_watchdog")
                    and hasattr(telemetry, "get_latest")
                ):
                    self.safety.start_watchdog(
                        stream=telemetry,
                        on_abort=lambda _r: self.adb.cleanup_processes()
                        if hasattr(self.adb, "cleanup_processes")
                        else None,
                    )
                    watchdog_started = True

                trace_path = trace_dir / f"konabess_pwr_{lvl.pwrlevel}.pftrace"
                cfg = PerfettoConfig(
                    duration_ms=int(step_duration_s * 1000),
                    warmup_s=warmup_s,
                    target_package=target_package,
                    target_gpu_mhz=lvl.freq_mhz,
                )
                metrics: PerfettoMetrics = self.perfetto_runner.run_and_analyze(cfg, trace_path)
                samples = telemetry.stop()
                telemetry_started = False

                if self.safety is not None:
                    if hasattr(self.safety, "raise_if_aborted"):
                        self.safety.raise_if_aborted()
                    for sample in samples:
                        self.safety.check_sample(sample)

                post_dmesg = self.adb.get_dmesg_tail(lines=500)
                delta_dmesg = self._extract_dmesg_delta(
                    pre_dmesg, post_dmesg, step_marker, start_marker
                )
                faults = self._scan_gpu_faults(delta_dmesg)

                target = TelemetryTarget(
                    gpu_max_lvl=lvl.pwrlevel,
                    gpu_min_lvl=lvl.pwrlevel,
                    gpu_freq_direction=self.caps.gpu.freq_direction,
                )
                summary = self._summarize_telemetry(samples, target, warmup_s=warmup_s)
                avg_power_w = float(summary.avg_power_w)
                power_median_w = float(summary.power_median_w or avg_power_w)
                power_std_w = float(summary.power_std_w)
                fps_per_watt = (metrics.avg_fps / power_median_w) if power_median_w > 0.0 else 0.0

                actual_mean = metrics.actual_gpu_mean_mhz
                actual_min = metrics.actual_gpu_min_mhz
                adherence = metrics.freq_adherence_pct
                if actual_mean is None or adherence is None:
                    fb_mean, fb_min, fb_adh = compute_gpu_adherence_from_samples(
                        samples, lvl.freq_mhz, warmup_s=warmup_s
                    )
                    if actual_mean is None:
                        actual_mean = fb_mean
                    if actual_min is None:
                        actual_min = fb_min
                    if adherence is None:
                        adherence = fb_adh

                quality_flags = evaluate_data_quality_flags(
                    gpu_busy_mean_pct=summary.gpu_busy_mean_pct,
                    freq_adherence_pct=adherence,
                    daemon_override_pct=float(summary.daemon_override_pct),
                    power_std_w=power_std_w if summary.valid_power_samples >= 2 else None,
                )

                common_fields: dict[str, Any] = {
                    "pwrlevel": lvl.pwrlevel,
                    "freq_mhz": lvl.freq_mhz,
                    "actual_gpu_mean_mhz": actual_mean,
                    "actual_gpu_min_mhz": actual_min,
                    "freq_adherence_pct": adherence,
                    "gpu_busy_mean_pct": summary.gpu_busy_mean_pct,
                    "gpu_bus_mean_mhz": summary.gpu_bus_mean_mhz,
                    "avg_fps": metrics.avg_fps,
                    "low_1pct_fps": metrics.low_1pct_fps,
                    "low_0_1pct_fps": metrics.low_0_1pct_fps,
                    "p99_frame_ms": metrics.p99_frame_ms,
                    "frametime_cv": metrics.frametime_cv,
                    "jank_ratio_pct": metrics.jank_ratio_pct,
                    "avg_power_w": avg_power_w,
                    "power_median_w": power_median_w,
                    "power_std_w": power_std_w,
                    "fps_per_watt": fps_per_watt,
                    "t_batt_start_c": float(summary.t_batt_start_c),
                    "t_batt_peak_c": float(summary.t_batt_peak_c),
                    "t_batt_end_c": float(summary.t_batt_end_c),
                    "t_skin_peak_c": float(summary.t_skin_peak_c),
                    "t_soc_peak_c": float(summary.t_soc_peak_c),
                    "dt_dt_c_per_min": float(summary.dt_batt_dt_c_per_min),
                    "batt_pct_end": summary.batt_pct_end,
                    "batt_voltage_mean_mv": summary.batt_voltage_mean_mv,
                    "cpu_mean_mhz": dict(summary.cpu_mean_mhz),
                    "daemon_override_pct": float(summary.daemon_override_pct),
                    "data_quality_flags": quality_flags,
                }

                if faults:
                    if self.safety is not None:
                        self.safety.emergency_restore(
                            f"GPU fault at pwrlevel {lvl.pwrlevel} ({lvl.freq_mhz} MHz)"
                        )
                    step_result = KonabessLevelResult(
                        **common_fields,
                        stability_status="UNSTABLE_UNDERVOLT",
                        dmesg_faults=faults,
                        invalid_reason="GPU_FAULT_DETECTED",
                    )
                    if stop_on_fault:
                        step_aborted = True
                elif metrics.invalid_reason is not None:
                    step_result = KonabessLevelResult(
                        **common_fields,
                        stability_status="INVALID",
                        dmesg_faults=[],
                        invalid_reason=metrics.invalid_reason,
                    )
                else:
                    step_result = KonabessLevelResult(
                        **common_fields,
                        stability_status="STABLE",
                        dmesg_faults=[],
                        invalid_reason=None,
                    )

            except KeyboardInterrupt:
                if self.safety is not None:
                    self.safety.emergency_restore("KeyboardInterrupt during Konabess audit")
                raise
            except GpuFaultError as exc:
                try:
                    post_dmesg = self.adb.get_dmesg_tail(lines=500)
                except Exception:  # noqa: BLE001
                    post_dmesg = ""
                delta_dmesg = self._extract_dmesg_delta(
                    pre_dmesg, post_dmesg, step_marker, start_marker
                )
                faults = self._scan_gpu_faults(delta_dmesg) or [str(exc)]
                if self.safety is not None:
                    self.safety.emergency_restore(f"GpuFaultError at pwrlevel {lvl.pwrlevel}")
                step_result = KonabessLevelResult(
                    pwrlevel=lvl.pwrlevel,
                    freq_mhz=lvl.freq_mhz,
                    avg_fps=0.0,
                    low_1pct_fps=0.0,
                    low_0_1pct_fps=0.0,
                    p99_frame_ms=0.0,
                    avg_power_w=0.0,
                    fps_per_watt=0.0,
                    dt_dt_c_per_min=0.0,
                    stability_status="UNSTABLE_UNDERVOLT",
                    dmesg_faults=faults,
                    invalid_reason="GPU_FAULT_DETECTED",
                )
                if stop_on_fault:
                    step_aborted = True
            except SafetyAbortError as exc:
                if self.safety is not None:
                    self.safety.emergency_restore(f"SafetyAbortError: {exc}")
                step_result = KonabessLevelResult(
                    pwrlevel=lvl.pwrlevel,
                    freq_mhz=lvl.freq_mhz,
                    avg_fps=0.0,
                    low_1pct_fps=0.0,
                    low_0_1pct_fps=0.0,
                    p99_frame_ms=0.0,
                    avg_power_w=0.0,
                    fps_per_watt=0.0,
                    dt_dt_c_per_min=0.0,
                    stability_status="INVALID",
                    dmesg_faults=[],
                    invalid_reason=f"SAFETY_ABORT: {exc}",
                )
                step_aborted = True
            except Exception as exc:  # noqa: BLE001
                try:
                    post_dmesg = self.adb.get_dmesg_tail(lines=500)
                except Exception:  # noqa: BLE001
                    post_dmesg = ""
                delta_dmesg = self._extract_dmesg_delta(
                    pre_dmesg, post_dmesg, step_marker, start_marker
                )
                faults = self._scan_gpu_faults(delta_dmesg)
                status: Literal["UNSTABLE_UNDERVOLT", "INVALID"] = (
                    "UNSTABLE_UNDERVOLT" if faults else "INVALID"
                )
                if self.safety is not None:
                    self.safety.emergency_restore(
                        f"{'GPU fault' if faults else 'Exception'} at pwrlevel {lvl.pwrlevel}: {exc}"
                    )
                step_result = KonabessLevelResult(
                    pwrlevel=lvl.pwrlevel,
                    freq_mhz=lvl.freq_mhz,
                    avg_fps=0.0,
                    low_1pct_fps=0.0,
                    low_0_1pct_fps=0.0,
                    p99_frame_ms=0.0,
                    avg_power_w=0.0,
                    fps_per_watt=0.0,
                    dt_dt_c_per_min=0.0,
                    stability_status=status,
                    dmesg_faults=faults,
                    invalid_reason="GPU_FAULT_DETECTED" if faults else str(exc),
                )
                if faults and stop_on_fault:
                    step_aborted = True
            finally:
                if watchdog_started and self.safety is not None and hasattr(self.safety, "stop_watchdog"):
                    self.safety.stop_watchdog()
                if telemetry_started:
                    try:
                        telemetry.stop()
                    except Exception:  # noqa: BLE001
                        pass
                self._restore_gpu_baseline()

            if step_result is not None:
                results.append(step_result)
                if on_step_complete is not None:
                    on_step_complete(step_result)

            if step_aborted:
                break

        bus_anomalies = self._detect_bus_min_anomalies(results)
        vf_knees = self._identify_vf_knees(results)

        return KonabessAuditReport(
            audited_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            device_info={
                "model": self.caps.device_model,
                "soc": self.caps.soc,
                "kernel_release": self.caps.kernel_release,
                "android_sdk": self.caps.android_sdk,
                "device_serial": self.caps.device_serial,
            },
            dmesg_start_marker=start_marker,
            levels=results,
            vf_knee_levels=vf_knees,
            bus_min_anomalies=bus_anomalies,
        )
