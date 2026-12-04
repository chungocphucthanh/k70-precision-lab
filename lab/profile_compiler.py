"""4-Stage Profile Compiler, interactive HTML report exporter, deployer, and APatch zipper."""

from __future__ import annotations

import html as html_lib
import json
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from lab import AdbConnectionError
from lab.adb_bridge import AdbBridge
from lab.discovery import DeviceCapabilities, StockBaseline
from lab.konabess_audit import KonabessAuditReport
from lab.optimizer import TrialResult, format_uclamp_value
from lab.validator import SoakValidationResult

logger = logging.getLogger(__name__)

DEFAULT_GAME_PACKAGES = [
    "com.miHoYo.GenshinImpact",
    "com.HoYoverse.Nap",
    "com.tencent.tmgp.sgame",
]

_UPDATE_BINARY_SCRIPT = (
    "#!/sbin/sh\n"
    "# APatch / KernelSU / Magisk compatibility installer wrapper\n"
    "umask 022\n"
    'OUTFD="$2"\n'
    'ZIPFILE="$3"\n'
    '[ -z "$OUTFD" ] && OUTFD=1\n'
    "ui_print() {\n"
    '    printf \'ui_print %s\\nui_print\\n\' "$1" >&"$OUTFD" 2>/dev/null || printf \'%s\\n\' "$1"\n'
    "}\n"
    '[ -z "$MODPATH" ] && MODPATH="/data/adb/modules_update/k70p_runtime"\n'
    'mkdir -p "$MODPATH" 2>/dev/null || true\n'
    'if [ -n "$ZIPFILE" ] && [ -f "$ZIPFILE" ] && command -v unzip >/dev/null 2>&1; then\n'
    '    unzip -o "$ZIPFILE" -x \'META-INF/*\' -d "$MODPATH" >/dev/null 2>&1 || true\n'
    "fi\n"
    'if [ -f "$MODPATH/customize.sh" ]; then\n'
    '    . "$MODPATH/customize.sh"\n'
    "fi\n"
    "exit 0\n"
)

_UPDATER_SCRIPT = "#MAGISK\n"


