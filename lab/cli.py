"""Rich + Typer CLI for K70P Precision Tuning Lab & APatch Runtime."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from lab import K70PLabError
from lab.adb_bridge import AdbBridge
from lab.cooldown_gate import CooldownConfig, CooldownGate
from lab.discovery import BaselineMetrics, DeviceCapabilities, DeviceDiscovery, StockBaseline
from lab.konabess_audit import KonabessAuditReport, KonabessAuditor
from lab.optimizer import MultiObjectiveOptimizer, OptimizationConfig, TrialResult
from lab.perfetto_runner import PerfettoConfig, PerfettoRunner
from lab.preflight import PreflightChecker
from lab.profile_compiler import DEFAULT_GAME_PACKAGES, ProfileCompiler
from lab.report_exporter import export_ai_reports
from lab.safety import SafetyGuard, SafetyThresholds
from lab.telemetry_stream import TelemetryStream
from lab.validator import SoakValidationConfig, SoakValidationResult, SoakValidator

app = typer.Typer(
    name="lab",
    help="K70P (SM8650) Precision Tuning Lab & Lean APatch Runtime CLI",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
console = Console()


def _load_caps_and_baseline(
    caps_path: Path,
    baseline_path: Path,
) -> tuple[DeviceCapabilities, StockBaseline]:
    if not caps_path.exists():
        raise typer.BadParameter(f"Capabilities file not found: {caps_path}. Run 'lab baseline' first.")
    if not baseline_path.exists():
        raise typer.BadParameter(f"Stock baseline file not found: {baseline_path}. Run 'lab baseline' first.")
    caps = DeviceCapabilities.model_validate_json(caps_path.read_text(encoding="utf-8"))
    baseline = StockBaseline.model_validate_json(baseline_path.read_text(encoding="utf-8"))
    return caps, baseline


def _render_preflight_table(report: Any) -> Table:
    table = Table(title=f"Preflight Doctor — {report.device_serial}", show_header=True)
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Detail")
    for name, passed in report.checks.items():
        badge = "[green]PASS[/green]" if passed else "[red]FAIL[/red]"
        detail = ""
        if name == "adb_root":
            detail = f"uid={report.root_uid}"
        elif name == "battery_discharging":
            detail = str(report.battery_status or "")
        elif name == "battery_capacity":
            detail = f"{report.battery_pct}%" if report.battery_pct is not None else ""
        elif name == "battery_temp":
            detail = f"{report.battery_temp_c:.1f} C" if report.battery_temp_c is not None else ""
        elif name == "no_conflicting_modules":
            detail = ", ".join(report.conflicting_modules) if report.conflicting_modules else "clean"
        table.add_row(name, badge, detail)
    return table


def _run_doctor(
    serial: str | None = None,
    max_batt_temp: float = 40.0,
    min_batt_pct: int = 40,
    require_screen_on: bool = True,
    allow_conflicting: bool = False,
    skip_discovery: bool = False,
    capabilities_out: Path | None = None,
) -> None:
    adb = AdbBridge(serial=serial)
    try:
        checker = PreflightChecker(adb)
        report = checker.run_all(
            require_screen_on=require_screen_on,
            max_start_batt_temp_c=max_batt_temp,
            min_batt_pct=min_batt_pct,
            allow_conflicting_modules=allow_conflicting,
            raise_on_error=False,
        )
        console.print(_render_preflight_table(report))
        for warn in report.warnings:
            console.print(f"[yellow]WARN:[/yellow] {warn}")
        for err in report.errors:
            console.print(f"[red]ERROR:[/red] {err}")

        if report.ok and not skip_discovery:
            disc = DeviceDiscovery(adb)
            caps = disc.discover_capabilities(verify_idle_power=True)
            if capabilities_out is not None:
                disc.save_capabilities(caps, capabilities_out)
                console.print(f"[green]Saved capabilities:[/green] {capabilities_out}")
            summary = Table(title=f"Hardware Discovery — {caps.device_model} ({caps.soc})")
            summary.add_column("Subsystem", style="cyan")
            summary.add_column("Details")
            for pol_name, pol in sorted(caps.cpu_policies.items()):
                summary.add_row(
                    pol_name,
                    f"cpus={pol.affected_cpus} freqs={pol.scaling_available_frequencies[0]}..{pol.scaling_available_frequencies[-1]} kHz",
                )
            gpu_freqs = [f"{lvl.pwrlevel}:{lvl.freq_mhz}MHz" for lvl in caps.gpu.pwrlevel_table]
            summary.add_row("gpu", f"{caps.gpu.freq_direction} [{', '.join(gpu_freqs)}]")
            summary.add_row(
                "thermal",
                f"batt={caps.thermal_zones.battery.type}, skin={caps.thermal_zones.skin.type}, soc={caps.thermal_zones.soc.type}",
            )
            summary.add_row(
                "power",
                f"sign={caps.power_calibration.current_sign}, idle={caps.power_calibration.verified_idle_power_w:.2f}W",
            )
            console.print(summary)

        if not report.ok:
            raise typer.Exit(code=1)
    except K70PLabError as exc:
        console.print(f"[red]Doctor failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


@app.command()
def doctor(
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial (e.g. 192.168.1.50:5555)"),
    max_batt_temp: float = typer.Option(40.0, "--max-batt-temp", help="Max starting battery temperature (C)"),
    min_batt_pct: int = typer.Option(40, "--min-batt-pct", help="Minimum battery percentage required"),
    require_screen_on: bool = typer.Option(True, "--screen-on/--no-screen-on", help="Require display awake"),
    allow_conflicting: bool = typer.Option(False, "--allow-conflicting", help="Warn instead of fail on conflicting modules"),
    skip_discovery: bool = typer.Option(False, "--skip-discovery", help="Skip sysfs capability probing"),
    capabilities_out: Path | None = typer.Option(None, "--capabilities-out", help="Optional path to save discovered capabilities.json"),
) -> None:
    """Run device preflight checks (Wi-Fi ADB, root, battery, modules) and hardware discovery summary."""
    _run_doctor(
        serial=serial,
        max_batt_temp=max_batt_temp,
        min_batt_pct=min_batt_pct,
        require_screen_on=require_screen_on,
        allow_conflicting=allow_conflicting,
        skip_discovery=skip_discovery,
        capabilities_out=capabilities_out,
    )


def _print_konabess_step_line(r: Any) -> None:
    p_med = r.power_median_w if getattr(r, "power_median_w", 0.0) > 0 else r.avg_power_w
    act = f"{r.actual_gpu_mean_mhz:.0f}" if r.actual_gpu_mean_mhz is not None else "NA"
    busy = f"{r.gpu_busy_mean_pct:.0f}%" if r.gpu_busy_mean_pct is not None else "NA"
    flags = ",".join(r.data_quality_flags) if r.data_quality_flags else "ok"
    dmesg_st = f"FAULT({len(r.dmesg_faults)})" if r.dmesg_faults else "clean"
    console.print(
        f"[cyan]Step pwr={r.pwrlevel}/{r.freq_mhz}MHz[/cyan] | "
        f"actual={act}MHz | busy={busy} | "
        f"fps={r.avg_fps:.1f} (1%={r.low_1pct_fps:.1f}) | "
        f"pwr={p_med:.2f}W ({r.fps_per_watt:.2f} FPS/W) | "
        f"T_batt={r.t_batt_start_c:.1f}->{r.t_batt_peak_c:.1f}C | "
        f"dmesg={dmesg_st} | flags={flags}"
    )


def _print_trial_line(r: TrialResult) -> None:
    p_med = r.telemetry.power_median_w if r.telemetry.power_median_w > 0 else r.telemetry.avg_power_w
    flags = ",".join(r.perfetto.data_quality_flags) if r.perfetto.data_quality_flags else "ok"
    gpu_lvl = r.params.get("gpu_max_pwrlevel", "NA")
    p7_mhz = int(r.params.get("p7_max_khz", 0)) // 1000
    console.print(
        f"[cyan]Trial {r.trial_id}[/cyan] (gpu_lvl={gpu_lvl}, p7={p7_mhz}MHz) | "
        f"score={r.perf_score:.3f} | fps={r.perfetto.avg_fps:.1f} (1%={r.perfetto.low_1pct_fps:.1f}) | "
        f"pwr={p_med:.2f}W | T_batt={r.telemetry.t_batt_start_c:.1f}->{r.telemetry.t_batt_peak_c:.1f}C | "
        f"flags={flags}"
    )


def _auto_export_reports(runs_dir: Path, study_name: str = "k70p_express") -> None:
    try:
        b_path, m_path = export_ai_reports(runs_dir=runs_dir, study_name=study_name)
        console.print(f"[green]Exported AI bundle:[/green] {b_path}")
        console.print(f"[green]Exported AI report:[/green] {m_path}")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]WARN: Failed to auto-export AI report:[/yellow] {exc}")


@app.command(name="konabess-audit")
def konabess_audit(
    target_package: str = typer.Option("com.miHoYo.GenshinImpact", "--target-package", "-p", help="Target game package"),
    step_duration: float | None = typer.Option(None, "--step-duration", help="Duration per GPU pwrlevel step (default 45s, or 35s with --fast)"),
    warmup: float | None = typer.Option(None, "--warmup", help="Warmup seconds discarded per step (default 5s, or 10s with --fast)"),
    fast: bool = typer.Option(False, "--fast", help="Fast audit preset (6 representative gaming levels, 35s step / 10s warmup)"),
    order: Literal["ascending", "descending"] = typer.Option("ascending", "--order", help="Frequency sweep order: ascending (low->high) or descending"),
    levels: str | None = typer.Option(None, "--levels", help="Comma-separated KGSL pwrlevels to sweep (e.g. 7,6,4,2,1,0)"),
    no_auto_home: bool = typer.Option(False, "--no-auto-home", help="Disable conditional Auto-Home during thermal cooldown"),
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities", help="Path to capabilities.json"),
    baseline: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline", help="Optional path to stock_baseline.json"),
    output: Path = typer.Option(Path("runs/konabess_audit.json"), "--output", "-o", help="Output konabess_audit.json path"),
    stop_on_fault: bool = typer.Option(False, "--stop-on-fault", help="Stop sweep immediately on first GPU fault"),
    max_batt_temp: float = typer.Option(45.5, "--max-batt-temp", help="Safety abort battery temperature (C)"),
    max_skin_temp: float | None = typer.Option(65.0, "--max-skin-temp", help="Safety abort skin/board sensor temperature (C)"),
    max_soc_temp: float = typer.Option(90.0, "--max-soc-temp", help="Safety abort SoC temperature (C)"),
    cooldown_batt: float = typer.Option(36.5, "--cooldown-batt", help="Target battery cooldown temperature (C)"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Audit each Konabess GPU powerlevel individually for V/F efficiency, dmesg faults, and bus_min anomalies."""
    eff_step_duration = step_duration if step_duration is not None else (35.0 if fast else 45.0)
    eff_warmup = warmup if warmup is not None else (10.0 if fast else 5.0)
    parsed_levels: list[int] | None = None
    if levels:
        try:
            parsed_levels = [int(tok.strip()) for tok in levels.split(",") if tok.strip()]
        except ValueError as exc:
            raise typer.BadParameter(f"Invalid --levels list {levels!r}: {exc}") from exc

    adb = AdbBridge(serial=serial)
    try:
        if capabilities.exists():
            caps = DeviceCapabilities.model_validate_json(capabilities.read_text(encoding="utf-8"))
        else:
            caps = DeviceDiscovery(adb).discover_capabilities(verify_idle_power=True)
            DeviceDiscovery(adb).save_capabilities(caps, capabilities)

        base_obj = (
            StockBaseline.model_validate_json(baseline.read_text(encoding="utf-8"))
            if baseline.exists()
            else None
        )
        thresholds = SafetyThresholds(
            max_batt_c=max_batt_temp,
            max_skin_c=max_skin_temp,
            max_soc_c=max_soc_temp,
        )
        safety = SafetyGuard(adb=adb, caps=caps, baseline=base_obj, thresholds=thresholds)
        cooldown = CooldownGate(
            adb=adb,
            caps=caps,
            config=CooldownConfig(
                target_batt_c=cooldown_batt,
                auto_home=not no_auto_home,
                target_package=target_package,
            ),
        )
        auditor = KonabessAuditor(
            adb=adb,
            caps=caps,
            telemetry_cls=TelemetryStream,
            perfetto_runner=PerfettoRunner(adb=adb),
            safety=safety,
            cooldown=cooldown,
            baseline=base_obj,
        )
        report = auditor.run_audit(
            target_package=target_package,
            step_duration_s=eff_step_duration,
            warmup_s=eff_warmup,
            output_dir=output.parent / "konabess_traces",
            stop_on_fault=stop_on_fault,
            order=order,
            levels=parsed_levels,
            fast=fast,
            on_step_complete=_print_konabess_step_line,
        )
        report.save(output)

        table = Table(title="Konabess GPU V/F Audit")
        table.add_column("PwrLevel", justify="right")
        table.add_column("MHz", justify="right")
        table.add_column("Actual", justify="right")
        table.add_column("Adh%", justify="right")
        table.add_column("Busy%", justify="right")
        table.add_column("Avg FPS", justify="right")
        table.add_column("1% Low", justify="right")
        table.add_column("Med Power (W)", justify="right")
        table.add_column("FPS/W", justify="right")
        table.add_column("Status")
        table.add_column("Flags")
        for lvl in report.levels:
            status_style = "green" if lvl.stability_status == "STABLE" else "red"
            p_med = lvl.power_median_w if lvl.power_median_w > 0 else lvl.avg_power_w
            flags = list(lvl.data_quality_flags)
            if lvl.bus_min_anomaly_warning:
                flags.append("BUS_MIN")
            table.add_row(
                str(lvl.pwrlevel),
                str(lvl.freq_mhz),
                f"{lvl.actual_gpu_mean_mhz:.0f}" if lvl.actual_gpu_mean_mhz is not None else "NA",
                f"{lvl.freq_adherence_pct:.1f}%" if lvl.freq_adherence_pct is not None else "NA",
                f"{lvl.gpu_busy_mean_pct:.0f}%" if lvl.gpu_busy_mean_pct is not None else "NA",
                f"{lvl.avg_fps:.1f}",
                f"{lvl.low_1pct_fps:.1f}",
                f"{p_med:.2f}",
                f"{lvl.fps_per_watt:.2f}",
                f"[{status_style}]{lvl.stability_status}[/{status_style}]",
                ", ".join(flags) if flags else "ok",
            )
        console.print(table)
        console.print(f"[green]Saved audit report:[/green] {output}")
        _auto_export_reports(output.parent)
    except K70PLabError as exc:
        console.print(f"[red]Konabess audit failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


@app.command()
def baseline(
    target_package: str = typer.Option("com.miHoYo.GenshinImpact", "--target-package", "-p", help="Target game package"),
    duration: float = typer.Option(30.0, "--duration", help="Baseline capture duration (seconds)"),
    warmup: float = typer.Option(5.0, "--warmup", help="Warmup seconds discarded"),
    capabilities_out: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities-out", help="Output capabilities.json"),
    baseline_out: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline-out", help="Output stock_baseline.json"),
    skip_metrics: bool = typer.Option(False, "--skip-metrics", help="Capture sysfs snapshot only without Perfetto run"),
    skip_preflight: bool = typer.Option(False, "--skip-preflight", help="Skip preflight checks"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Capture capabilities.json and immutable stock_baseline.json snapshot."""
    adb = AdbBridge(serial=serial)
    try:
        if not skip_preflight:
            PreflightChecker(adb).run_all(raise_on_error=True)

        disc = DeviceDiscovery(adb)
        caps = disc.discover_capabilities(verify_idle_power=True)
        disc.save_capabilities(caps, capabilities_out)

        bm: BaselineMetrics | None = None
        if not skip_metrics:
            stream = TelemetryStream(adb, caps)
            runner = PerfettoRunner(adb=adb)
            trace_path = baseline_out.parent / "baseline.pftrace"
            stream.start()
            try:
                perf_metrics = runner.run_and_analyze(
                    PerfettoConfig(
                        duration_ms=int(duration * 1000),
                        warmup_s=warmup,
                        target_package=target_package,
                    ),
                    trace_path,
                )
            finally:
                samples = stream.stop()
            tele_summary = TelemetryStream.summarize(samples, warmup_s=warmup)
            bm = BaselineMetrics(perfetto=perf_metrics, telemetry=tele_summary)

        stock = disc.capture_stock_baseline(caps, baseline_metrics=bm)
        disc.save_stock_baseline(stock, baseline_out)
        console.print(Panel(f"Saved:\n- {capabilities_out}\n- {baseline_out}", title="Baseline Captured"))
        _auto_export_reports(baseline_out.parent)
    except K70PLabError as exc:
        console.print(f"[red]Baseline capture failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


def _run_express(
    target_package: str = "com.miHoYo.GenshinImpact",
    trials: int = 30,
    study_name: str = "k70p_express",
    storage: Path = Path("runs/k70p_express.db"),
    sampler: Literal["nsga2", "tpe"] = "nsga2",
    resume: bool = True,
    duration: float = 30.0,
    warmup: float = 5.0,
    fps_target: float = 60.0,
    target_temp: float = 44.5,
    core_knobs_only: bool = False,
    cooldown_batt: float = 36.5,
    no_auto_home: bool = False,
    capabilities: Path = Path("runs/capabilities.json"),
    baseline_path: Path = Path("runs/stock_baseline.json"),
    konabess_audit_path: Path | None = Path("runs/konabess_audit.json"),
    serial: str | None = None,
) -> None:
    caps, base_obj = _load_caps_and_baseline(capabilities, baseline_path)
    unsafe_levels: list[int] = []
    if konabess_audit_path is not None and konabess_audit_path.exists():
        kb = KonabessAuditReport.load(konabess_audit_path)
        unsafe_levels = [
            lvl.pwrlevel
            for lvl in kb.levels
            if lvl.stability_status != "STABLE" or lvl.bus_min_anomaly_warning
        ]

    adb = AdbBridge(serial=serial)
    try:
        safety = SafetyGuard(adb=adb, caps=caps, baseline=base_obj)
        cooldown = CooldownGate(
            adb=adb,
            caps=caps,
            config=CooldownConfig(
                target_batt_c=cooldown_batt,
                auto_home=not no_auto_home,
                target_package=target_package,
            ),
        )
        opt = MultiObjectiveOptimizer(
            adb=adb,
            caps=caps,
            baseline=base_obj,
            safety=safety,
            cooldown=cooldown,
            telemetry_cls=TelemetryStream,
            perfetto_runner=PerfettoRunner(adb=adb),
        )
        cfg = OptimizationConfig(
            study_name=study_name,
            storage_path=storage,
            sampler=sampler,
            n_trials=trials,
            resume=resume,
            target_package=target_package,
            duration_s=duration,
            warmup_s=warmup,
            fps_target=fps_target,
            target_temp_c=target_temp,
            core_knobs_only=core_knobs_only,
            unsafe_gpu_levels=unsafe_levels,
        )
        results = opt.optimize(config=cfg, on_trial_complete=_print_trial_line)
        valid_count = sum(1 for r in results if r.invalid_reason is None and not r.aborted_by_safety)
        console.print(
            f"[green]Study '{study_name}' complete:[/green] {len(results)} total trials ({valid_count} valid) in {storage}"
        )
        _auto_export_reports(storage.parent, study_name=study_name)
    except K70PLabError as exc:
        console.print(f"[red]Express optimization failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


@app.command()
def express(
    target_package: str = typer.Option("com.miHoYo.GenshinImpact", "--target-package", "-p", help="Target game package"),
    trials: int | None = typer.Option(None, "--trials", "-n", help="Number of Optuna trials (default 30, or 12 with --fast)"),
    study_name: str = typer.Option("k70p_express", "--study-name", help="Optuna study name"),
    storage: Path = typer.Option(Path("runs/k70p_express.db"), "--storage", help="SQLite study DB path"),
    sampler: Literal["nsga2", "tpe"] = typer.Option("nsga2", "--sampler", help="Optuna sampler (nsga2 or tpe)"),
    resume: bool = typer.Option(True, "--resume/--no-resume", help="Resume existing SQLite study if present"),
    duration: float | None = typer.Option(None, "--duration", help="Trial capture duration (default 30s, or 40s with --fast)"),
    warmup: float | None = typer.Option(None, "--warmup", help="Warmup seconds discarded (default 5s, or 10s with --fast)"),
    fast: bool = typer.Option(False, "--fast", help="Fast tuning preset (12 trials, 40s/10s warmup, core-knobs-only)"),
    core_knobs_only: bool = typer.Option(False, "--core-knobs-only", help="Tune only top-5 high-ROI knobs (p7, p2, p5, gpu, uclamp)"),
    cooldown_batt: float = typer.Option(36.5, "--cooldown-batt", help="Target battery cooldown temperature (C)"),
    no_auto_home: bool = typer.Option(False, "--no-auto-home", help="Disable conditional Auto-Home during thermal cooldown"),
    fps_target: float = typer.Option(60.0, "--fps-target", help="Target FPS for PerfScore normalization"),
    target_temp: float = typer.Option(44.5, "--target-temp", help="Battery thermal penalty threshold (C)"),
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities", help="Path to capabilities.json"),
    baseline_path: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline", help="Path to stock_baseline.json"),
    konabess_audit_path: Path | None = typer.Option(Path("runs/konabess_audit.json"), "--konabess-audit", help="Optional Konabess audit JSON to exclude unstable GPU levels"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Run multi-objective Optuna tuning (NSGA-II / TPE) with SQLite resume."""
    eff_trials = trials if trials is not None else (12 if fast else 30)
    eff_duration = duration if duration is not None else (40.0 if fast else 30.0)
    eff_warmup = warmup if warmup is not None else (10.0 if fast else 5.0)
    eff_core_only = core_knobs_only or fast
    _run_express(
        target_package=target_package,
        trials=eff_trials,
        study_name=study_name,
        storage=storage,
        sampler=sampler,
        resume=resume,
        duration=eff_duration,
        warmup=eff_warmup,
        fps_target=fps_target,
        target_temp=target_temp,
        core_knobs_only=eff_core_only,
        cooldown_batt=cooldown_batt,
        no_auto_home=no_auto_home,
        capabilities=capabilities,
        baseline_path=baseline_path,
        konabess_audit_path=konabess_audit_path,
        serial=serial,
    )


@app.command()
def soak(
    target_package: str = typer.Option("com.miHoYo.GenshinImpact", "--target-package", "-p", help="Target game package"),
    duration: float | None = typer.Option(None, "--duration", help="Soak duration in seconds (default 900s, or 300s with --fast)"),
    warmup: float | None = typer.Option(None, "--warmup", help="Warmup seconds discarded (default 30s, or 15s with --fast)"),
    fast: bool = typer.Option(False, "--fast", help="Fast soak preset (300s duration, Top-2 Pareto + Stock)"),
    cooldown_batt: float = typer.Option(36.5, "--cooldown-batt", help="Target battery cooldown temperature (C)"),
    no_auto_home: bool = typer.Option(False, "--no-auto-home", help="Disable conditional Auto-Home during thermal cooldown"),
    study_name: str = typer.Option("k70p_express", "--study-name", help="Optuna study name"),
    storage: Path = typer.Option(Path("runs/k70p_express.db"), "--storage", help="SQLite study DB path"),
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities", help="Path to capabilities.json"),
    baseline_path: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline", help="Path to stock_baseline.json"),
    output: Path = typer.Option(Path("runs/soak_results.json"), "--output", "-o", help="Output soak_results.json path"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Run Tier-2 sustained soak validation on Top Pareto candidates + Stock Baseline."""
    eff_duration = duration if duration is not None else (300.0 if fast else 900.0)
    eff_warmup = warmup if warmup is not None else (15.0 if fast else 30.0)
    max_pareto = 2 if fast else 3
    window_s = 90.0 if fast else 180.0

    caps, base_obj = _load_caps_and_baseline(capabilities, baseline_path)
    trials = MultiObjectiveOptimizer.load_study_results(storage, study_name) if storage.exists() else []
    adb = AdbBridge(serial=serial)
    try:
        safety = SafetyGuard(adb=adb, caps=caps, baseline=base_obj)
        cooldown = CooldownGate(
            adb=adb,
            caps=caps,
            config=CooldownConfig(
                target_batt_c=cooldown_batt,
                auto_home=not no_auto_home,
                target_package=target_package,
            ),
        )
        validator = SoakValidator(
            adb=adb,
            caps=caps,
            baseline=base_obj,
            safety=safety,
            cooldown=cooldown,
            telemetry_cls=TelemetryStream,
            perfetto_runner=PerfettoRunner(adb=adb),
        )
        cfg = SoakValidationConfig(
            duration_s=eff_duration,
            warmup_s=eff_warmup,
            target_package=target_package,
            early_window_s=window_s,
            late_window_s=window_s,
            tail_window_s=window_s,
        )
        soak_results = validator.run_soak_suite(
            trials,
            config=cfg,
            trace_dir=output.parent / "soak_traces",
            max_pareto_candidates=max_pareto,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps([r.model_dump() for r in soak_results], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        table = Table(title="Tier-2 Soak Validation Results")
        table.add_column("Candidate")
        table.add_column("Passed")
        table.add_column("Early FPS", justify="right")
        table.add_column("Late FPS", justify="right")
        table.add_column("Drop %", justify="right")
        table.add_column("Tail dT/dt", justify="right")
        table.add_column("Peak Batt C", justify="right")
        for r in soak_results:
            badge = "[green]PASS[/green]" if r.passed else "[red]FAIL[/red]"
            table.add_row(
                r.candidate_name,
                badge,
                f"{r.avg_fps_early:.1f}",
                f"{r.avg_fps_late:.1f}",
                f"{r.throttle_drop_pct:.2f}%",
                f"{r.tail_dT_dt:.3f}",
                f"{r.t_batt_peak_c:.1f}",
            )
        console.print(table)
        console.print(f"[green]Saved soak results:[/green] {output}")
        _auto_export_reports(output.parent, study_name=study_name)
    except K70PLabError as exc:
        console.print(f"[red]Soak validation failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


def _run_compile(
    capabilities: Path = Path("runs/capabilities.json"),
    baseline_path: Path = Path("runs/stock_baseline.json"),
    study_name: str = "k70p_express",
    storage: Path = Path("runs/k70p_express.db"),
    konabess_audit_path: Path | None = Path("runs/konabess_audit.json"),
    soak_results_path: Path | None = Path("runs/soak_results.json"),
    game_packages: str | None = None,
    active_mode: Literal["auto", "tec_cooler", "cool", "stock"] = "auto",
    from_audit: bool = False,
    output: Path = Path("module/k70p_runtime/data/profiles.json"),
    html_report: Path = Path("runs/report.html"),
) -> None:
    caps, base_obj = _load_caps_and_baseline(capabilities, baseline_path)
    trials: list[TrialResult] = (
        MultiObjectiveOptimizer.load_study_results(storage, study_name) if storage.exists() else []
    )
    kb_report = (
        KonabessAuditReport.load(konabess_audit_path)
        if konabess_audit_path is not None and konabess_audit_path.exists()
        else None
    )
    soak_list: list[SoakValidationResult] | None = None
    if soak_results_path is not None and soak_results_path.exists():
        raw_soak = json.loads(soak_results_path.read_text(encoding="utf-8"))
        soak_list = [SoakValidationResult.model_validate(item) for item in raw_soak]

    pkgs = (
        [p.strip() for p in game_packages.split(",") if p.strip()]
        if game_packages
        else list(DEFAULT_GAME_PACKAGES)
    )
    compiler = ProfileCompiler()
    profiles = compiler.compile(
        caps=caps,
        baseline=base_obj,
        trials=trials,
        konabess_audit=kb_report,
        soak_results=soak_list,
        game_packages=pkgs,
        active_mode=active_mode,
        from_audit=from_audit,
    )
    compiler.write_profiles(profiles, output)
    compiler.export_html_report(
        output_path=html_report,
        trials=trials,
        konabess_audit=kb_report,
        soak_results=soak_list,
        baseline=base_obj,
    )
    console.print(f"[green]Compiled profiles.json:[/green] {output}")
    console.print(f"[green]Exported HTML report:[/green] {html_report}")


@app.command(name="compile")
def compile_cmd(
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities", help="Path to capabilities.json"),
    baseline_path: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline", help="Path to stock_baseline.json"),
    study_name: str = typer.Option("k70p_express", "--study-name", help="Optuna study name"),
    storage: Path = typer.Option(Path("runs/k70p_express.db"), "--storage", help="SQLite study DB path"),
    konabess_audit_path: Path | None = typer.Option(Path("runs/konabess_audit.json"), "--konabess-audit", help="Optional Konabess audit JSON"),
    soak_results_path: Path | None = typer.Option(Path("runs/soak_results.json"), "--soak-results", help="Optional soak_results.json"),
    game_packages: str | None = typer.Option(None, "--game-packages", help="Comma-separated list of game package IDs"),
    active_mode: Literal["auto", "tec_cooler", "cool", "stock"] = typer.Option("auto", "--active-mode", help="Default active runtime mode"),
    from_audit: bool = typer.Option(False, "--from-audit", help="Compile 4-stage profiles directly from konabess_audit.json when Optuna trials are absent"),
    output: Path = typer.Option(Path("module/k70p_runtime/data/profiles.json"), "--output", "-o", help="Output profiles.json path"),
    html_report: Path = typer.Option(Path("runs/report.html"), "--html-report", help="Output interactive HTML report path"),
) -> None:
    """Compile 4-stage profiles.json and export interactive HTML tuning report."""
    _run_compile(
        capabilities=capabilities,
        baseline_path=baseline_path,
        study_name=study_name,
        storage=storage,
        konabess_audit_path=konabess_audit_path,
        soak_results_path=soak_results_path,
        game_packages=game_packages,
        active_mode=active_mode,
        from_audit=from_audit,
        output=output,
        html_report=html_report,
    )


@app.command(name="export-report")
def export_report(
    runs_dir: Path = typer.Option(Path("runs"), "--runs-dir", help="Directory containing run artifacts"),
    bundle_out: Path | None = typer.Option(None, "--bundle-out", help="Output path for ai_analysis_bundle.json"),
    markdown_out: Path | None = typer.Option(None, "--markdown-out", help="Output path for ai_analysis_report.md"),
    study_name: str = typer.Option("k70p_express", "--study-name", help="Optuna study name"),
) -> None:
    """Export compact AI analysis JSON bundle and Markdown report from runs/ artifacts."""
    b_path, m_path = export_ai_reports(
        runs_dir=runs_dir,
        bundle_path=bundle_out,
        markdown_path=markdown_out,
        study_name=study_name,
    )
    console.print(f"[green]Exported AI bundle:[/green] {b_path}")
    console.print(f"[green]Exported AI report:[/green] {m_path}")


@app.command()
def deploy(
    profiles: Path = typer.Option(Path("module/k70p_runtime/data/profiles.json"), "--profiles", "-p", help="Local profiles.json to push"),
    remote_dir: str = typer.Option("/data/adb/modules/k70p_runtime", "--remote-dir", help="Remote APatch module directory"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Push profiles.json to device and trigger soft daemon reload without reboot."""
    adb = AdbBridge(serial=serial)
    try:
        ProfileCompiler.deploy_profiles(adb, profiles, remote_module_dir=remote_dir)
        console.print(f"[green]Deployed {profiles} -> {remote_dir}/data/profiles.json (soft reload signaled)[/green]")
    except (K70PLabError, FileNotFoundError) as exc:
        console.print(f"[red]Deploy failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


@app.command()
def rollback(
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities", help="Path to capabilities.json"),
    baseline_path: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline", help="Path to stock_baseline.json"),
    serial: str | None = typer.Option(None, "--serial", "-s", help="ADB device serial"),
) -> None:
    """Immediately restore all sysfs/settings knobs from stock_baseline.json."""
    caps, base_obj = _load_caps_and_baseline(capabilities, baseline_path)
    adb = AdbBridge(serial=serial)
    try:
        guard = SafetyGuard(adb=adb, caps=caps, baseline=base_obj)
        guard.emergency_restore("Manual CLI rollback")
        console.print("[green]Stock baseline restored successfully.[/green]")
    except K70PLabError as exc:
        console.print(f"[red]Rollback failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        adb.cleanup_processes()


@app.command(name="pack-module")
def pack_module(
    module_dir: Path = typer.Option(Path("module/k70p_runtime"), "--module-dir", help="Path to module/k70p_runtime directory"),
    output: Path = typer.Option(Path("dist/k70p_runtime.zip"), "--output", "-o", help="Output APatch module zip path"),
) -> None:
    """Package module/k70p_runtime/ into a flashable APatch ZIP (module.prop at root, LF .sh, 0755)."""
    try:
        zip_path = ProfileCompiler.pack_module_zip(module_dir=module_dir, output_zip=output)
        console.print(f"[green]Packaged APatch module ZIP:[/green] {zip_path}")
    except FileNotFoundError as exc:
        console.print(f"[red]Pack failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc


# Aliases matching ARCHITECTURE.md §4.2 naming
@app.command(hidden=True)
def preflight(
    serial: str | None = typer.Option(None, "--serial", "-s"),
    allow_conflicting: bool = typer.Option(False, "--allow-conflicting"),
) -> None:
    """Alias for doctor --skip-discovery."""
    _run_doctor(serial=serial, allow_conflicting=allow_conflicting, skip_discovery=True)


@app.command(hidden=True)
def discover(
    serial: str | None = typer.Option(None, "--serial", "-s"),
    capabilities_out: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities-out"),
) -> None:
    """Alias for doctor saving capabilities.json."""
    _run_doctor(serial=serial, skip_discovery=False, capabilities_out=capabilities_out)


@app.command(hidden=True)
def optimize(
    target_package: str = typer.Option("com.miHoYo.GenshinImpact", "--target-package", "-p"),
    trials: int = typer.Option(30, "--trials", "-n"),
    study_name: str = typer.Option("k70p_express", "--study-name"),
    storage: Path = typer.Option(Path("runs/k70p_express.db"), "--storage"),
    sampler: Literal["nsga2", "tpe"] = typer.Option("nsga2", "--sampler"),
    resume: bool = typer.Option(True, "--resume/--no-resume"),
    serial: str | None = typer.Option(None, "--serial", "-s"),
) -> None:
    """Alias for express."""
    _run_express(
        target_package=target_package,
        trials=trials,
        study_name=study_name,
        storage=storage,
        sampler=sampler,
        resume=resume,
        serial=serial,
    )


@app.command(name="compile-profiles", hidden=True)
def compile_profiles(
    capabilities: Path = typer.Option(Path("runs/capabilities.json"), "--capabilities"),
    baseline_path: Path = typer.Option(Path("runs/stock_baseline.json"), "--baseline"),
    output: Path = typer.Option(Path("module/k70p_runtime/data/profiles.json"), "--output", "-o"),
    html_report: Path = typer.Option(Path("runs/report.html"), "--html-report"),
) -> None:
    """Alias for compile."""
    _run_compile(
        capabilities=capabilities,
        baseline_path=baseline_path,
        output=output,
        html_report=html_report,
    )


if __name__ == "__main__":
    sys.exit(app())
