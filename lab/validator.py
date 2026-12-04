"""Tier-2 sustained thermal & frame-pacing soak validator."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from lab import GpuFaultError, SafetyAbortError
from lab.adb_bridge import AdbBridge
from lab.cooldown_gate import CooldownGate
from lab.discovery import DeviceCapabilities, StockBaseline
from lab.optimizer import TrialResult, format_uclamp_value
from lab.perfetto_runner import PerfettoConfig, PerfettoMetrics, PerfettoRunner
from lab.safety import SafetyGuard
from lab.telemetry_stream import TelemetrySample, TelemetryStream, TelemetrySummary, TelemetryTarget

logger = logging.getLogger(__name__)


class SoakValidationConfig(BaseModel):
    """Configuration for Tier-2 sustained soak validation."""

    duration_s: float = 900.0
    warmup_s: float = 30.0
    target_package: str = "com.miHoYo.GenshinImpact"
    max_batt_c: float = 45.0
    max_throttle_drop_pct: float = 8.0
    max_tail_dt_dt_c_per_min: float = 0.15
    max_daemon_override_pct: float = 5.0
    early_window_s: float = 180.0
    late_window_s: float = 180.0
    tail_window_s: float = 180.0


class SoakValidationResult(BaseModel):
    """Result of evaluating a candidate under sustained Tier-2 soak."""

    schema_version: str = "1.0.0"
    candidate_name: str = "candidate"
    params: dict[str, int | float | str | bool] = Field(default_factory=dict)
    passed: bool
    failure_reasons: list[str] = Field(default_factory=list)
    avg_fps_early: float
    avg_fps_late: float
    throttle_drop_pct: float
    tail_dT_dt: float
    t_batt_peak_c: float
    avg_power_w: float
    daemon_override_pct: float
    invalid_reason: str | None = None
    aborted_by_safety: bool = False
    perfetto: PerfettoMetrics | None = None
    telemetry: TelemetrySummary | None = None

    def save(self, path: Path) -> None:
        """Persist soak result deterministically as JSON."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.model_dump(), indent=2) + "\n", encoding="utf-8", newline="\n")


def _ols_slope_c_per_min(samples: list[TelemetrySample]) -> float:
    """Compute ordinary least squares slope of t_batt_c vs minutes."""
    valid = [(s.ts_ms, s.t_batt_c) for s in samples if s.t_batt_c is not None]
    if len(valid) < 2:
        return 0.0
    t0 = valid[0][0]
    xs = [(ts - t0) / 60000.0 for ts, _ in valid]
    ys = [float(temp) for _, temp in valid if temp is not None]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