class ProfileCompiler:
    """Compiles optimization & audit results into profiles.json, HTML reports, and APatch zips."""

    @staticmethod
    def _pareto_frontier(trials: list[TrialResult]) -> list[TrialResult]:
        """Extract non-dominated trials maximizing perf_score and minimizing power & dT/dt."""
        pareto: list[TrialResult] = []
        for cand in trials:
            dominated = False
            for other in trials:
                if other is cand:
                    continue
                if (
                    other.perf_score >= cand.perf_score
                    and other.telemetry.avg_power_w <= cand.telemetry.avg_power_w
                    and other.telemetry.dt_batt_dt_c_per_min <= cand.telemetry.dt_batt_dt_c_per_min
                    and (
                        other.perf_score > cand.perf_score
                        or other.telemetry.avg_power_w < cand.telemetry.avg_power_w
                        or other.telemetry.dt_batt_dt_c_per_min < cand.telemetry.dt_batt_dt_c_per_min
                    )
                ):
                    dominated = True
                    break
            if not dominated:
                pareto.append(cand)
        return pareto

    @staticmethod
    def _safe_gpu_bounds(
        caps: DeviceCapabilities,
        unsafe_gpu_levels: set[int],
    ) -> tuple[int, int]:
        """Return (lowest_freq_pwrlevel, highest_safe_freq_pwrlevel)."""
        all_levels = sorted(lvl.pwrlevel for lvl in caps.gpu.pwrlevel_table)
        safe_levels = [lvl for lvl in all_levels if lvl not in unsafe_gpu_levels] or all_levels
        if caps.gpu.freq_direction == "descending_pwrlevel":
            return max(all_levels), min(safe_levels)
        return min(all_levels), max(safe_levels)

    @staticmethod
    def _pick_freq_at_ratio(freqs: list[int], ratio: float) -> int:
        """Pick closest available CPU frequency >= target ratio of max frequency."""
        if not freqs:
            return 0
        sorted_freqs = sorted(freqs)
        target = sorted_freqs[-1] * ratio
        for f in sorted_freqs:
            if f >= target:
                return int(f)
        return int(sorted_freqs[-1])

    @classmethod
    def _synthesize_fallback_stage(
        cls,
        caps: DeviceCapabilities,
        baseline: StockBaseline,
        unsafe_gpu_levels: set[int],
        freq_ratio: float,
        gpu_step_offset: int,
        uclamp_min_val: int,
        walt_up: int,
        walt_down: int,
        walt_hispeed: int,
    ) -> dict[str, Any]:
        """Synthesize conservative hardware-safe stage knobs from capabilities."""
        all_levels = sorted(lvl.pwrlevel for lvl in caps.gpu.pwrlevel_table)
        safe_levels = [lvl for lvl in all_levels if lvl not in unsafe_gpu_levels] or all_levels
        if caps.gpu.freq_direction == "descending_pwrlevel":
            gpu_min_lvl = max(all_levels)
            idx = min(len(safe_levels) - 1, max(0, gpu_step_offset))
            gpu_max_lvl = safe_levels[idx]
        else:
            gpu_min_lvl = min(all_levels)
            idx = max(0, len(safe_levels) - 1 - gpu_step_offset)
            gpu_max_lvl = safe_levels[idx]

        return {
            "p0_max": cls._pick_freq_at_ratio(
                caps.cpu_policies["policy0"].scaling_available_frequencies, freq_ratio
            ),
            "p2_max": cls._pick_freq_at_ratio(
                caps.cpu_policies["policy2"].scaling_available_frequencies, freq_ratio
            ),
            "p5_max": cls._pick_freq_at_ratio(
                caps.cpu_policies["policy5"].scaling_available_frequencies, freq_ratio
            ),
            "p7_max": cls._pick_freq_at_ratio(
                caps.cpu_policies["policy7"].scaling_available_frequencies, freq_ratio
            ),
            "gpu_max_pwrlevel": int(gpu_max_lvl),
            "gpu_min_pwrlevel": int(gpu_min_lvl),
            "uclamp_top_min": format_uclamp_value(uclamp_min_val, baseline.uclamp.top_app_min),
            "uclamp_top_max": baseline.uclamp.top_app_max or "max",
            "walt_up_rate_us": walt_up,
            "walt_down_rate_us": walt_down,
            "walt_hispeed_load": walt_hispeed,
        }

    @staticmethod
    def _trial_to_stage_fields(
        trial: TrialResult,
        caps: DeviceCapabilities,
        baseline: StockBaseline,
        unsafe_gpu_levels: set[int],
    ) -> dict[str, Any]:
        """Convert a TrialResult into stage knob dict compatible with runtime_guard.sh."""
        p = trial.params
        gpu_min_default, gpu_max_default = ProfileCompiler._safe_gpu_bounds(caps, unsafe_gpu_levels)
        uclamp_raw = p.get("uclamp_top_min", baseline.uclamp.top_app_min)
        uclamp_max_raw = p.get("uclamp_top_max", baseline.uclamp.top_app_max)
        if isinstance(uclamp_max_raw, (int, float)) and uclamp_max_raw >= 1024:
            uclamp_max_str = "max"
        else:
            uclamp_max_str = format_uclamp_value(uclamp_max_raw, baseline.uclamp.top_app_min)

        return {
            "p0_max": int(p.get("p0_max_khz", caps.cpu_policies["policy0"].scaling_available_frequencies[-1])),
            "p2_max": int(p.get("p2_max_khz", caps.cpu_policies["policy2"].scaling_available_frequencies[-1])),
            "p5_max": int(p.get("p5_max_khz", caps.cpu_policies["policy5"].scaling_available_frequencies[-1])),
            "p7_max": int(p.get("p7_max_khz", caps.cpu_policies["policy7"].scaling_available_frequencies[-1])),
            "gpu_max_pwrlevel": int(p.get("gpu_max_pwrlevel", gpu_max_default)),
            "gpu_min_pwrlevel": int(p.get("gpu_min_pwrlevel", gpu_min_default)),
            "uclamp_top_min": format_uclamp_value(uclamp_raw, baseline.uclamp.top_app_min),
            "uclamp_top_max": uclamp_max_str,
            "walt_up_rate_us": int(p.get("walt_up_rate_us", 1000)),
            "walt_down_rate_us": int(p.get("walt_down_rate_us", 2000)),
            "walt_hispeed_load": int(p.get("walt_hispeed_load", 85)),
        }

    @staticmethod
    def _build_sysfs_paths(caps: DeviceCapabilities) -> dict[str, str]:
        p0 = caps.cpu_policies["policy0"]
        p2 = caps.cpu_policies["policy2"]
        p5 = caps.cpu_policies["policy5"]
        p7 = caps.cpu_policies["policy7"]
        return {
            "p0_min": p0.scaling_min_freq_path,
            "p0_max": p0.scaling_max_freq_path,
            "p2_min": p2.scaling_min_freq_path,
            "p2_max": p2.scaling_max_freq_path,
            "p5_min": p5.scaling_min_freq_path,
            "p5_max": p5.scaling_max_freq_path,
            "p7_min": p7.scaling_min_freq_path,
            "p7_max": p7.scaling_max_freq_path,
            "gpu_min_pwrlevel": caps.gpu.min_pwrlevel_path,
            "gpu_max_pwrlevel": caps.gpu.max_pwrlevel_path,
            "gpu_bus_split": caps.gpu.bus_split_path or "none",
            "uclamp_top_min": caps.uclamp.top_app_min_path,
            "uclamp_top_max": caps.uclamp.top_app_max_path,
            "dfps_enable": caps.display.dfps_enable_path or "none",
            "batt_temp": caps.thermal_zones.battery.zone_path,
            "skin_temp": caps.thermal_zones.skin.zone_path,
            "soc_temp": caps.thermal_zones.soc.zone_path,
            "batt_scale": str(caps.thermal_zones.battery.scale_to_c),
            "skin_scale": str(caps.thermal_zones.skin.scale_to_c),
            "soc_scale": str(caps.thermal_zones.soc.scale_to_c),
            "vm_swappiness": "/proc/sys/vm/swappiness",
            "vm_vfs_cache_pressure": "/proc/sys/vm/vfs_cache_pressure",
            "walt_p0_up": p0.walt_paths.up_rate_limit_us or "none",
            "walt_p0_down": p0.walt_paths.down_rate_limit_us or "none",
            "walt_p0_hispeed": p0.walt_paths.hispeed_load or "none",
            "walt_p2_up": p2.walt_paths.up_rate_limit_us or "none",
            "walt_p2_down": p2.walt_paths.down_rate_limit_us or "none",
            "walt_p2_hispeed": p2.walt_paths.hispeed_load or "none",
            "walt_p5_up": p5.walt_paths.up_rate_limit_us or "none",
            "walt_p5_down": p5.walt_paths.down_rate_limit_us or "none",
            "walt_p5_hispeed": p5.walt_paths.hispeed_load or "none",
            "walt_p7_up": p7.walt_paths.up_rate_limit_us or "none",
            "walt_p7_down": p7.walt_paths.down_rate_limit_us or "none",
            "walt_p7_hispeed": p7.walt_paths.hispeed_load or "none",
        }

    def compile(
        self,
        caps: DeviceCapabilities,
        baseline: StockBaseline,
        trials: list[TrialResult],
        konabess_audit: KonabessAuditReport | None = None,
        soak_results: list[SoakValidationResult] | None = None,
        game_packages: list[str] | None = None,
        active_mode: Literal["auto", "tec_cooler", "cool", "stock"] = "auto",
        from_audit: bool = False,
    ) -> dict[str, Any]:
        """Compile profiles.json dictionary conforming to ARCHITECTURE.md §2.5 & §6.3."""
        unsafe_gpu_levels: set[int] = set()
        if konabess_audit is not None:
            unsafe_gpu_levels = {
                lvl.pwrlevel
                for lvl in konabess_audit.levels
                if lvl.stability_status != "STABLE" or lvl.bus_min_anomaly_warning
            }

        valid_trials = [
            t
            for t in trials
            if t.invalid_reason is None
            and not t.aborted_by_safety
            and t.perfetto.invalid_reason is None
            and t.telemetry.daemon_override_pct <= 5.0
            and int(t.params.get("gpu_max_pwrlevel", -999)) not in unsafe_gpu_levels
            and int(t.params.get("gpu_min_pwrlevel", -999)) not in unsafe_gpu_levels
        ]

        # Prefer soak-passing parameters if soak_results are provided and passed.
        passed_soak = [s for s in (soak_results or []) if s.passed and s.candidate_name != "stock_baseline"]

        pareto = self._pareto_frontier(valid_trials) if valid_trials else []

        if from_audit and konabess_audit is not None and not valid_trials:
            stable_lvls = [
                lvl
                for lvl in konabess_audit.levels
                if lvl.stability_status == "STABLE" and not lvl.bus_min_anomaly_warning
            ] or [lvl for lvl in konabess_audit.levels if lvl.stability_status == "STABLE"]

            if stable_lvls:
                by_freq_desc = sorted(stable_lvls, key=lambda x: x.freq_mhz, reverse=True)
                max_fps = max((lvl.avg_fps for lvl in stable_lvls), default=0.0)
                sweet_pool = [lvl for lvl in stable_lvls if lvl.avg_fps >= 0.90 * max_fps] or stable_lvls
                sweet_lvl = max(sweet_pool, key=lambda x: (x.fps_per_watt, x.avg_fps))
                sust_pool = [
                    lvl for lvl in stable_lvls if lvl.freq_mhz <= sweet_lvl.freq_mhz
                ] or stable_lvls
                sust_lvl = min(
                    sust_pool,
                    key=lambda x: (x.dt_dt_c_per_min, -x.fps_per_watt),
                )
                gaming_low = [lvl for lvl in stable_lvls if lvl.freq_mhz >= 400] or stable_lvls
                safe_lvl = min(
                    gaming_low,
                    key=lambda x: (x.power_median_w or x.avg_power_w, x.freq_mhz),
                )
                cool_pool = [
                    lvl for lvl in gaming_low if lvl.t_batt_peak_c <= 41.5
                ] or [sust_lvl]
                cool_lvl = max(cool_pool, key=lambda x: (x.avg_fps, x.fps_per_watt))

                def _stage_for_lvl(lvl_pwr: int, ratio: float, uclamp: int, w_up: int, w_down: int, w_hs: int) -> dict[str, Any]:
                    st = self._synthesize_fallback_stage(
                        caps, baseline, unsafe_gpu_levels, ratio, 0, uclamp, w_up, w_down, w_hs
                    )
                    st["gpu_max_pwrlevel"] = int(lvl_pwr)
                    return st

                stage_0_knobs = _stage_for_lvl(by_freq_desc[0].pwrlevel, 1.0, 256, 500, 4000, 80)
                stage_1_knobs = _stage_for_lvl(sweet_lvl.pwrlevel, 0.88, 154, 1000, 2000, 85)
                stage_2_knobs = _stage_for_lvl(sust_lvl.pwrlevel, 0.72, 102, 2000, 1000, 90)
                stage_3_knobs = _stage_for_lvl(safe_lvl.pwrlevel, 0.55, 0, 4000, 500, 95)
                cool_1_knobs = _stage_for_lvl(cool_lvl.pwrlevel, 0.72, 51, 2000, 1000, 90)
            else:
                stage_0_knobs = self._synthesize_fallback_stage(
                    caps, baseline, unsafe_gpu_levels, 1.0, 0, 256, 500, 4000, 80
                )
                stage_1_knobs = self._synthesize_fallback_stage(
                    caps, baseline, unsafe_gpu_levels, 0.88, 1, 154, 1000, 2000, 85
                )
                stage_2_knobs = self._synthesize_fallback_stage(
                    caps, baseline, unsafe_gpu_levels, 0.72, 2, 102, 2000, 1000, 90
                )
                stage_3_knobs = self._synthesize_fallback_stage(
                    caps, baseline, unsafe_gpu_levels, 0.55, 3, 0, 4000, 500, 95
                )
                cool_1_knobs = dict(stage_2_knobs)
        elif valid_trials:
            p_burst = max(t.perf_score for t in valid_trials)

            # stage_0_burst: max perf_score, tie-break lowest avg_power_w
            burst_trial = max(
                valid_trials,
                key=lambda t: (t.perf_score, -t.telemetry.avg_power_w),
            )
            stage_0_knobs = self._trial_to_stage_fields(
                burst_trial, caps, baseline, unsafe_gpu_levels
            )

            # stage_1_sweetspot: Pareto with perf_score >= 0.92 * P_burst max (perf / power)
            sweet_pool = [t for t in pareto if t.perf_score >= 0.92 * p_burst]
            if sweet_pool:
                sweet_trial = max(
                    sweet_pool,
                    key=lambda t: t.perf_score / max(t.telemetry.avg_power_w, 0.5),
                )
            else:
                sweet_trial = max(
                    valid_trials,
                    key=lambda t: (t.perf_score / max(t.telemetry.avg_power_w, 0.5), -t.telemetry.avg_power_w),
                )
            stage_1_knobs = self._trial_to_stage_fields(
                sweet_trial, caps, baseline, unsafe_gpu_levels
            )

            # stage_2_sustained: Pareto with dT/dt <= 0.25 and perf_score >= 0.80 * P_burst max perf_score
            sust_pool = [
                t
                for t in pareto
                if t.telemetry.dt_batt_dt_c_per_min <= 0.25 and t.perf_score >= 0.80 * p_burst
            ]
            if sust_pool:
                sust_trial = max(sust_pool, key=lambda t: (t.perf_score, -t.telemetry.avg_power_w))
            else:
                fb_pool = [t for t in valid_trials if t.perf_score >= 0.75 * p_burst] or valid_trials
                sust_trial = min(
                    fb_pool,
                    key=lambda t: (t.telemetry.dt_batt_dt_c_per_min, -t.perf_score),
                )
            stage_2_knobs = self._trial_to_stage_fields(
                sust_trial, caps, baseline, unsafe_gpu_levels
            )

            # stage_3_safety: lowest avg_power_w maintaining perf_score >= 0.60 * P_burst
            safe_pool = [t for t in valid_trials if t.perf_score >= 0.60 * p_burst] or valid_trials
            safety_trial = min(
                safe_pool,
                key=lambda t: (t.telemetry.avg_power_w, t.telemetry.dt_batt_dt_c_per_min),
            )
            stage_3_knobs = self._trial_to_stage_fields(
                safety_trial, caps, baseline, unsafe_gpu_levels
            )

            # modes.cool stage_1_cool: trials with t_batt_peak_c <= 41.5 max perf_score
            cool_pool = [t for t in valid_trials if t.telemetry.t_batt_peak_c <= 41.5]
            if cool_pool:
                cool_trial = max(cool_pool, key=lambda t: (t.perf_score, -t.telemetry.avg_power_w))
                cool_1_knobs = self._trial_to_stage_fields(
                    cool_trial, caps, baseline, unsafe_gpu_levels
                )
            else:
                cool_1_knobs = dict(stage_2_knobs)
        else:
            stage_0_knobs = self._synthesize_fallback_stage(
                caps, baseline, unsafe_gpu_levels, 1.0, 0, 256, 500, 4000, 80
            )
            stage_1_knobs = self._synthesize_fallback_stage(
                caps, baseline, unsafe_gpu_levels, 0.88, 1, 154, 1000, 2000, 85
            )
            stage_2_knobs = self._synthesize_fallback_stage(
                caps, baseline, unsafe_gpu_levels, 0.72, 2, 102, 2000, 1000, 90
            )
            stage_3_knobs = self._synthesize_fallback_stage(
                caps, baseline, unsafe_gpu_levels, 0.55, 3, 0, 4000, 500, 95
            )
            cool_1_knobs = dict(stage_2_knobs)

        # If a tier2 soak passed, prefer its validated params for stage_2_sustained when safe
        tier2_soak = next(
            (s for s in passed_soak if s.candidate_name == "tier2_sustained"), None
        )
        if tier2_soak is not None and tier2_soak.params:
            gp_max = int(tier2_soak.params.get("gpu_max_pwrlevel", -999))
            gp_min = int(tier2_soak.params.get("gpu_min_pwrlevel", -999))
            if gp_max not in unsafe_gpu_levels and gp_min not in unsafe_gpu_levels:
                p = tier2_soak.params
                gpu_min_def, gpu_max_def = self._safe_gpu_bounds(caps, unsafe_gpu_levels)
                stage_2_knobs = {
                    "p0_max": int(p.get("p0_max_khz", stage_2_knobs["p0_max"])),
                    "p2_max": int(p.get("p2_max_khz", stage_2_knobs["p2_max"])),
                    "p5_max": int(p.get("p5_max_khz", stage_2_knobs["p5_max"])),
                    "p7_max": int(p.get("p7_max_khz", stage_2_knobs["p7_max"])),
                    "gpu_max_pwrlevel": int(p.get("gpu_max_pwrlevel", gpu_max_def)),
                    "gpu_min_pwrlevel": int(p.get("gpu_min_pwrlevel", gpu_min_def)),
                    "uclamp_top_min": format_uclamp_value(
                        p.get("uclamp_top_min", stage_2_knobs["uclamp_top_min"]),
                        baseline.uclamp.top_app_min,
                    ),
                    "uclamp_top_max": stage_2_knobs["uclamp_top_max"],
                    "walt_up_rate_us": int(p.get("walt_up_rate_us", stage_2_knobs["walt_up_rate_us"])),
                    "walt_down_rate_us": int(p.get("walt_down_rate_us", stage_2_knobs["walt_down_rate_us"])),
                    "walt_hispeed_load": int(p.get("walt_hispeed_load", stage_2_knobs["walt_hispeed_load"])),
                }

        p0_freqs = caps.cpu_policies["policy0"].scaling_available_frequencies
        p2_freqs = caps.cpu_policies["policy2"].scaling_available_frequencies
        p5_freqs = caps.cpu_policies["policy5"].scaling_available_frequencies
        p7_freqs = caps.cpu_policies["policy7"].scaling_available_frequencies
        all_gpu_levels = sorted(lvl.pwrlevel for lvl in caps.gpu.pwrlevel_table)
        if caps.gpu.freq_direction == "descending_pwrlevel":
            full_gpu_min, full_gpu_max = max(all_gpu_levels), min(all_gpu_levels)
        else:
            full_gpu_min, full_gpu_max = min(all_gpu_levels), max(all_gpu_levels)
        _, safe_gpu_max = self._safe_gpu_bounds(caps, unsafe_gpu_levels)

        base_walt = baseline.walt.get("policy0")
        base_dict = {
            "p0_min": baseline.cpu_policies["policy0"].scaling_min_freq,
            "p0_max": baseline.cpu_policies["policy0"].scaling_max_freq,
            "p2_min": baseline.cpu_policies["policy2"].scaling_min_freq,
            "p2_max": baseline.cpu_policies["policy2"].scaling_max_freq,
            "p5_min": baseline.cpu_policies["policy5"].scaling_min_freq,
            "p5_max": baseline.cpu_policies["policy5"].scaling_max_freq,
            "p7_min": baseline.cpu_policies["policy7"].scaling_min_freq,
            "p7_max": baseline.cpu_policies["policy7"].scaling_max_freq,
            "gpu_min_pwrlevel": baseline.gpu.min_pwrlevel,
            "gpu_max_pwrlevel": baseline.gpu.max_pwrlevel,
            "gpu_bus_split": baseline.gpu.bus_split if baseline.gpu.bus_split is not None else 1,
            "uclamp_top_min": baseline.uclamp.top_app_min,
            "uclamp_top_max": baseline.uclamp.top_app_max,
            "dfps_enable": baseline.dfps_enable if baseline.dfps_enable is not None else 1,
            "vm_swappiness": baseline.vm.get("swappiness", 100),
            "vm_vfs_cache_pressure": baseline.vm.get("vfs_cache_pressure", 100),
            "walt_up_rate_us": (base_walt.up_rate_limit_us if base_walt and base_walt.up_rate_limit_us is not None else 500),
            "walt_down_rate_us": (base_walt.down_rate_limit_us if base_walt and base_walt.down_rate_limit_us is not None else 2000),
            "walt_hispeed_load": (base_walt.hispeed_load if base_walt and base_walt.hispeed_load is not None else 90),
        }

        daily_dict = {
            "all_cores_online": 1,
            "p0_min": p0_freqs[0],
            "p0_max": p0_freqs[-1],
            "p2_min": p2_freqs[0],
            "p2_max": p2_freqs[-1],
            "p5_min": p5_freqs[0],
            "p5_max": p5_freqs[-1],
            "p7_min": p7_freqs[0],
            "p7_max": p7_freqs[-1],
            "gpu_min_pwrlevel": full_gpu_min,
            "gpu_max_pwrlevel": safe_gpu_max if unsafe_gpu_levels else full_gpu_max,
            "gpu_bus_split": 1,
            "uclamp_top_min": format_uclamp_value(0, baseline.uclamp.top_app_min),
            "uclamp_top_max": "max",
            "vm_swappiness": 60,
            "vm_vfs_cache_pressure": 80,
            "walt_up_rate_us": 1000,
            "walt_down_rate_us": 2000,
            "walt_hispeed_load": 90,
        }

        auto_stages = {
            "stage_0_burst": {"enter_temp_c": 0.0, "recover_temp_c": 0.0, **stage_0_knobs},
            "stage_1_sweetspot": {"enter_temp_c": 41.0, "recover_temp_c": 39.8, **stage_1_knobs},
            "stage_2_sustained": {"enter_temp_c": 43.2, "recover_temp_c": 42.0, **stage_2_knobs},
            "stage_3_safety": {"enter_temp_c": 45.2, "recover_temp_c": 43.5, **stage_3_knobs},
        }

        tec_cooler = {
            "emergency_batt_c": 46.5,
            "recover_batt_c": 44.0,
            "emergency_soc_c": 92.0,
            "recover_soc_c": 84.0,
            "p0_max": p0_freqs[-1],
            "p2_max": p2_freqs[-1],
            "p5_max": p5_freqs[-1],
            "p7_max": p7_freqs[-1],
            "gpu_max_pwrlevel": safe_gpu_max if unsafe_gpu_levels else full_gpu_max,
            "gpu_min_pwrlevel": full_gpu_min,
            "uclamp_top_min": format_uclamp_value(358, baseline.uclamp.top_app_min),
            "uclamp_top_max": "max",
            "walt_up_rate_us": 500,
            "walt_down_rate_us": 8000,
            "walt_hispeed_load": 75,
            "emergency_fallback": dict(stage_3_knobs),
        }

        cool_mode = {
            "target_temp_c": 41.5,
            "stages": {
                "stage_1_cool": {"enter_temp_c": 0.0, "recover_temp_c": 0.0, **cool_1_knobs},
                "stage_2_cool_cap": {"enter_temp_c": 41.5, "recover_temp_c": 40.0, **stage_3_knobs},
            },
        }

        pkgs = list(game_packages) if game_packages is not None else list(DEFAULT_GAME_PACKAGES)
        games_dict = {
            pkg: {
                "preferred_mode": "auto",
                "fps_target": 60,
                "p7_max": stage_1_knobs["p7_max"],
                "gpu_max_pwrlevel": stage_1_knobs["gpu_max_pwrlevel"],
                "uclamp_top_min": stage_1_knobs["uclamp_top_min"],
            }
            for pkg in pkgs
        }

        return {
            "schema_version": "1.0.0",
            "module_id": "k70p_runtime",
            "active_mode": active_mode,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "game_packages": pkgs,
            "sysfs_paths": self._build_sysfs_paths(caps),
            "baseline": base_dict,
            "daily": daily_dict,
            "modes": {
                "auto": {"stages": auto_stages},
                "tec_cooler": tec_cooler,
                "cool": cool_mode,
                "stock": {"restore_baseline": True},
            },
            "games": games_dict,
        }

    @staticmethod
    def write_profiles(profiles_dict: dict[str, Any], output_path: Path) -> None:
        """Write deterministic pretty-printed profiles.json with LF line endings."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(profiles_dict, indent=2) + "\n"
        output_path.write_text(payload, encoding="utf-8", newline="\n")

    @staticmethod
    def export_html_report(
        output_path: Path,
        trials: list[TrialResult] | None = None,
        konabess_audit: KonabessAuditReport | None = None,
        soak_results: list[SoakValidationResult] | None = None,
        baseline: StockBaseline | None = None,
    ) -> Path:
        """Export an interactive HTML tuning report using Plotly (with offline HTML fallback)."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        trial_list = trials or []
        soak_list = soak_results or []

        valid_trials = [
            t for t in trial_list if t.invalid_reason is None and not t.aborted_by_safety
        ]
        pareto_trials = ProfileCompiler._pareto_frontier(valid_trials) if valid_trials else []

        try:
            import plotly.graph_objects as go
            from plotly.subplots import make_subplots

            fig = make_subplots(
                rows=2,
                cols=2,
                subplot_titles=(
                    "Konabess GPU V/F Curve (FPS/W vs MHz)",
                    "Pareto Frontier: 1% Low FPS vs Avg Power (W)",
                    "Thermal Efficiency: Avg FPS vs Battery Peak Temp (C)",
                    "Tier-2 Soak Validation (Early vs Late FPS)",
                ),
            )

            if konabess_audit is not None and konabess_audit.levels:
                lvls = sorted(konabess_audit.levels, key=lambda x: x.freq_mhz)
                fig.add_trace(
                    go.Scatter(
                        x=[lvl.freq_mhz for lvl in lvls],
                        y=[lvl.fps_per_watt for lvl in lvls],
                        mode="lines+markers",
                        name="FPS/Watt",
                        text=[f"pwr {lvl.pwrlevel}: {lvl.stability_status}" for lvl in lvls],
                    ),
                    row=1,
                    col=1,
                )

            if valid_trials:
                fig.add_trace(
                    go.Scatter(
                        x=[t.telemetry.avg_power_w for t in valid_trials],
                        y=[t.perfetto.low_1pct_fps for t in valid_trials],
                        mode="markers",
                        name="All Trials",
                        text=[f"Trial {t.trial_id}" for t in valid_trials],
                    ),
                    row=1,
                    col=2,
                )
            if pareto_trials:
                pareto_sorted = sorted(pareto_trials, key=lambda t: t.telemetry.avg_power_w)
                fig.add_trace(
                    go.Scatter(
                        x=[t.telemetry.avg_power_w for t in pareto_sorted],
                        y=[t.perfetto.low_1pct_fps for t in pareto_sorted],
                        mode="lines+markers",
                        name="Pareto Frontier",
                    ),
                    row=1,
                    col=2,
                )
                fig.add_trace(
                    go.Scatter(
                        x=[t.telemetry.t_batt_peak_c for t in valid_trials],
                        y=[t.perfetto.avg_fps for t in valid_trials],
                        mode="markers",
                        name="Temp vs FPS",
                    ),
                    row=2,
                    col=1,
                )

            if soak_list:
                fig.add_trace(
                    go.Bar(
                        x=[s.candidate_name for s in soak_list],
                        y=[s.avg_fps_early for s in soak_list],
                        name="Early 180s FPS",
                    ),
                    row=2,
                    col=2,
                )
                fig.add_trace(
                    go.Bar(
                        x=[s.candidate_name for s in soak_list],
                        y=[s.avg_fps_late for s in soak_list],
                        name="Late 180s FPS",
                    ),
                    row=2,
                    col=2,
                )

            if baseline is not None and baseline.baseline_metrics is not None:
                bm = baseline.baseline_metrics
                fig.add_trace(
                    go.Scatter(
                        x=[bm.telemetry.avg_power_w],
                        y=[bm.perfetto.low_1pct_fps],
                        mode="markers",
                        name="Stock Baseline",
                        marker={"size": 12, "symbol": "star"},
                    ),
                    row=1,
                    col=2,
                )

            fig.update_layout(
                title="K70P (SM8650) Precision Tuning Lab Report",
                template="plotly_dark",
                height=820,
            )
            html = fig.to_html(full_html=True, include_plotlyjs="cdn")
            output_path.write_text(html, encoding="utf-8", newline="\n")
            return output_path
        except ImportError:
            pass

        # Standalone offline fallback HTML when plotly is not installed.
        kb_data = [lvl.model_dump() for lvl in konabess_audit.levels] if konabess_audit else []
        pareto_data = [
            {
                "trial_id": t.trial_id,
                "avg_power_w": t.telemetry.avg_power_w,
                "low_1pct_fps": t.perfetto.low_1pct_fps,
                "avg_fps": t.perfetto.avg_fps,
                "t_batt_peak_c": t.telemetry.t_batt_peak_c,
                "perf_score": round(t.perf_score, 4),
            }
            for t in valid_trials
        ]
        soak_data = [
            {
                "candidate": s.candidate_name,
                "passed": s.passed,
                "early_fps": s.avg_fps_early,
                "late_fps": s.avg_fps_late,
                "throttle_drop_pct": s.throttle_drop_pct,
                "tail_dT_dt": s.tail_dT_dt,
                "t_batt_peak_c": s.t_batt_peak_c,
            }
            for s in soak_list
        ]
        report_payload = json.dumps(
            {
                "konabess": kb_data,
                "trials": pareto_data,
                "soak": soak_data,
            },
            indent=2,
        )
        soak_rows_html = "".join(
            f"<tr><td>{html_lib.escape(str(r['candidate']))}</td><td>{html_lib.escape(str(r['passed']))}</td><td>{r['early_fps']:.1f}</td>"
            f"<td>{r['late_fps']:.1f}</td><td>{r['throttle_drop_pct']:.2f}%</td>"
            f"<td>{r['tail_dT_dt']:.3f}</td><td>{r['t_batt_peak_c']:.1f}C</td></tr>"
            for r in soak_data
        )
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>K70P Precision Tuning Lab Report</title>
<script src="https://cdn.plot.ly/plotly-2.32.0.min.js"></script>
<style>
body {{ background:#0d1117; color:#e6edf3; font-family:system-ui,sans-serif; margin:24px; }}
.grid {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
.card {{ background:#161b22; border:1px solid #30363d; border-radius:8px; padding:16px; }}
table {{ width:100%; border-collapse:collapse; margin-top:12px; }}
th, td {{ border:1px solid #30363d; padding:6px 10px; text-align:left; }}
</style>
</head>
<body>
<h1>K70P (SM8650) Precision Tuning Lab Report</h1>
<div class="grid">
  <div class="card"><div id="vf-chart"></div></div>
  <div class="card"><div id="pareto-chart"></div></div>
</div>
<div class="card" style="margin-top:16px;">
  <h2>Soak Validation Summary</h2>
  <div id="soak-chart"></div>
  <table>
    <thead><tr><th>Candidate</th><th>Passed</th><th>Early FPS</th><th>Late FPS</th><th>Drop %</th><th>Tail dT/dt</th><th>Peak Batt</th></tr></thead>
    <tbody>{soak_rows_html}</tbody>
  </table>
</div>
<script id="k70p-report-data" type="application/json">{report_payload}</script>
<script>
(function() {{
  var data = JSON.parse(document.getElementById('k70p-report-data').textContent);
  if (typeof Plotly === 'undefined') return;
  if (data.konabess.length) {{
    Plotly.newPlot('vf-chart', [{{
      x: data.konabess.map(function(d) {{ return d.freq_mhz; }}),
      y: data.konabess.map(function(d) {{ return d.fps_per_watt; }}),
      mode: 'lines+markers',
      name: 'FPS/W'
    }}], {{ title: 'Konabess V/F Curve', paper_bgcolor:'#161b22', plot_bgcolor:'#161b22', font:{{color:'#e6edf3'}} }});
  }}
  if (data.trials.length) {{
    Plotly.newPlot('pareto-chart', [{{
      x: data.trials.map(function(d) {{ return d.avg_power_w; }}),
      y: data.trials.map(function(d) {{ return d.low_1pct_fps; }}),
      mode: 'markers',
      name: 'Trials'
    }}], {{ title: '1% Low FPS vs Avg Power (W)', paper_bgcolor:'#161b22', plot_bgcolor:'#161b22', font:{{color:'#e6edf3'}} }});
  }}
  if (data.soak.length) {{
    Plotly.newPlot('soak-chart', [
      {{ x: data.soak.map(function(d) {{ return d.candidate; }}), y: data.soak.map(function(d) {{ return d.early_fps; }}), type:'bar', name:'Early FPS' }},
      {{ x: data.soak.map(function(d) {{ return d.candidate; }}), y: data.soak.map(function(d) {{ return d.late_fps; }}), type:'bar', name:'Late FPS' }}
    ], {{ title: 'Soak Early vs Late FPS', barmode:'group', paper_bgcolor:'#161b22', plot_bgcolor:'#161b22', font:{{color:'#e6edf3'}} }});
  }}
}})();
</script>
</body>
</html>
"""
        output_path.write_text(html, encoding="utf-8", newline="\n")
        return output_path

    @staticmethod
    def deploy_profiles(
        adb: AdbBridge,
        profiles_path: Path,
        remote_module_dir: str = "/data/adb/modules/k70p_runtime",
    ) -> None:
        """Push profiles.json to the APatch module directory and trigger soft reload."""
        if not profiles_path.exists():
            raise FileNotFoundError(f"profiles.json not found: {profiles_path}")
        remote_profiles = f"{remote_module_dir}/data/profiles.json"
        try:
            adb.push(profiles_path, remote_profiles)
        except AdbConnectionError:
            adb.push_via_su(profiles_path, remote_profiles, mode="644")

        reload_cmd = "\n".join(
            [
                f'MODDIR="{remote_module_dir}"',
                'touch "$MODDIR/data/.reload"',
                'if [ -f "$MODDIR/data/guard.pid" ]; then',
                '  pid=$(cat "$MODDIR/data/guard.pid" 2>/dev/null)',
                '  if [ -n "$pid" ]; then',
                '    kill -HUP "$pid" 2>/dev/null || true',
                "  fi",
                "fi",
            ]
        )
        adb.shell(reload_cmd, su=True, check=True)

    @staticmethod
    def pack_module_zip(module_dir: Path, output_zip: Path) -> Path:
        """Package module/k70p_runtime/ into an APatch/Magisk-compatible ZIP at root."""
        prop_file = module_dir / "module.prop"
        if not prop_file.exists():
            raise FileNotFoundError(f"module.prop missing inside {module_dir}")

        output_zip.parent.mkdir(parents=True, exist_ok=True)
        files = sorted(p for p in module_dir.rglob("*") if p.is_file())
        present_rels: set[str] = set()
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in files:
                rel = file_path.relative_to(module_dir).as_posix()
                present_rels.add(rel)
                raw = file_path.read_bytes()
                if file_path.suffix in {".sh", ".prop", ".json", ".html", ".js", ".css", ".md", ".txt"}:
                    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                info = zipfile.ZipInfo(rel)
                info.create_system = 3  # Unix
                is_exec = file_path.suffix == ".sh" or rel == "META-INF/com/google/android/update-binary"
                mode = 0o100755 if is_exec else 0o100644
                info.external_attr = (mode & 0xFFFF) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, raw)

            update_binary_rel = "META-INF/com/google/android/update-binary"
            if update_binary_rel not in present_rels:
                ub_info = zipfile.ZipInfo(update_binary_rel)
                ub_info.create_system = 3
                ub_info.external_attr = (0o100755 & 0xFFFF) << 16
                ub_info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(ub_info, _UPDATE_BINARY_SCRIPT.encode("utf-8"))

            updater_script_rel = "META-INF/com/google/android/updater-script"
            if updater_script_rel not in present_rels:
                us_info = zipfile.ZipInfo(updater_script_rel)
                us_info.create_system = 3
                us_info.external_attr = (0o100644 & 0xFFFF) << 16
                us_info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(us_info, _UPDATER_SCRIPT.encode("utf-8"))
        return output_zip
