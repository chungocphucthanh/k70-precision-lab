"""AI-ready analysis bundle (JSON) and compact Markdown report exporter."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lab.discovery import DeviceCapabilities, StockBaseline
from lab.konabess_audit import KonabessAuditReport, KonabessLevelResult
from lab.optimizer import MultiObjectiveOptimizer, TrialResult
from lab.validator import SoakValidationResult, SoakValidator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_num(val: float | int | None, fmt: str = ".2f", suffix: str = "") -> str:
    if val is None:
        return "NA"
    return f"{format(val, fmt)}{suffix}"


class ReportExporter:
    """Aggregates run artifacts into ``ai_analysis_bundle.json`` and ``ai_analysis_report.md``."""

    def __init__(self, runs_dir: Path = Path("runs"), study_name: str = "k70p_express") -> None:
        self.runs_dir = runs_dir
        self.study_name = study_name

    def _load_capabilities(self) -> DeviceCapabilities | None:
        path = self.runs_dir / "capabilities.json"
        if not path.exists():
            return None
        return DeviceCapabilities.model_validate_json(path.read_text(encoding="utf-8"))

    def _load_baseline(self) -> StockBaseline | None:
        path = self.runs_dir / "stock_baseline.json"
        if not path.exists():
            return None
        return StockBaseline.model_validate_json(path.read_text(encoding="utf-8"))

    def _load_konabess(self) -> KonabessAuditReport | None:
        path = self.runs_dir / "konabess_audit.json"
        if not path.exists():
            return None
        return KonabessAuditReport.load(path)

    def _load_soak(self) -> list[SoakValidationResult]:
        path = self.runs_dir / "soak_results.json"
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [SoakValidationResult.model_validate(item) for item in raw]

    def _load_trials(self) -> list[TrialResult]:
        db_path = self.runs_dir / f"{self.study_name}.db"
        if db_path.exists():
            try:
                return MultiObjectiveOptimizer.load_study_results(db_path, self.study_name)
            except Exception:
                pass

        trials_dir = self.runs_dir / f"{self.study_name}_trials"
        if not trials_dir.exists():
            return []
        out: list[TrialResult] = []
        for fp in sorted(trials_dir.glob("trial_*.json")):
            try:
                out.append(TrialResult.model_validate_json(fp.read_text(encoding="utf-8")))
            except Exception:
                continue
        return sorted(out, key=lambda t: t.trial_id)

    def build_bundle(
        self,
        *,
        caps: DeviceCapabilities | None = None,
        baseline: StockBaseline | None = None,
        konabess: KonabessAuditReport | None = None,
        trials: list[TrialResult] | None = None,
        soak_results: list[SoakValidationResult] | None = None,
    ) -> dict[str, Any]:
        """Build compact structured JSON bundle without raw CSV blobs."""
        caps_obj = caps if caps is not None else self._load_capabilities()
        base_obj = baseline if baseline is not None else self._load_baseline()
        kb_obj = konabess if konabess is not None else self._load_konabess()
        trial_list = trials if trials is not None else self._load_trials()
        soak_list = soak_results if soak_results is not None else self._load_soak()

        valid_trials = [
            t
            for t in trial_list
            if t.invalid_reason is None
            and not t.aborted_by_safety
            and t.perfetto.invalid_reason is None
        ]
        pareto_trials = SoakValidator._is_pareto_non_dominated(valid_trials) if valid_trials else []
        pareto_ids = [t.trial_id for t in pareto_trials]

        return {
            "schema_version": "1.0.0",
            "exported_at": _utc_now_iso(),
            "capabilities": caps_obj.model_dump() if caps_obj is not None else None,
            "stock_baseline": base_obj.model_dump() if base_obj is not None else None,
            "konabess_audit": kb_obj.model_dump() if kb_obj is not None else None,
            "express": {
                "study_name": self.study_name,
                "total_trials": len(trial_list),
                "valid_trials": len(valid_trials),
                "pareto_trial_ids": pareto_ids,
                "trials": [t.model_dump() for t in trial_list],
            },
            "soak_results": [s.model_dump() for s in soak_list],
        }

    def render_markdown(self, bundle: dict[str, Any]) -> str:
        """Render a concise, AI-ready Markdown analysis report from ``bundle``."""
        lines: list[str] = [
            "# K70P Precision Tuning Lab — AI Analysis Report",
            "",
            f"- **Exported At:** `{bundle.get('exported_at', 'unknown')}`",
            f"- **Schema Version:** `{bundle.get('schema_version', '1.0.0')}`",
            "",
        ]

        caps_raw = bundle.get("capabilities")
        if caps_raw:
            caps = DeviceCapabilities.model_validate(caps_raw)
            lines.extend(
                [
                    "## 1. Hardware & Sensor Calibration",
                    "",
                    f"- **Device:** `{caps.device_model}` (`{caps.soc}` · Android SDK `{caps.android_sdk}` · Kernel `{caps.kernel_release}`)",
                    f"- **ADB Serial:** `{caps.device_serial}`",
                    f"- **Power Calibration:** `sign={caps.power_calibration.current_sign}`, `idle={caps.power_calibration.verified_idle_power_w:.3f} W`",
                    f"- **Thermal Zones:** batt=`{caps.thermal_zones.battery.type}` (`{caps.thermal_zones.battery.zone_path}`), "
                    f"skin=`{caps.thermal_zones.skin.type}` (`{caps.thermal_zones.skin.zone_path}`), "
                    f"soc=`{caps.thermal_zones.soc.type}` (`{caps.thermal_zones.soc.zone_path}`)",
                    f"- **GPU Paths:** busy=`{caps.gpu.busy_path or 'NA'}`, bus_freq=`{caps.gpu.bus_freq_path or 'NA'}`, direction=`{caps.gpu.freq_direction}`",
                    "",
                    "### CPU Clusters",
                    "| Policy | CPUs | Available Frequencies (MHz) |",
                    "|---|---|---|",
                ]
            )
            for pol_name in sorted(caps.cpu_policies):
                pol = caps.cpu_policies[pol_name]
                mhz_str = ", ".join(str(f // 1000) for f in pol.scaling_available_frequencies)
                lines.append(f"| `{pol_name}` | `{pol.affected_cpus}` | {mhz_str} |")

            lines.extend(
                [
                    "",
                    "### GPU Powerlevels",
                    "| PwrLevel | Freq (MHz) | Freq (Hz) |",
                    "|---:|---:|---:|",
                ]
            )
            for lvl in sorted(caps.gpu.pwrlevel_table, key=lambda x: x.pwrlevel):
                lines.append(f"| {lvl.pwrlevel} | {lvl.freq_mhz} | {lvl.freq_hz} |")
            lines.append("")

        kb_raw = bundle.get("konabess_audit")
        if kb_raw:
            kb = KonabessAuditReport.model_validate(kb_raw)
            lines.extend(
                [
                    "## 2. Konabess GPU V/F Audit",
                    "",
                    f"- **Audited At:** `{kb.audited_at}` · **dmesg Marker:** `{kb.dmesg_start_marker}`",
                    "",
                    "| Pwr | Target MHz | Actual MHz | Adh% | GPU Busy% | Bus MHz | Avg FPS | 1% Low | 0.1% Low | P99 ms | CV | Power Med±Std W | FPS/W | T_batt Start→Peak | dT/dt | T_soc Peak | CPU Avg MHz | Volt mV | Status & Flags |",
                    "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|",
                ]
            )
            for r in kb.levels:
                lines.append(self._format_konabess_row(r))

            lines.extend(["", "### dmesg Faults & Warnings"])
            any_faults = False
            for r in kb.levels:
                if r.dmesg_faults:
                    any_faults = True
                    lines.append(f"- **pwrlevel {r.pwrlevel} ({r.freq_mhz} MHz):**")
                    for flt in r.dmesg_faults:
                        lines.append(f"  - `{flt}`")
            if not any_faults:
                lines.append("- None detected (`dmesg` clean across all swept levels).")

            lines.extend(["", "### Preliminary V/F Knee & bus_min Analysis"])
            if kb.vf_knee_levels:
                for knee in kb.vf_knee_levels:
                    lines.append(
                        f"- **Knee pwrlevel {knee['pwrlevel']} ({knee['freq_mhz']} MHz):** "
                        f"`{knee['fps_per_watt']} FPS/W`, avg `{knee['avg_fps']} FPS` @ `{knee['avg_power_w']} W` — {knee['reason']}"
                    )
            else:
                lines.append("- No stable V/F knee identified.")

            if kb.bus_min_anomalies:
                for anom in kb.bus_min_anomalies:
                    lines.append(
                        f"- **bus_min Warning pwrlevel {anom['pwrlevel']} ({anom['freq_mhz']} MHz):** {anom['reason']}"
                    )
            else:
                lines.append("- No `bus_min` power anomalies detected.")
            lines.append("")

        base_raw = bundle.get("stock_baseline")
        if base_raw:
            base = StockBaseline.model_validate(base_raw)
            lines.extend(["## 3. Stock Baseline", ""])
            if base.baseline_metrics is not None:
                pm = base.baseline_metrics.perfetto
                tm = base.baseline_metrics.telemetry
                p_med = tm.power_median_w if tm.power_median_w > 0 else tm.avg_power_w
                lines.extend(
                    [
                        f"- **Avg FPS:** `{pm.avg_fps:.2f}` | **1% Low:** `{pm.low_1pct_fps:.2f}` | "
                        f"**0.1% Low:** `{pm.low_0_1pct_fps:.2f}` | **P99:** `{pm.p99_frame_ms:.2f} ms` | **CV:** `{pm.frametime_cv:.3f}`",
                        f"- **Power:** `{p_med:.2f}±{tm.power_std_w:.2f} W` | **T_batt:** `{tm.t_batt_start_c:.1f}→{tm.t_batt_peak_c:.1f}°C` "
                        f"| **dT/dt:** `{tm.dt_batt_dt_c_per_min:+.3f}°C/min` | **Override:** `{tm.daemon_override_pct:.1f}%`",
                    ]
                )
            else:
                lines.append("- Sysfs baseline snapshot captured (`baseline_metrics` not recorded).")
            lines.append("")

        express_raw = bundle.get("express") or {}
        trials_raw = express_raw.get("trials") or []
        if trials_raw:
            pareto_ids = set(express_raw.get("pareto_trial_ids") or [])
            trials_objs = [TrialResult.model_validate(t) for t in trials_raw]
            pareto_list = [t for t in trials_objs if t.trial_id in pareto_ids]
            show_list = pareto_list or trials_objs[:10]
            lines.extend(
                [
                    "## 4. Express Optuna Pareto Trials",
                    "",
                    f"- **Study:** `{express_raw.get('study_name')}` — `{express_raw.get('valid_trials')}/{express_raw.get('total_trials')}` valid trials, `{len(pareto_ids)}` Pareto optimal.",
                    "",
                    "| Trial | Pareto | PerfScore | Avg FPS | 1% Low | Power Med±Std W | dT/dt | Peak Batt C | Override% | GPU PwrLvl | P7 MHz | Flags |",
                    "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
                ]
            )
            for t in show_list:
                p_med = t.telemetry.power_median_w if t.telemetry.power_median_w > 0 else t.telemetry.avg_power_w
                flags = ",".join(t.perfetto.data_quality_flags) if t.perfetto.data_quality_flags else "ok"
                p7_mhz = int(t.params.get("p7_max_khz", 0)) // 1000
                lines.append(
                    f"| {t.trial_id} | {'YES' if t.trial_id in pareto_ids else 'no'} | {t.perf_score:.4f} | "
                    f"{t.perfetto.avg_fps:.2f} | {t.perfetto.low_1pct_fps:.2f} | {p_med:.2f}±{t.telemetry.power_std_w:.2f} | "
                    f"{t.telemetry.dt_batt_dt_c_per_min:+.3f} | {t.telemetry.t_batt_peak_c:.1f} | {t.telemetry.daemon_override_pct:.1f}% | "
                    f"{t.params.get('gpu_max_pwrlevel', 'NA')} | {p7_mhz} | `{flags}` |"
                )
            lines.append("")

        soak_raw = bundle.get("soak_results") or []
        if soak_raw:
            soak_objs = [SoakValidationResult.model_validate(s) for s in soak_raw]
            lines.extend(
                [
                    "## 5. Tier-2 Sustained Soak Validation",
                    "",
                    "| Candidate | Passed | Early FPS | Late FPS | Drop % | Tail dT/dt | Peak Batt C | Avg Power W | Override % | Failure Reasons |",
                    "|---|:---:|---:|---:|---:|---:|---:|---:|---:|---|",
                ]
            )
            for s in soak_objs:
                reasons = "; ".join(s.failure_reasons) if s.failure_reasons else "ok"
                lines.append(
                    f"| `{s.candidate_name}` | {'PASS' if s.passed else 'FAIL'} | {s.avg_fps_early:.2f} | "
                    f"{s.avg_fps_late:.2f} | {s.throttle_drop_pct:.2f}% | {s.tail_dT_dt:+.3f} | "
                    f"{s.t_batt_peak_c:.1f} | {s.avg_power_w:.2f} | {s.daemon_override_pct:.1f}% | {reasons} |"
                )
            lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _format_konabess_row(r: KonabessLevelResult) -> str:
        p_med = r.power_median_w if r.power_median_w > 0 else r.avg_power_w
        cpu_str = (
            "/".join(
                f"{k.replace('policy', 'p')}:{int(round(v))}"
                for k, v in sorted(r.cpu_mean_mhz.items())
            )
            if r.cpu_mean_mhz
            else "NA"
        )
        flags = list(r.data_quality_flags)
        if r.bus_min_anomaly_warning and "BUS_MIN_ANOMALY" not in flags:
            flags.append("BUS_MIN_ANOMALY")
        if r.invalid_reason:
            flags.append(r.invalid_reason)
        status_flags = r.stability_status if not flags else f"{r.stability_status} ({', '.join(flags)})"
        return (
            f"| {r.pwrlevel} | {r.freq_mhz} | {_fmt_num(r.actual_gpu_mean_mhz, '.0f')} | "
            f"{_fmt_num(r.freq_adherence_pct, '.1f', '%')} | {_fmt_num(r.gpu_busy_mean_pct, '.1f', '%')} | "
            f"{_fmt_num(r.gpu_bus_mean_mhz, '.0f')} | {r.avg_fps:.2f} | {r.low_1pct_fps:.2f} | "
            f"{r.low_0_1pct_fps:.2f} | {r.p99_frame_ms:.2f} | {r.frametime_cv:.3f} | "
            f"{p_med:.2f}±{r.power_std_w:.2f} | {r.fps_per_watt:.2f} | "
            f"{r.t_batt_start_c:.1f}→{r.t_batt_peak_c:.1f} | {r.dt_dt_c_per_min:+.3f} | "
            f"{r.t_soc_peak_c:.1f} | `{cpu_str}` | {_fmt_num(r.batt_voltage_mean_mv, '.0f')} | {status_flags} |"
        )

    def export(
        self,
        *,
        bundle_path: Path | None = None,
        markdown_path: Path | None = None,
        caps: DeviceCapabilities | None = None,
        baseline: StockBaseline | None = None,
        konabess: KonabessAuditReport | None = None,
        trials: list[TrialResult] | None = None,
        soak_results: list[SoakValidationResult] | None = None,
    ) -> tuple[Path, Path]:
        """Export both ``ai_analysis_bundle.json`` and ``ai_analysis_report.md``."""
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        out_bundle = bundle_path or (self.runs_dir / "ai_analysis_bundle.json")
        out_md = markdown_path or (self.runs_dir / "ai_analysis_report.md")

        bundle = self.build_bundle(
            caps=caps,
            baseline=baseline,
            konabess=konabess,
            trials=trials,
            soak_results=soak_results,
        )
        out_bundle.parent.mkdir(parents=True, exist_ok=True)
        out_bundle.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8", newline="\n")

        md_text = self.render_markdown(bundle)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8", newline="\n")
        return out_bundle, out_md


def export_ai_reports(
    runs_dir: Path = Path("runs"),
    bundle_path: Path | None = None,
    markdown_path: Path | None = None,
    study_name: str = "k70p_express",
) -> tuple[Path, Path]:
    """Convenience entrypoint exporting AI analysis JSON bundle and Markdown report."""
    exporter = ReportExporter(runs_dir=runs_dir, study_name=study_name)
    return exporter.export(bundle_path=bundle_path, markdown_path=markdown_path)


__all__ = ["ReportExporter", "export_ai_reports"]