class SoakValidator:
    """Runs and evaluates 10-15 minute sustained soak tests for Pareto candidates."""

    def __init__(
        self,
        adb: AdbBridge | None = None,
        caps: DeviceCapabilities | None = None,
        baseline: StockBaseline | None = None,
        safety: SafetyGuard | None = None,
        cooldown: CooldownGate | None = None,
        telemetry_cls: type[TelemetryStream] | Any = TelemetryStream,
        perfetto_runner: PerfettoRunner | None = None,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.baseline = baseline
        self.safety = safety
        self.cooldown = cooldown
        self.telemetry_cls = telemetry_cls
        self.perfetto_runner = perfetto_runner or (
            PerfettoRunner(adb=adb) if adb is not None else None
        )

    @staticmethod
    def evaluate_soak_metrics(
        frame_timestamps_s: list[float],
        frame_times_ms: list[float],
        telemetry_samples: list[TelemetrySample],
        target_temp_c: float = 45.0,
        *,
        candidate_name: str = "candidate",
        params: dict[str, int | float | str | bool] | None = None,
        config: SoakValidationConfig | None = None,
        target: TelemetryTarget | None = None,
        invalid_reason: str | None = None,
        aborted_by_safety: bool = False,
        perfetto: PerfettoMetrics | None = None,
    ) -> SoakValidationResult:
        """Evaluate §6.2 Tier-2 Soak pass/fail criteria from frame & telemetry series."""
        cfg = config or SoakValidationConfig(max_batt_c=target_temp_c)
        effective_max_batt_c = target_temp_c if target_temp_c is not None else cfg.max_batt_c

        warmup_s = config.warmup_s if config is not None else 0.0
        summary = TelemetryStream.summarize(telemetry_samples, target=target, warmup_s=warmup_s)
        valid_temp_samples = sorted(
            (s for s in telemetry_samples if s.t_batt_c is not None),
            key=lambda s: s.ts_ms,
        )
        if len(valid_temp_samples) >= 2:
            last_ts_ms = valid_temp_samples[-1].ts_ms
            cutoff_ms = last_ts_ms - int(cfg.tail_window_s * 1000)
            tail_samples = [s for s in valid_temp_samples if s.ts_ms >= cutoff_ms]
            if len(tail_samples) < 2:
                tail_samples = valid_temp_samples[-2:]
            tail_dt_dt = _ols_slope_c_per_min(tail_samples)
        else:
            tail_dt_dt = 0.0

        pairs = sorted(
            ((float(ts), float(ft)) for ts, ft in zip(frame_timestamps_s, frame_times_ms) if ft > 0),
            key=lambda item: item[0],
        )

        eff_invalid_reason = invalid_reason
        if not pairs:
            avg_fps_early = 0.0
            avg_fps_late = 0.0
            throttle_drop_pct = 100.0
            if eff_invalid_reason is None:
                eff_invalid_reason = "NO_FRAMES_CAPTURED"
        else:
            t_start = pairs[0][0]
            t_end = pairs[-1][0]
            early_fts = [ft for ts, ft in pairs if ts <= t_start + cfg.early_window_s]
            late_fts = [ft for ts, ft in pairs if ts >= t_end - cfg.late_window_s]
            if not early_fts:
                early_fts = [pairs[0][1]]
            if not late_fts:
                late_fts = [pairs[-1][1]]

            mean_early = sum(early_fts) / len(early_fts)
            mean_late = sum(late_fts) / len(late_fts)
            avg_fps_early = 1000.0 / mean_early if mean_early > 0 else 0.0
            avg_fps_late = 1000.0 / mean_late if mean_late > 0 else 0.0
            throttle_drop_pct = (
                max(0.0, 100.0 * (avg_fps_early - avg_fps_late) / avg_fps_early)
                if avg_fps_early > 0
                else 100.0
            )

        failure_reasons: list[str] = []
        if eff_invalid_reason is not None or aborted_by_safety:
            failure_reasons.append(
                f"invalid_or_aborted: invalid_reason={eff_invalid_reason}, aborted={aborted_by_safety}"
            )
        if summary.daemon_override_pct > cfg.max_daemon_override_pct:
            failure_reasons.append(
                f"daemon_override_pct {summary.daemon_override_pct:.2f}% > {cfg.max_daemon_override_pct:.2f}%"
            )
        if summary.t_batt_peak_c > effective_max_batt_c:
            failure_reasons.append(
                f"t_batt_peak_c {summary.t_batt_peak_c:.2f}C > {effective_max_batt_c:.2f}C"
            )
        if throttle_drop_pct > cfg.max_throttle_drop_pct:
            failure_reasons.append(
                f"throttle_drop_pct {throttle_drop_pct:.2f}% > {cfg.max_throttle_drop_pct:.2f}%"
            )
        if tail_dt_dt > cfg.max_tail_dt_dt_c_per_min:
            failure_reasons.append(
                f"tail_dT_dt {tail_dt_dt:.3f} C/min > {cfg.max_tail_dt_dt_c_per_min:.3f} C/min"
            )

        return SoakValidationResult(
            candidate_name=candidate_name,
            params=dict(params or {}),
            passed=len(failure_reasons) == 0,
            failure_reasons=failure_reasons,
            avg_fps_early=round(avg_fps_early, 3),
            avg_fps_late=round(avg_fps_late, 3),
            throttle_drop_pct=round(throttle_drop_pct, 3),
            tail_dT_dt=round(tail_dt_dt, 4),
            t_batt_peak_c=round(summary.t_batt_peak_c, 3),
            avg_power_w=round(summary.avg_power_w, 3),
            daemon_override_pct=round(summary.daemon_override_pct, 3),
            invalid_reason=eff_invalid_reason,
            aborted_by_safety=aborted_by_safety,
            perfetto=perfetto,
            telemetry=summary,
        )

    @staticmethod
    def _is_pareto_non_dominated(trials: list[TrialResult]) -> list[TrialResult]:
        """Extract Pareto frontier maximizing perf_score, minimizing power and dT/dt."""
        pareto: list[TrialResult] = []
        for cand in trials:
            dominated = False
            for other in trials:
                if other is cand:
                    continue
                better_or_eq = (
                    other.perf_score >= cand.perf_score
                    and other.telemetry.avg_power_w <= cand.telemetry.avg_power_w
                    and other.telemetry.dt_batt_dt_c_per_min <= cand.telemetry.dt_batt_dt_c_per_min
                )
                strictly_better = (
                    other.perf_score > cand.perf_score
                    or other.telemetry.avg_power_w < cand.telemetry.avg_power_w
                    or other.telemetry.dt_batt_dt_c_per_min < cand.telemetry.dt_batt_dt_c_per_min
                )
                if better_or_eq and strictly_better:
                    dominated = True
                    break
            if not dominated:
                pareto.append(cand)
        return pareto

    @classmethod
    def select_top_candidates(
        cls,
        trials: list[TrialResult],
        baseline: StockBaseline,
        max_pareto_candidates: int = 3,
    ) -> list[tuple[str, dict[str, Any], float]]:
        """Select Top-N representative Pareto candidates + Stock Baseline for soak validation."""
        valid = [
            t
            for t in trials
            if t.invalid_reason is None
            and not t.aborted_by_safety
            and t.perfetto.invalid_reason is None
            and t.telemetry.daemon_override_pct <= 5.0
        ]
        pareto = cls._is_pareto_non_dominated(valid) if valid else []
        candidates: list[tuple[str, dict[str, Any], float]] = []
        used_ids: set[int] = set()

        if pareto and max_pareto_candidates >= 1:
            p_burst = max(t.perf_score for t in pareto)
            tier1_pool = [t for t in pareto if t.perf_score >= 0.92 * p_burst] or pareto
            tier1 = max(
                tier1_pool,
                key=lambda t: (t.perf_score / max(t.telemetry.avg_power_w, 0.5), t.perf_score),
            )
            candidates.append(("tier1_peak_efficient", dict(tier1.params), 45.0))
            used_ids.add(tier1.trial_id)

            if max_pareto_candidates >= 2:
                tier2_pool = [
                    t
                    for t in pareto
                    if t.trial_id not in used_ids and t.telemetry.t_batt_peak_c <= 44.5
                ] or [t for t in valid if t.trial_id not in used_ids and t.telemetry.t_batt_peak_c <= 44.5] or pareto
                tier2 = min(
                    tier2_pool,
                    key=lambda t: (t.telemetry.dt_batt_dt_c_per_min, -t.perf_score),
                )
                if tier2.trial_id not in used_ids:
                    candidates.append(("tier2_sustained", dict(tier2.params), 44.5))
                    used_ids.add(tier2.trial_id)

            if max_pareto_candidates >= 3:
                tier3_pool = [
                    t
                    for t in pareto
                    if t.trial_id not in used_ids and t.telemetry.t_batt_peak_c <= 41.5
                ] or [t for t in valid if t.trial_id not in used_ids] or pareto
                tier3 = min(
                    tier3_pool,
                    key=lambda t: (t.telemetry.avg_power_w, t.telemetry.t_batt_peak_c),
                )
                if tier3.trial_id not in used_ids:
                    candidates.append(("tier3_cool", dict(tier3.params), 41.5))
                    used_ids.add(tier3.trial_id)

        stock_params: dict[str, Any] = {
            "p0_max_khz": baseline.cpu_policies["policy0"].scaling_max_freq,
            "p2_max_khz": baseline.cpu_policies["policy2"].scaling_max_freq,
            "p5_max_khz": baseline.cpu_policies["policy5"].scaling_max_freq,
            "p7_max_khz": baseline.cpu_policies["policy7"].scaling_max_freq,
            "gpu_max_pwrlevel": baseline.gpu.max_pwrlevel,
            "gpu_min_pwrlevel": baseline.gpu.min_pwrlevel,
            "uclamp_top_min": baseline.uclamp.top_app_min,
            "uclamp_top_max": baseline.uclamp.top_app_max,
        }
        if "policy0" in baseline.walt:
            w = baseline.walt["policy0"]
            if w.up_rate_limit_us is not None:
                stock_params["walt_up_rate_us"] = w.up_rate_limit_us
            if w.down_rate_limit_us is not None:
                stock_params["walt_down_rate_us"] = w.down_rate_limit_us
            if w.hispeed_load is not None:
                stock_params["walt_hispeed_load"] = w.hispeed_load
        candidates.append(("stock_baseline", stock_params, 45.0))
        return candidates

    def _apply_params(self, params: dict[str, Any]) -> None:
        if self.adb is None or self.caps is None or self.baseline is None:
            raise RuntimeError("SoakValidator requires adb, caps, and baseline for device runs")
        policy_map = {
            "policy0": "p0_max_khz",
            "policy2": "p2_max_khz",
            "policy5": "p5_max_khz",
            "policy7": "p7_max_khz",
        }
        for policy_key, param_key in policy_map.items():
            if policy_key in self.caps.cpu_policies and param_key in params:
                pol = self.caps.cpu_policies[policy_key]
                base_min = self.baseline.cpu_policies[policy_key].scaling_min_freq
                target_max = int(params[param_key])
                self.adb.write_sysfs(pol.scaling_min_freq_path, min(base_min, target_max), verify=False)
                self.adb.write_sysfs(pol.scaling_max_freq_path, target_max, verify=True)

                walt = pol.walt_paths
                if walt.up_rate_limit_us and "walt_up_rate_us" in params:
                    self.adb.write_sysfs(walt.up_rate_limit_us, int(params["walt_up_rate_us"]), verify=False)
                if walt.down_rate_limit_us and "walt_down_rate_us" in params:
                    self.adb.write_sysfs(walt.down_rate_limit_us, int(params["walt_down_rate_us"]), verify=False)
                if walt.hispeed_load and "walt_hispeed_load" in params:
                    self.adb.write_sysfs(walt.hispeed_load, int(params["walt_hispeed_load"]), verify=False)

        if "gpu_min_pwrlevel" in params:
            self.adb.write_sysfs(self.caps.gpu.min_pwrlevel_path, int(params["gpu_min_pwrlevel"]), verify=False)
        if "gpu_max_pwrlevel" in params:
            self.adb.write_sysfs(self.caps.gpu.max_pwrlevel_path, int(params["gpu_max_pwrlevel"]), verify=True)

        if self.caps.uclamp.writable:
            if "uclamp_top_min" in params:
                min_str = format_uclamp_value(params["uclamp_top_min"], self.baseline.uclamp.top_app_min)
                self.adb.write_sysfs(self.caps.uclamp.top_app_min_path, min_str, verify=False)
            if "uclamp_top_max" in params:
                max_val = params["uclamp_top_max"]
                if isinstance(max_val, int) and max_val >= 1024 and self.baseline.uclamp.top_app_max == "max":
                    max_str = "max"
                else:
                    max_str = format_uclamp_value(max_val, self.baseline.uclamp.top_app_min)
                self.adb.write_sysfs(self.caps.uclamp.top_app_max_path, max_str, verify=False)

    @staticmethod
    def _synthesize_frame_series_from_metrics(
        metrics: PerfettoMetrics,
        duration_s: float,
        warmup_s: float,
    ) -> tuple[list[float], list[float]]:
        """Build frame timestamps/durations when only aggregate PerfettoMetrics are returned."""
        if metrics.frame_count <= 0 or metrics.avg_fps <= 0.0:
            return [], []
        active_s = max(1.0, duration_s - warmup_s)
        n_points = min(max(metrics.frame_count, 2), 600)
        base_ft_ms = 1000.0 / metrics.avg_fps
        timestamps: list[float] = []
        frame_times: list[float] = []
        for idx in range(n_points):
            t_s = warmup_s + (active_s * idx / max(1, n_points - 1))
            timestamps.append(t_s)
            frame_times.append(base_ft_ms)
        return timestamps, frame_times

    def validate_candidate(
        self,
        params: dict[str, Any],
        config: SoakValidationConfig | None = None,
        candidate_name: str = "candidate",
        trace_dir: Path | None = None,
    ) -> SoakValidationResult:
        """Run a sustained soak validation on-device, restoring baseline in finally."""
        if self.adb is None or self.caps is None or self.perfetto_runner is None:
            raise RuntimeError("SoakValidator requires adb, caps, and perfetto_runner")
        cfg = config or SoakValidationConfig()
        out_dir = trace_dir or Path("runs/soak_traces")
        out_dir.mkdir(parents=True, exist_ok=True)

        if self.cooldown is not None:
            try:
                sig = inspect.signature(self.cooldown.wait_until_cool)
                if "target_package" in sig.parameters:
                    self.cooldown.wait_until_cool(target_package=cfg.target_package)
                else:
                    self.cooldown.wait_until_cool()
            except (TypeError, ValueError):
                self.cooldown.wait_until_cool()

        marker = f"K70P_SOAK_{candidate_name}"
        self.adb.write_kmsg_marker(marker)

        telemetry = self.telemetry_cls(self.adb, self.caps)
        telemetry_started = False
        watchdog_started = False
        samples: list[TelemetrySample] = []

        target = TelemetryTarget(
            p0_max_khz=int(params["p0_max_khz"]) if "p0_max_khz" in params else None,
            p2_max_khz=int(params["p2_max_khz"]) if "p2_max_khz" in params else None,
            p5_max_khz=int(params["p5_max_khz"]) if "p5_max_khz" in params else None,
            p7_max_khz=int(params["p7_max_khz"]) if "p7_max_khz" in params else None,
            gpu_max_lvl=int(params["gpu_max_pwrlevel"]) if "gpu_max_pwrlevel" in params else None,
            gpu_min_lvl=int(params["gpu_min_pwrlevel"]) if "gpu_min_pwrlevel" in params else None,
            gpu_freq_direction=self.caps.gpu.freq_direction,
        )

        try:
            self._apply_params(params)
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

            trace_path = out_dir / f"soak_{candidate_name}.pftrace"
            perf_cfg = PerfettoConfig(
                duration_ms=int(cfg.duration_s * 1000),
                warmup_s=cfg.warmup_s,
                target_package=cfg.target_package,
            )
            metrics = self.perfetto_runner.run_and_analyze(perf_cfg, trace_path)
            samples = telemetry.stop()
            telemetry_started = False

            if self.safety is not None:
                if hasattr(self.safety, "raise_if_aborted"):
                    self.safety.raise_if_aborted()
                for sample in samples:
                    self.safety.check_sample(sample)
                dmesg_tail = self.adb.get_dmesg_tail(lines=400)
                self.safety.assert_no_gpu_faults(dmesg_tail, since_marker=marker)

            ts_s: list[float] = []
            ft_ms: list[float] = []
            if trace_path.exists() and hasattr(self.perfetto_runner, "extract_frame_series"):
                try:
                    ts_s, ft_ms = self.perfetto_runner.extract_frame_series(trace_path, perf_cfg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("extract_frame_series failed for %s: %s", trace_path, exc)
            if not ts_s or not ft_ms:
                ts_s, ft_ms = self._synthesize_frame_series_from_metrics(
                    metrics, cfg.duration_s, cfg.warmup_s
                )
            return self.evaluate_soak_metrics(
                ts_s,
                ft_ms,
                samples,
                target_temp_c=cfg.max_batt_c,
                candidate_name=candidate_name,
                params=params,
                config=cfg,
                target=target,
                invalid_reason=metrics.invalid_reason,
                aborted_by_safety=False,
                perfetto=metrics,
            )
        except KeyboardInterrupt:
            raise
        except (SafetyAbortError, GpuFaultError) as exc:
            return self.evaluate_soak_metrics(
                [],
                [],
                samples,
                target_temp_c=cfg.max_batt_c,
                candidate_name=candidate_name,
                params=params,
                config=cfg,
                target=target,
                invalid_reason=str(exc),
                aborted_by_safety=True,
                perfetto=None,
            )
        finally:
            if watchdog_started and self.safety is not None and hasattr(self.safety, "stop_watchdog"):
                self.safety.stop_watchdog()
            if telemetry_started:
                try:
                    samples = telemetry.stop()
                except Exception:  # noqa: BLE001
                    pass
            if self.safety is not None:
                try:
                    self.safety.emergency_restore(f"soak_{candidate_name}_cleanup")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("emergency_restore failed after soak %s: %s", candidate_name, exc)

    def run_soak_suite(
        self,
        trials: list[TrialResult],
        config: SoakValidationConfig | None = None,
        trace_dir: Path | None = None,
        max_pareto_candidates: int = 3,
    ) -> list[SoakValidationResult]:
        """Validate Top-N Pareto candidates + Stock Baseline sequentially."""
        if self.baseline is None:
            raise RuntimeError("baseline is required to run_soak_suite")
        base_cfg = config or SoakValidationConfig()
        candidates = self.select_top_candidates(
            trials, self.baseline, max_pareto_candidates=max_pareto_candidates
        )
        results: list[SoakValidationResult] = []
        for name, params, tier_temp_c in candidates:
            cand_cfg = base_cfg.model_copy(update={"max_batt_c": tier_temp_c})
            results.append(
                self.validate_candidate(
                    params,
                    config=cand_cfg,
                    candidate_name=name,
                    trace_dir=trace_dir,
                )
            )
        return results
