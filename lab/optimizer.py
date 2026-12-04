"""Optuna multi-objective optimizer (NSGA-II / MOTPE) for SM8650 thermal-FPS tuning."""

from __future__ import annotations

import inspect
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Literal

import optuna
from pydantic import BaseModel, Field

from lab import GpuFaultError, SafetyAbortError
from lab.adb_bridge import AdbBridge
from lab.cooldown_gate import CooldownGate
from lab.discovery import DeviceCapabilities, StockBaseline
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


class TrialResult(BaseModel):
    """Schema-versioned output for a single Optuna tuning trial."""

    schema_version: str = "1.0.0"
    trial_id: int
    params: dict[str, int | float | str | bool]
    perfetto: PerfettoMetrics
    telemetry: TelemetrySummary
    perf_score: float
    invalid_reason: str | None = None
    aborted_by_safety: bool = False

    def save(self, path: Path) -> None:
        """Persist trial result as deterministic pretty-printed JSON."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.model_dump(), indent=2) + "\n", encoding="utf-8", newline="\n")


class OptimizationConfig(BaseModel):
    """Configuration for MultiObjectiveOptimizer."""

    study_name: str = "k70p_express"
    storage_path: Path = Path("runs/k70p_express.db")
    sampler: Literal["nsga2", "tpe"] = "nsga2"
    n_trials: int = 30
    resume: bool = True
    target_package: str = "com.miHoYo.GenshinImpact"
    duration_s: float = 30.0
    warmup_s: float = 5.0
    fps_target: float = 60.0
    target_temp_c: float = 44.5
    seed: int = 42
    core_knobs_only: bool = False
    unsafe_gpu_levels: list[int] = Field(default_factory=list)


def format_uclamp_value(value: int | float | str, baseline_sample: str) -> str:
    """Format uclamp value to match kernel cgroup representation (percentage vs 0..1024)."""
    if isinstance(value, str):
        return value
    num = float(value)
    if "." in baseline_sample:
        pct = max(0.0, min(100.0, (num / 1024.0) * 100.0))
        return f"{pct:.2f}"
    return str(int(round(max(0.0, min(1024.0, num)))))


def _zero_perfetto(reason: str) -> PerfettoMetrics:
    return PerfettoMetrics(
        frame_count=0,
        avg_fps=0.0,
        low_1pct_fps=0.0,
        low_0_1pct_fps=0.0,
        p99_frame_ms=0.0,
        jank_ratio_pct=0.0,
        frametime_cv=0.0,
        invalid_reason=reason,
    )


def _zero_telemetry() -> TelemetrySummary:
    return TelemetrySummary(
        sample_count=0,
        valid_power_samples=0,
        na_count=0,
        duration_s=0.0,
        t_batt_start_c=0.0,
        t_batt_peak_c=0.0,
        t_skin_peak_c=0.0,
        t_soc_peak_c=0.0,
        dt_batt_dt_c_per_min=0.0,
        avg_power_w=0.0,
        daemon_override_pct=0.0,
    )


class MultiObjectiveOptimizer:
    """Optimizes FPS stability, power draw, and thermal slope via Optuna NSGA-II/MOTPE."""

    def __init__(
        self,
        adb: AdbBridge,
        caps: DeviceCapabilities,
        baseline: StockBaseline,
        safety: SafetyGuard,
        cooldown: CooldownGate,
        telemetry_cls: type[TelemetryStream] | Any = TelemetryStream,
        perfetto_runner: PerfettoRunner | None = None,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.baseline = baseline
        self.safety = safety
        self.cooldown = cooldown
        self.telemetry_cls = telemetry_cls
        self.perfetto_runner = perfetto_runner or PerfettoRunner(adb=adb)

    @staticmethod
    def compute_perf_score(perfetto: PerfettoMetrics, fps_target: float = 60.0) -> float:
        """Compute normalized PerfScore per ARCHITECTURE.md §6.1."""
        if fps_target <= 0:
            raise ValueError("fps_target must be positive")
        avg_norm = min(perfetto.avg_fps / fps_target, 1.05)
        low1_norm = min(perfetto.low_1pct_fps / fps_target, 1.05)
        low0_1_norm = min(perfetto.low_0_1pct_fps / fps_target, 1.05)
        return 0.45 * avg_norm + 0.35 * low1_norm + 0.20 * low0_1_norm

    @classmethod
    def compute_objectives(
        cls,
        result: TrialResult,
        fps_target: float = 60.0,
        target_temp_c: float = 44.5,
    ) -> tuple[float, float, float]:
        """Compute (PerfScore_obj, Power_obj, dT_batt_dt_obj) with §6.1 penalties."""
        if (
            result.invalid_reason is not None
            or result.perfetto.invalid_reason is not None
            or result.aborted_by_safety
        ):
            return 0.0, 99.0, 99.0

        perf_obj = cls.compute_perf_score(result.perfetto, fps_target=fps_target)
        power_obj = float(result.telemetry.avg_power_w)
        dt_obj = float(result.telemetry.dt_batt_dt_c_per_min)

        if result.telemetry.daemon_override_pct > 5.0:
            delta_ovr = result.telemetry.daemon_override_pct - 5.0
            perf_obj *= max(0.1, 1.0 - delta_ovr / 50.0)
            power_obj += 0.25 * delta_ovr
            dt_obj += 0.15 * delta_ovr

        if result.telemetry.t_batt_peak_c > target_temp_c:
            delta_t = result.telemetry.t_batt_peak_c - target_temp_c
            perf_obj *= max(0.2, 1.0 - 0.15 * delta_t)
            power_obj += 1.0 * delta_t
            dt_obj += 2.0 * delta_t

        return perf_obj, power_obj, dt_obj

    def _suggest_params(
        self,
        trial: optuna.Trial,
        unsafe_gpu_levels: set[int] | None = None,
        core_knobs_only: bool = False,
    ) -> dict[str, int | float | str | bool]:
        """Build dynamic Optuna search space from DeviceCapabilities."""
        p0_freqs = self.caps.cpu_policies["policy0"].scaling_available_frequencies
        p2_freqs = self.caps.cpu_policies["policy2"].scaling_available_frequencies
        p5_freqs = self.caps.cpu_policies["policy5"].scaling_available_frequencies
        p7_freqs = self.caps.cpu_policies["policy7"].scaling_available_frequencies

        all_gpu_levels = sorted(lvl.pwrlevel for lvl in self.caps.gpu.pwrlevel_table)
        unsafe = unsafe_gpu_levels or set()
        safe_gpu_levels = [lvl for lvl in all_gpu_levels if lvl not in unsafe] or all_gpu_levels

        if self.caps.gpu.freq_direction == "descending_pwrlevel":
            gpu_min_pwrlevel = max(all_gpu_levels)
        else:
            gpu_min_pwrlevel = min(all_gpu_levels)

        if core_knobs_only:
            base_walt = self.baseline.walt.get("policy0")
            params = {
                "p0_max_khz": int(self.baseline.cpu_policies["policy0"].scaling_max_freq),
                "p2_max_khz": int(trial.suggest_categorical("p2_max_khz", p2_freqs)),
                "p5_max_khz": int(trial.suggest_categorical("p5_max_khz", p5_freqs)),
                "p7_max_khz": int(trial.suggest_categorical("p7_max_khz", p7_freqs)),
                "gpu_max_pwrlevel": int(trial.suggest_categorical("gpu_max_pwrlevel", safe_gpu_levels)),
                "gpu_min_pwrlevel": int(gpu_min_pwrlevel),
                "uclamp_top_min": int(
                    trial.suggest_categorical("uclamp_top_min", [0, 128, 256, 384, 512])
                ),
                "uclamp_top_max": int(1024),
                "walt_up_rate_us": int(
                    base_walt.up_rate_limit_us if base_walt and base_walt.up_rate_limit_us is not None else 1000
                ),
                "walt_down_rate_us": int(
                    base_walt.down_rate_limit_us if base_walt and base_walt.down_rate_limit_us is not None else 2000
                ),
                "walt_hispeed_load": int(
                    base_walt.hispeed_load if base_walt and base_walt.hispeed_load is not None else 85
                ),
            }
            return params

        params: dict[str, int | float | str | bool] = {
            "p0_max_khz": int(trial.suggest_categorical("p0_max_khz", p0_freqs)),
            "p2_max_khz": int(trial.suggest_categorical("p2_max_khz", p2_freqs)),
            "p5_max_khz": int(trial.suggest_categorical("p5_max_khz", p5_freqs)),
            "p7_max_khz": int(trial.suggest_categorical("p7_max_khz", p7_freqs)),
            "gpu_max_pwrlevel": int(trial.suggest_categorical("gpu_max_pwrlevel", safe_gpu_levels)),
            "gpu_min_pwrlevel": int(gpu_min_pwrlevel),
            "uclamp_top_min": int(
                trial.suggest_categorical("uclamp_top_min", [0, 128, 256, 384, 512])
            ),
            "uclamp_top_max": int(trial.suggest_categorical("uclamp_top_max", [768, 1024])),
            "walt_up_rate_us": int(
                trial.suggest_categorical("walt_up_rate_us", [500, 1000, 2000, 4000])
            ),
            "walt_down_rate_us": int(
                trial.suggest_categorical("walt_down_rate_us", [500, 1000, 2000, 4000, 8000])
            ),
            "walt_hispeed_load": int(
                trial.suggest_categorical("walt_hispeed_load", [75, 80, 85, 90, 95])
            ),
        }
        return params

    def _apply_params(self, params: dict[str, Any]) -> None:
        """Apply trial CPU/GPU/WALT/uclamp parameters to device sysfs."""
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
                    self.adb.write_sysfs(
                        walt.up_rate_limit_us, int(params["walt_up_rate_us"]), verify=False
                    )
                if walt.down_rate_limit_us and "walt_down_rate_us" in params:
                    self.adb.write_sysfs(
                        walt.down_rate_limit_us, int(params["walt_down_rate_us"]), verify=False
                    )
                if walt.hispeed_load and "walt_hispeed_load" in params:
                    self.adb.write_sysfs(
                        walt.hispeed_load, int(params["walt_hispeed_load"]), verify=False
                    )

        if "gpu_min_pwrlevel" in params:
            self.adb.write_sysfs(
                self.caps.gpu.min_pwrlevel_path, int(params["gpu_min_pwrlevel"]), verify=False
            )
        if "gpu_max_pwrlevel" in params:
            self.adb.write_sysfs(
                self.caps.gpu.max_pwrlevel_path, int(params["gpu_max_pwrlevel"]), verify=True
            )

        if self.caps.uclamp.writable:
            if "uclamp_top_min" in params:
                min_str = format_uclamp_value(
                    params["uclamp_top_min"], self.baseline.uclamp.top_app_min
                )
                self.adb.write_sysfs(self.caps.uclamp.top_app_min_path, min_str, verify=False)
            if "uclamp_top_max" in params:
                max_val = params["uclamp_top_max"]
                if (
                    isinstance(max_val, int)
                    and max_val >= 1024
                    and self.baseline.uclamp.top_app_max == "max"
                ):
                    max_str = "max"
                else:
                    max_str = format_uclamp_value(max_val, self.baseline.uclamp.top_app_min)
                self.adb.write_sysfs(self.caps.uclamp.top_app_max_path, max_str, verify=False)

    def _restore_baseline(self, reason: str) -> None:
        """Restore all sysfs knobs to stock baseline."""
        try:
            self.safety.emergency_restore(reason)
        except Exception as exc:  # noqa: BLE001
            logger.warning("emergency_restore raised during cleanup (%s): %s", reason, exc)

    def _summarize_telemetry(
        self,
        samples: list[Any],
        target: TelemetryTarget,
        warmup_s: float = 0.0,
    ) -> TelemetrySummary:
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

    def evaluate_trial(
        self,
        trial_id: int,
        params: dict[str, int | float | str | bool],
        config: OptimizationConfig | None = None,
        trace_dir: Path | None = None,
    ) -> TrialResult:
        """Apply params, measure Perfetto + Telemetry under safety guard, and restore baseline."""
        cfg = config or OptimizationConfig()
        out_dir = trace_dir or (cfg.storage_path.parent / f"{cfg.study_name}_traces")
        out_dir.mkdir(parents=True, exist_ok=True)

        self._wait_cooldown(cfg.target_package)

        marker = f"K70P_TRIAL_{trial_id}"
        self.adb.write_kmsg_marker(marker)

        telemetry = self.telemetry_cls(self.adb, self.caps)
        telemetry_started = False
        watchdog_started = False
        try:
            self._apply_params(params)
            if hasattr(self.safety, "reset_state"):
                self.safety.reset_state()
            telemetry.start()
            telemetry_started = True

            if hasattr(self.safety, "start_watchdog") and hasattr(telemetry, "get_latest"):
                self.safety.start_watchdog(
                    stream=telemetry,
                    on_abort=lambda _r: self.adb.cleanup_processes()
                    if hasattr(self.adb, "cleanup_processes")
                    else None,
                )
                watchdog_started = True

            trace_path = out_dir / f"trial_{trial_id}.pftrace"
            gpu_target_mhz: int | None = None
            if "gpu_max_pwrlevel" in params:
                pwr_lvl = int(params["gpu_max_pwrlevel"])
                gpu_target_mhz = next(
                    (g.freq_mhz for g in self.caps.gpu.pwrlevel_table if g.pwrlevel == pwr_lvl),
                    None,
                )
            perf_cfg = PerfettoConfig(
                duration_ms=int(cfg.duration_s * 1000),
                warmup_s=cfg.warmup_s,
                target_package=cfg.target_package,
                target_gpu_mhz=gpu_target_mhz,
            )
            perfetto = self.perfetto_runner.run_and_analyze(perf_cfg, trace_path)
            samples = telemetry.stop()
            telemetry_started = False

            if hasattr(self.safety, "raise_if_aborted"):
                self.safety.raise_if_aborted()

            for sample in samples:
                self.safety.check_sample(sample)

            dmesg_tail = self.adb.get_dmesg_tail(lines=300)
            self.safety.assert_no_gpu_faults(dmesg_tail, since_marker=marker)

            target = TelemetryTarget(
                p0_max_khz=int(params["p0_max_khz"]) if "p0_max_khz" in params else None,
                p2_max_khz=int(params["p2_max_khz"]) if "p2_max_khz" in params else None,
                p5_max_khz=int(params["p5_max_khz"]) if "p5_max_khz" in params else None,
                p7_max_khz=int(params["p7_max_khz"]) if "p7_max_khz" in params else None,
                gpu_max_lvl=int(params["gpu_max_pwrlevel"]) if "gpu_max_pwrlevel" in params else None,
                gpu_min_lvl=int(params["gpu_min_pwrlevel"]) if "gpu_min_pwrlevel" in params else None,
                gpu_freq_direction=self.caps.gpu.freq_direction,
            )
            summary = self._summarize_telemetry(samples, target, warmup_s=cfg.warmup_s)
            if perfetto.actual_gpu_mean_mhz is None or perfetto.freq_adherence_pct is None:
                fb_mean, fb_min, fb_adh = compute_gpu_adherence_from_samples(
                    samples, gpu_target_mhz, warmup_s=cfg.warmup_s
                )
                if perfetto.actual_gpu_mean_mhz is None:
                    perfetto.actual_gpu_mean_mhz = fb_mean
                if perfetto.actual_gpu_min_mhz is None:
                    perfetto.actual_gpu_min_mhz = fb_min
                if perfetto.freq_adherence_pct is None:
                    perfetto.freq_adherence_pct = fb_adh

            perfetto.data_quality_flags = evaluate_data_quality_flags(
                gpu_busy_mean_pct=summary.gpu_busy_mean_pct,
                freq_adherence_pct=perfetto.freq_adherence_pct,
                daemon_override_pct=float(summary.daemon_override_pct),
                power_std_w=summary.power_std_w if summary.valid_power_samples >= 2 else None,
            )
            perf_score = (
                self.compute_perf_score(perfetto, fps_target=cfg.fps_target)
                if perfetto.invalid_reason is None
                else 0.0
            )
            return TrialResult(
                trial_id=trial_id,
                params=params,
                perfetto=perfetto,
                telemetry=summary,
                perf_score=perf_score,
                invalid_reason=perfetto.invalid_reason,
                aborted_by_safety=False,
            )
        except KeyboardInterrupt:
            raise
        except (SafetyAbortError, GpuFaultError) as exc:
            return TrialResult(
                trial_id=trial_id,
                params=params,
                perfetto=_zero_perfetto(str(exc)),
                telemetry=_zero_telemetry(),
                perf_score=0.0,
                invalid_reason=str(exc),
                aborted_by_safety=True,
            )
        except Exception as exc:  # noqa: BLE001
            return TrialResult(
                trial_id=trial_id,
                params=params,
                perfetto=_zero_perfetto(str(exc)),
                telemetry=_zero_telemetry(),
                perf_score=0.0,
                invalid_reason=str(exc),
                aborted_by_safety=False,
            )
        finally:
            if watchdog_started and hasattr(self.safety, "stop_watchdog"):
                self.safety.stop_watchdog()
            if telemetry_started:
                try:
                    telemetry.stop()
                except Exception:  # noqa: BLE001
                    pass
            self._restore_baseline(f"trial_{trial_id}_cleanup")

    def optimize(
        self,
        n_trials: int | None = None,
        config: OptimizationConfig | None = None,
        on_trial_complete: Callable[[TrialResult], None] | None = None,
    ) -> list[TrialResult]:
        """Run or resume an Optuna multi-objective study and return all TrialResults."""
        cfg = config or OptimizationConfig(n_trials=n_trials or 30)
        effective_trials = n_trials if n_trials is not None else cfg.n_trials

        cfg.storage_path.parent.mkdir(parents=True, exist_ok=True)
        storage_url = f"sqlite:///{cfg.storage_path.resolve().as_posix()}"

        if cfg.sampler == "tpe":
            sampler: optuna.samplers.BaseSampler = optuna.samplers.TPESampler(seed=cfg.seed)
        else:
            sampler = optuna.samplers.NSGAIISampler(seed=cfg.seed)

        study = optuna.create_study(
            study_name=cfg.study_name,
            storage=storage_url,
            directions=["maximize", "minimize", "minimize"],
            sampler=sampler,
            load_if_exists=cfg.resume,
        )

        trials_dir = cfg.storage_path.parent / f"{cfg.study_name}_trials"
        trials_dir.mkdir(parents=True, exist_ok=True)
        unsafe_gpu = set(cfg.unsafe_gpu_levels)

        def _objective(trial: optuna.Trial) -> tuple[float, float, float]:
            params = self._suggest_params(
                trial,
                unsafe_gpu_levels=unsafe_gpu,
                core_knobs_only=cfg.core_knobs_only,
            )
            result = self.evaluate_trial(trial.number, params, config=cfg)
            trial.set_user_attr("trial_result_json", result.model_dump_json())
            result.save(trials_dir / f"trial_{trial.number}.json")
            if on_trial_complete is not None:
                on_trial_complete(result)
            return self.compute_objectives(
                result,
                fps_target=cfg.fps_target,
                target_temp_c=cfg.target_temp_c,
            )

        study.optimize(_objective, n_trials=effective_trials)

        results: list[TrialResult] = []
        for tr in study.trials:
            raw = tr.user_attrs.get("trial_result_json")
            if raw:
                results.append(TrialResult.model_validate_json(raw))
        return results

    @staticmethod
    def load_study_results(storage_path: Path, study_name: str) -> list[TrialResult]:
        """Load all TrialResults recorded in an Optuna SQLite study."""
        storage_url = f"sqlite:///{storage_path.resolve().as_posix()}"
        study = optuna.load_study(study_name=study_name, storage=storage_url)
        out: list[TrialResult] = []
        for tr in study.trials:
            raw = tr.user_attrs.get("trial_result_json")
            if raw:
                out.append(TrialResult.model_validate_json(raw))
        return out
