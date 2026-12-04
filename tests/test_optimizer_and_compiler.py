"""Unit tests for optimizer, soak validator, profile compiler, and CLI."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from lab.cli import app
from lab.discovery import (
    CpuPolicyCapability,
    CpuPolicySnapshot,
    DeviceCapabilities,
    DisplayCapability,
    GpuCapability,
    GpuDevfreqPaths,
    GpuPwrLevel,
    GpuSnapshot,
    PowerCalibration,
    StockBaseline,
    ThermalZoneInfo,
    ThermalZonesCapability,
    UclampCapability,
    UclampSnapshot,
    WaltPaths,
    WaltSnapshot,
)
from lab.konabess_audit import KonabessAuditReport, KonabessLevelResult
from lab.optimizer import MultiObjectiveOptimizer, OptimizationConfig, TrialResult
from lab.perfetto_runner import PerfettoConfig, PerfettoMetrics
from lab.profile_compiler import ProfileCompiler
from lab.telemetry_stream import TelemetrySample, TelemetryStream, TelemetrySummary, TelemetryTarget
from lab.validator import SoakValidator


def _make_caps() -> DeviceCapabilities:
    return DeviceCapabilities(
        discovered_at="2026-11-25T16:00:00Z",
        device_serial="192.168.1.50:5555",
        device_model="23117RK66C",
        soc="SM8650",
        kernel_release="6.1.75-gki",
        android_sdk=36,
        cpu_policies={
            "policy0": CpuPolicyCapability(
                policy_id=0,
                affected_cpus=[0, 1],
                scaling_available_frequencies=[307200, 1516800, 1958400, 2265600],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq",
                walt_paths=WaltPaths(
                    up_rate_limit_us="/sys/devices/system/cpu/cpufreq/policy0/walt/up_rate_limit_us",
                    down_rate_limit_us="/sys/devices/system/cpu/cpufreq/policy0/walt/down_rate_limit_us",
                    hispeed_load="/sys/devices/system/cpu/cpufreq/policy0/walt/hispeed_load",
                ),
            ),
            "policy2": CpuPolicyCapability(
                policy_id=2,
                affected_cpus=[2, 3, 4],
                scaling_available_frequencies=[499200, 1996800, 2553600, 3148800],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
            "policy5": CpuPolicyCapability(
                policy_id=5,
                affected_cpus=[5, 6],
                scaling_available_frequencies=[499200, 1996800, 2553600, 2956800],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
            "policy7": CpuPolicyCapability(
                policy_id=7,
                affected_cpus=[7],
                scaling_available_frequencies=[614400, 1747200, 2380800, 2860800, 3302400],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy7/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy7/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy7/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
        },
        gpu=GpuCapability(
            pwrlevel_table=[
                GpuPwrLevel(pwrlevel=0, freq_mhz=903, freq_hz=903000000),
                GpuPwrLevel(pwrlevel=1, freq_mhz=770, freq_hz=770000000),
                GpuPwrLevel(pwrlevel=2, freq_mhz=650, freq_hz=650000000),
                GpuPwrLevel(pwrlevel=3, freq_mhz=525, freq_hz=525000000),
                GpuPwrLevel(pwrlevel=4, freq_mhz=401, freq_hz=401000000),
                GpuPwrLevel(pwrlevel=5, freq_mhz=290, freq_hz=290000000),
            ],
            freq_direction="descending_pwrlevel",
            min_pwrlevel_path="/sys/class/kgsl/kgsl-3d0/min_pwrlevel",
            max_pwrlevel_path="/sys/class/kgsl/kgsl-3d0/max_pwrlevel",
            thermal_pwrlevel_path="/sys/class/kgsl/kgsl-3d0/thermal_pwrlevel",
            gpuclk_path="/sys/class/kgsl/kgsl-3d0/gpuclk",
            bus_split_path="/sys/class/kgsl/kgsl-3d0/bus_split",
            devfreq=GpuDevfreqPaths(),
        ),
        thermal_zones=ThermalZonesCapability(
            battery=ThermalZoneInfo(zone_path="/sys/class/thermal/thermal_zone32/temp", type="battery", scale_to_c=0.001),
            skin=ThermalZoneInfo(zone_path="/sys/class/thermal/thermal_zone18/temp", type="xo-therm", scale_to_c=0.001),
            soc=ThermalZoneInfo(zone_path="/sys/class/thermal/thermal_zone4/temp", type="cpu-0-0-usr", scale_to_c=0.001),
        ),
        power_calibration=PowerCalibration(
            current_now_path="/sys/class/power_supply/battery/current_now",
            voltage_now_path="/sys/class/power_supply/battery/voltage_now",
            status_path="/sys/class/power_supply/battery/status",
            capacity_path="/sys/class/power_supply/battery/capacity",
            current_sign=-1,
            current_unit_scale=0.001,
            voltage_unit_scale=0.000001,
            verified_idle_power_w=1.42,
        ),
        uclamp=UclampCapability(
            top_app_min_path="/dev/cpuctl/top-app/cpu.uclamp.min",
            top_app_max_path="/dev/cpuctl/top-app/cpu.uclamp.max",
            writable=True,
        ),
        display=DisplayCapability(
            dfps_enable_path="/sys/devices/virtual/mi_display/disp_feature/disp-DSI-0/dfps_enable"
        ),
    )


def _make_baseline() -> StockBaseline:
    return StockBaseline(
        captured_at="2026-11-25T16:05:00Z",
        cpu_policies={
            "policy0": CpuPolicySnapshot(scaling_min_freq=307200, scaling_max_freq=2265600),
            "policy2": CpuPolicySnapshot(scaling_min_freq=499200, scaling_max_freq=3148800),
            "policy5": CpuPolicySnapshot(scaling_min_freq=499200, scaling_max_freq=2956800),
            "policy7": CpuPolicySnapshot(scaling_min_freq=614400, scaling_max_freq=3302400),
        },
        gpu=GpuSnapshot(min_pwrlevel=5, max_pwrlevel=0, bus_split=1),
        walt={"policy0": WaltSnapshot(up_rate_limit_us=500, down_rate_limit_us=2000, hispeed_load=90)},
        uclamp=UclampSnapshot(top_app_min="0.00", top_app_max="max"),
        vm={"swappiness": 100, "vfs_cache_pressure": 100},
        dfps_enable=1,
        android_settings={"system": {"screen_brightness": "120", "screen_brightness_mode": "0"}, "global": {}, "secure": {}},
    )


def _make_trial(
    trial_id: int,
    *,
    avg_fps: float = 59.5,
    low_1: float = 55.0,
    low_0_1: float = 48.0,
    power_w: float = 5.2,
    dt_dt: float = 0.22,
    peak_batt: float = 41.0,
    override_pct: float = 0.0,
    gpu_max: int = 1,
    p7_max: int = 2860800,
    invalid_reason: str | None = None,
    aborted: bool = False,
) -> TrialResult:
    perf = PerfettoMetrics(
        frame_count=1500,
        avg_fps=avg_fps,
        low_1pct_fps=low_1,
        low_0_1pct_fps=low_0_1,
        p99_frame_ms=18.2,
        jank_ratio_pct=1.5,
        frametime_cv=0.07,
        invalid_reason=invalid_reason,
    )
    tele = TelemetrySummary(
        sample_count=60,
        valid_power_samples=60,
        na_count=0,
        duration_s=30.0,
        t_batt_start_c=36.0,
        t_batt_peak_c=peak_batt,
        t_skin_peak_c=39.5,
        t_soc_peak_c=65.0,
        dt_batt_dt_c_per_min=dt_dt,
        avg_power_w=power_w,
        daemon_override_pct=override_pct,
    )
    score = MultiObjectiveOptimizer.compute_perf_score(perf, fps_target=60.0) if not invalid_reason else 0.0
    return TrialResult(
        trial_id=trial_id,
        params={
            "p0_max_khz": 1958400,
            "p2_max_khz": 2553600,
            "p5_max_khz": 2553600,
            "p7_max_khz": p7_max,
            "gpu_max_pwrlevel": gpu_max,
            "gpu_min_pwrlevel": 5,
            "uclamp_top_min": 256,
            "uclamp_top_max": 1024,
            "walt_up_rate_us": 1000,
            "walt_down_rate_us": 2000,
            "walt_hispeed_load": 85,
        },
        perfetto=perf,
        telemetry=tele,
        perf_score=score,
        invalid_reason=invalid_reason,
        aborted_by_safety=aborted,
    )


def test_optimizer_perf_score_and_penalty_math() -> None:
    clean = _make_trial(0, avg_fps=60.0, low_1=54.0, low_0_1=48.0, power_w=5.0, dt_dt=0.3, peak_batt=41.0, override_pct=0.0)
    expected_perf = 0.45 * 1.0 + 0.35 * (54.0 / 60.0) + 0.20 * (48.0 / 60.0)
    assert MultiObjectiveOptimizer.compute_perf_score(clean.perfetto, 60.0) == pytest.approx(expected_perf)
    assert MultiObjectiveOptimizer.compute_objectives(clean, 60.0, 44.5) == pytest.approx((expected_perf, 5.0, 0.3))

    # Invalid / aborted penalty
    invalid = _make_trial(1, invalid_reason="NO_FRAMES_CAPTURED")
    assert MultiObjectiveOptimizer.compute_objectives(invalid, 60.0, 44.5) == (0.0, 99.0, 99.0)
    aborted = _make_trial(2, aborted=True)
    assert MultiObjectiveOptimizer.compute_objectives(aborted, 60.0, 44.5) == (0.0, 99.0, 99.0)

    # Daemon override penalty (> 5.0%)
    ovr = _make_trial(3, avg_fps=60.0, low_1=60.0, low_0_1=60.0, power_w=5.0, dt_dt=0.4, override_pct=15.0)
    p_o, w_o, dt_o = MultiObjectiveOptimizer.compute_objectives(ovr, 60.0, 44.5)
    assert p_o == pytest.approx(1.0 * (1.0 - 10.0 / 50.0))
    assert w_o == pytest.approx(5.0 + 0.25 * 10.0)
    assert dt_o == pytest.approx(0.4 + 0.15 * 10.0)

    # Peak battery temp breach (> target_temp_c)
    hot = _make_trial(4, avg_fps=60.0, low_1=60.0, low_0_1=60.0, power_w=5.0, dt_dt=0.4, peak_batt=46.5)
    p_h, w_h, dt_h = MultiObjectiveOptimizer.compute_objectives(hot, 60.0, 44.5)
    assert p_h == pytest.approx(1.0 * (1.0 - 0.15 * 2.0))
    assert w_h == pytest.approx(5.0 + 1.0 * 2.0)
    assert dt_h == pytest.approx(0.4 + 2.0 * 2.0)


def test_optimizer_sqlite_resume_and_baseline_restore(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()

    class MockAdb:
        def __init__(self) -> None:
            self.writes: list[tuple[str, str]] = []
            self.pushed: list[tuple[str, str]] = []
            self.shells: list[str] = []

        def write_sysfs(self, path: str, value: Any, verify: bool = True, su: bool = True) -> None:
            self.writes.append((path, str(value)))

        def write_kmsg_marker(self, marker: str) -> None:
            pass

        def get_dmesg_tail(self, lines: int = 200) -> str:
            return ""

    class MockSafety:
        def __init__(self) -> None:
            self.restore_calls: list[str] = []

        def check_sample(self, sample: TelemetrySample) -> None:
            pass

        def assert_no_gpu_faults(self, dmesg_text: str, since_marker: str | None = None) -> None:
            pass

        def emergency_restore(self, reason: str) -> None:
            self.restore_calls.append(reason)

    class MockCooldown:
        def wait_until_cool(self) -> None:
            pass

    class MockPerfetto:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            return PerfettoMetrics(
                frame_count=1200,
                avg_fps=59.2,
                low_1pct_fps=53.5,
                low_0_1pct_fps=47.0,
                p99_frame_ms=19.0,
                jank_ratio_pct=2.0,
                frametime_cv=0.08,
            )

    class MockTelemetry:
        def __init__(self, adb: Any, _caps: DeviceCapabilities) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> list[TelemetrySample]:
            return [
                TelemetrySample(ts_ms=0, batt_status="Discharging", batt_pct=80, power_mw=5100.0, t_batt_c=36.0),
                TelemetrySample(ts_ms=60000, batt_status="Discharging", batt_pct=79, power_mw=5300.0, t_batt_c=36.2),
            ]

        @staticmethod
        def summarize(samples: list[TelemetrySample], target: TelemetryTarget | None = None) -> TelemetrySummary:
            return TelemetryStream.summarize(samples, target=None)

    adb = MockAdb()
    safety = MockSafety()
    opt = MultiObjectiveOptimizer(
        adb=adb,  # type: ignore[arg-type]
        caps=caps,
        baseline=baseline,
        safety=safety,  # type: ignore[arg-type]
        cooldown=MockCooldown(),  # type: ignore[arg-type]
        telemetry_cls=MockTelemetry,
        perfetto_runner=MockPerfetto(),  # type: ignore[arg-type]
    )

    db_path = tmp_path / "study.db"
    cfg1 = OptimizationConfig(study_name="k70p_test", storage_path=db_path, n_trials=3, resume=True, sampler="nsga2")
    res1 = opt.optimize(config=cfg1)
    assert len(res1) == 3
    assert len(safety.restore_calls) == 3

    cfg2 = OptimizationConfig(study_name="k70p_test", storage_path=db_path, n_trials=2, resume=True, sampler="tpe")
    res2 = opt.optimize(config=cfg2)
    assert len(res2) == 5
    assert len(safety.restore_calls) == 5
    loaded = MultiObjectiveOptimizer.load_study_results(db_path, "k70p_test")
    assert len(loaded) == 5


def test_tier2_soak_evaluation_criteria() -> None:
    validator = SoakValidator()

    # Passing 15-min soak: early ~60 fps, late ~58 fps (3.3% drop <= 8%), flat tail dT/dt <= 0.15
    ts_s = [float(i) for i in range(0, 900, 10)]
    ft_ms = [16.67 if t < 500 else 17.24 for t in ts_s]
    samples = [
        TelemetrySample(ts_ms=i * 1000, power_mw=4900.0, t_batt_c=40.0 + min(3.8, i * 0.0055))
        for i in range(0, 901, 30)
    ]
    # Flatten final 180s (720..900s) to ~0.05 C/min
    for s in samples:
        if s.ts_ms >= 720_000:
            s.t_batt_c = 43.8 + ((s.ts_ms - 720_000) / 60000.0) * 0.05

    passed_res = validator.evaluate_soak_metrics(ts_s, ft_ms, samples, target_temp_c=45.0)
    assert passed_res.passed is True
    assert passed_res.throttle_drop_pct < 5.0
    assert passed_res.tail_dT_dt <= 0.15

    # Failing soak: late FPS drops to 50 fps (~16.7% drop > 8%) and rising tail dT/dt (> 0.15)
    ft_bad = [16.67 if t < 500 else 20.0 for t in ts_s]
    samples_bad = [
        TelemetrySample(ts_ms=i * 1000, power_mw=6800.0, t_batt_c=40.0 + (i / 60.0) * 0.35)
        for i in range(0, 901, 30)
    ]
    failed_res = validator.evaluate_soak_metrics(ts_s, ft_bad, samples_bad, target_temp_c=45.0)
    assert failed_res.passed is False
    assert len(failed_res.failure_reasons) >= 2


def test_profile_compiler_html_deploy_and_pack_zip(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()

    # Include an unstable GPU level (pwrlevel 0) and bus_min anomaly level (pwrlevel 5)
    audit = KonabessAuditReport(
        audited_at="2026-11-25T16:15:00Z",
        device_info={"model": "23117RK66C", "soc": "SM8650", "kernel_release": "6.1.75", "android_sdk": 36, "device_serial": "abc"},
        dmesg_start_marker="K70P_START",
        levels=[
            KonabessLevelResult(pwrlevel=0, freq_mhz=903, avg_fps=60.0, low_1pct_fps=57.0, low_0_1pct_fps=51.0, p99_frame_ms=17.5, avg_power_w=8.0, fps_per_watt=7.5, dt_dt_c_per_min=0.9, stability_status="UNSTABLE_UNDERVOLT", dmesg_faults=["kgsl page fault"]),
            KonabessLevelResult(pwrlevel=1, freq_mhz=770, avg_fps=59.9, low_1pct_fps=56.5, low_0_1pct_fps=50.5, p99_frame_ms=17.8, avg_power_w=6.1, fps_per_watt=9.8, dt_dt_c_per_min=0.5, stability_status="STABLE"),
            KonabessLevelResult(pwrlevel=2, freq_mhz=650, avg_fps=59.5, low_1pct_fps=55.5, low_0_1pct_fps=49.5, p99_frame_ms=18.2, avg_power_w=4.9, fps_per_watt=12.1, dt_dt_c_per_min=0.2, stability_status="STABLE"),
            KonabessLevelResult(pwrlevel=3, freq_mhz=525, avg_fps=54.0, low_1pct_fps=49.0, low_0_1pct_fps=44.0, p99_frame_ms=20.5, avg_power_w=4.0, fps_per_watt=13.5, dt_dt_c_per_min=0.1, stability_status="STABLE"),
        ],
    )

    trials = [
        _make_trial(0, avg_fps=60.0, low_1=58.0, low_0_1=54.0, power_w=7.9, dt_dt=0.8, peak_batt=43.0, gpu_max=0, p7_max=3302400),  # excluded by unstable pwrlevel 0
        _make_trial(1, avg_fps=59.9, low_1=57.0, low_0_1=52.0, power_w=6.2, dt_dt=0.45, peak_batt=42.5, gpu_max=1, p7_max=3302400),
        _make_trial(2, avg_fps=59.2, low_1=55.8, low_0_1=49.8, power_w=4.8, dt_dt=0.20, peak_batt=41.0, gpu_max=2, p7_max=2860800),
        _make_trial(3, avg_fps=52.0, low_1=47.0, low_0_1=42.0, power_w=3.8, dt_dt=0.10, peak_batt=39.5, gpu_max=3, p7_max=2380800),
        _make_trial(4, avg_fps=60.0, low_1=59.0, low_0_1=55.0, power_w=5.0, dt_dt=0.15, peak_batt=40.0, override_pct=12.0, gpu_max=1),  # excluded by daemon_override_pct > 5
    ]

    compiler = ProfileCompiler()
    profiles = compiler.compile(caps=caps, baseline=baseline, trials=trials, konabess_audit=audit)

    assert profiles["schema_version"] == "1.0.0"
    assert profiles["module_id"] == "k70p_runtime"
    assert profiles["active_mode"] == "auto"
    assert profiles["daily"]["all_cores_online"] == 1
    assert "dfps_enable" not in profiles["daily"]
    assert profiles["baseline"]["dfps_enable"] == 1
    assert profiles["daily"]["p7_max"] == 3302400

    stages = profiles["modes"]["auto"]["stages"]
    for st in stages.values():
        assert "dfps_enable" not in st
    assert "dfps_enable" not in profiles["modes"]["tec_cooler"]
    assert "dfps_enable" not in profiles["modes"]["tec_cooler"]["emergency_fallback"]
    for st in profiles["modes"]["cool"]["stages"].values():
        assert "dfps_enable" not in st
    for g in profiles["games"].values():
        assert "dfps_enable" not in g
    assert stages["stage_0_burst"]["gpu_max_pwrlevel"] != 0  # unstable level 0 excluded
    assert stages["stage_1_sweetspot"]["enter_temp_c"] == 41.0
    assert stages["stage_1_sweetspot"]["recover_temp_c"] == 39.8
    assert stages["stage_2_sustained"]["enter_temp_c"] == 43.2
    assert stages["stage_2_sustained"]["recover_temp_c"] == 42.0
    assert stages["stage_3_safety"]["enter_temp_c"] == 45.2
    assert stages["stage_3_safety"]["recover_temp_c"] == 43.5
    assert profiles["modes"]["tec_cooler"]["emergency_batt_c"] == 46.5
    assert profiles["modes"]["tec_cooler"]["emergency_soc_c"] == 92.0
    assert profiles["modes"]["cool"]["target_temp_c"] == 41.5
    assert profiles["modes"]["stock"]["restore_baseline"] is True

    profiles_path = tmp_path / "profiles.json"
    compiler.write_profiles(profiles, profiles_path)
    raw_bytes = profiles_path.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert json.loads(raw_bytes.decode("utf-8"))["module_id"] == "k70p_runtime"

    # Empty trial pool fallback test
    fallback = compiler.compile(caps=caps, baseline=baseline, trials=[], konabess_audit=audit)
    assert fallback["modes"]["auto"]["stages"]["stage_0_burst"]["gpu_max_pwrlevel"] >= 1

    # HTML report export (works offline without plotly installed)
    html_path = tmp_path / "report.html"
    compiler.export_html_report(html_path, trials=trials, konabess_audit=audit, baseline=baseline)
    html_text = html_path.read_text(encoding="utf-8")
    assert "K70P" in html_text
    assert "<html" in html_text.lower()

    # deploy_profiles test (including push_via_su fallback when adb.push is denied)
    class FakeDeployAdb:
        def __init__(self, fail_push: bool = False) -> None:
            self.fail_push = fail_push
            self.pushed: list[tuple[Path | str, str]] = []
            self.pushed_su: list[tuple[Path | str, str, str]] = []
            self.shells: list[str] = []

        def push(self, local_path: Path | str, remote_path: str, timeout_s: float = 60.0) -> None:
            if self.fail_push:
                from lab import AdbConnectionError

                raise AdbConnectionError("Permission denied")
            self.pushed.append((local_path, remote_path))

        def push_via_su(
            self,
            local_path: Path | str,
            remote_path: str,
            mode: str = "644",
            timeout_s: float = 60.0,
        ) -> None:
            self.pushed_su.append((local_path, remote_path, mode))

        def shell(self, cmd: str, su: bool = False, timeout_s: float | None = None, check: bool = True) -> Any:
            self.shells.append(cmd)
            return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    d_adb = FakeDeployAdb()
    compiler.deploy_profiles(d_adb, profiles_path)  # type: ignore[arg-type]
    assert d_adb.pushed[0][1] == "/data/adb/modules/k70p_runtime/data/profiles.json"
    assert any(".reload" in s and "kill -HUP" in s for s in d_adb.shells)

    d_adb_su = FakeDeployAdb(fail_push=True)
    compiler.deploy_profiles(d_adb_su, profiles_path)  # type: ignore[arg-type]
    assert d_adb_su.pushed_su[0][1] == "/data/adb/modules/k70p_runtime/data/profiles.json"
    assert d_adb_su.pushed_su[0][2] == "644"

    # pack_module_zip test (module.prop at root, zero CRLF in .sh, 0755 perms)
    mod_dir = tmp_path / "k70p_runtime"
    (mod_dir / "bin").mkdir(parents=True)
    (mod_dir / "data").mkdir(parents=True)
    (mod_dir / "module.prop").write_text("id=k70p_runtime\r\nversion=v1.0.0\r\n", encoding="utf-8")
    (mod_dir / "service.sh").write_bytes(b"#!/system/bin/sh\r\necho hello\r\n")
    (mod_dir / "bin" / "runtime_guard.sh").write_bytes(b"#!/system/bin/sh\r\nexit 0\r\n")
    (mod_dir / "data" / "profiles.json").write_text("{}", encoding="utf-8")

    out_zip = tmp_path / "k70p_runtime.zip"
    compiler.pack_module_zip(mod_dir, out_zip)

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        assert "module.prop" in names
        assert "META-INF/com/google/android/update-binary" in names
        assert "META-INF/com/google/android/updater-script" in names
        assert not any(n.startswith("k70p_runtime/") for n in names)
        for sh_name in ("service.sh", "bin/runtime_guard.sh", "META-INF/com/google/android/update-binary"):
            assert b"\r" not in zf.read(sh_name)
            info = zf.getinfo(sh_name)
            mode = (info.external_attr >> 16) & 0o777
            assert mode == 0o755


def test_cli_help_and_pack_smoke(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for cmd_name in (
        "doctor",
        "konabess-audit",
        "baseline",
        "express",
        "soak",
        "compile",
        "deploy",
        "rollback",
        "pack-module",
    ):
        assert cmd_name in res.stdout

    # Test compile command end-to-end with files
    caps_path = tmp_path / "caps.json"
    base_path = tmp_path / "base.json"
    caps_path.write_text(json.dumps(_make_caps().model_dump(), indent=2), encoding="utf-8")
    base_path.write_text(json.dumps(_make_baseline().model_dump(), indent=2), encoding="utf-8")
    out_prof = tmp_path / "profiles.json"
    out_html = tmp_path / "report.html"
    res_c = runner.invoke(
        app,
        [
            "compile",
            "--capabilities",
            str(caps_path),
            "--baseline",
            str(base_path),
            "--output",
            str(out_prof),
            "--html-report",
            str(out_html),
        ],
    )
    assert res_c.exit_code == 0, res_c.stdout
    assert out_prof.exists()
    assert out_html.exists()

    # Verify hidden CLI alias compile-profiles works without OptionInfo errors
    out_prof2 = tmp_path / "profiles_alias.json"
    out_html2 = tmp_path / "report_alias.html"
    res_alias = runner.invoke(
        app,
        [
            "compile-profiles",
            "--capabilities",
            str(caps_path),
            "--baseline",
            str(base_path),
            "--output",
            str(out_prof2),
            "--html-report",
            str(out_html2),
        ],
    )
    assert res_alias.exit_code == 0, res_alias.stdout
    assert out_prof2.exists()
    assert out_html2.exists()


def test_soak_validate_candidate_extracts_real_throttle_drop_and_html_escapes(tmp_path: Path) -> None:
    from lab.safety import SafetyGuard
    from lab.validator import SoakValidationConfig, SoakValidationResult

    caps = _make_caps()
    baseline = _make_baseline()

    class MockAdb:
        def write_sysfs(self, path: str, value: Any, verify: bool = True, su: bool = True) -> None:
            pass

        def write_kmsg_marker(self, marker: str) -> None:
            pass

        def get_dmesg_tail(self, lines: int = 200) -> str:
            return ""

        def cleanup_processes(self) -> int:
            return 0

    class MockTelemetry:
        def __init__(self, adb: Any, _caps: DeviceCapabilities) -> None:
            pass

        def start(self) -> None:
            pass

        def get_latest(self) -> TelemetrySample:
            return TelemetrySample(ts_ms=1000, batt_status="Discharging", batt_pct=80, power_mw=5000.0, t_batt_c=41.0)

        def stop(self) -> list[TelemetrySample]:
            return [
                TelemetrySample(ts_ms=0, batt_status="Discharging", batt_pct=80, power_mw=5000.0, t_batt_c=40.0),
                TelemetrySample(ts_ms=720_000, batt_status="Discharging", batt_pct=78, power_mw=5200.0, t_batt_c=42.5),
                TelemetrySample(ts_ms=900_000, batt_status="Discharging", batt_pct=77, power_mw=5200.0, t_batt_c=42.6),
            ]

    class ThrottlingPerfettoRunner:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            trace_path.write_bytes(b"mock-pftrace")
            return PerfettoMetrics(
                frame_count=100,
                avg_fps=52.0,
                low_1pct_fps=40.0,
                low_0_1pct_fps=35.0,
                p99_frame_ms=25.0,
                jank_ratio_pct=5.0,
                frametime_cv=0.15,
            )

        def extract_frame_series(
            self, trace_path: Path, config: PerfettoConfig
        ) -> tuple[list[float], list[float]]:
            # First 180s at 60 FPS (16.67 ms), final 180s throttled to 45 FPS (22.22 ms) -> 25% drop
            ts_early = [float(i) for i in range(0, 180, 10)]
            ft_early = [16.67] * len(ts_early)
            ts_late = [float(i) for i in range(720, 900, 10)]
            ft_late = [22.22] * len(ts_late)
            return ts_early + ts_late, ft_early + ft_late

    adb = MockAdb()
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline)  # type: ignore[arg-type]
    validator = SoakValidator(
        adb=adb,  # type: ignore[arg-type]
        caps=caps,
        baseline=baseline,
        safety=safety,
        telemetry_cls=MockTelemetry,
        perfetto_runner=ThrottlingPerfettoRunner(),  # type: ignore[arg-type]
    )
    soak_res = validator.validate_candidate(
        params={"p7_max_khz": 2860800, "gpu_max_pwrlevel": 1, "gpu_min_pwrlevel": 5},
        config=SoakValidationConfig(duration_s=900.0, warmup_s=30.0),
        candidate_name="tier1_throttling",
        trace_dir=tmp_path,
    )
    assert soak_res.passed is False
    assert soak_res.throttle_drop_pct > 8.0
    assert any("throttle_drop_pct" in reason for reason in soak_res.failure_reasons)

    # Verify HTML escaping in offline fallback HTML report
    xss_soak = SoakValidationResult(
        candidate_name="<script>alert(1)</script>",
        passed=True,
        avg_fps_early=60.0,
        avg_fps_late=59.5,
        throttle_drop_pct=0.8,
        tail_dT_dt=0.05,
        t_batt_peak_c=42.0,
        avg_power_w=4.9,
        daemon_override_pct=0.0,
    )
    html_out = tmp_path / "escaped.html"
    ProfileCompiler.export_html_report(html_out, soak_results=[xss_soak])
    content = html_out.read_text(encoding="utf-8")
    assert "<tr><td>&lt;script&gt;alert(1)&lt;/script&gt;</td>" in content


def test_fast_core_knobs_compile_from_audit_and_report_exporter(tmp_path: Path) -> None:
    import optuna
    from lab.report_exporter import ReportExporter, export_ai_reports
    from lab.validator import SoakValidationResult

    caps = _make_caps()
    baseline = _make_baseline()

    # 1. core_knobs_only keeps p0_max_khz and WALT fixed to baseline
    class MockAdb:
        def write_sysfs(self, path: str, value: Any, verify: bool = True, su: bool = True) -> None:
            pass

    class MockSafety:
        def emergency_restore(self, reason: str) -> None:
            pass

    opt = MultiObjectiveOptimizer(
        adb=MockAdb(),  # type: ignore[arg-type]
        caps=caps,
        baseline=baseline,
        safety=MockSafety(),  # type: ignore[arg-type]
        cooldown=None,  # type: ignore[arg-type]
    )
    study = optuna.create_study(directions=["maximize", "minimize", "minimize"])
    trial = study.ask()
    core_params = opt._suggest_params(trial, core_knobs_only=True)
    assert core_params["p0_max_khz"] == baseline.cpu_policies["policy0"].scaling_max_freq
    assert core_params["walt_up_rate_us"] == 500
    assert set(["p2_max_khz", "p5_max_khz", "p7_max_khz", "gpu_max_pwrlevel", "uclamp_top_min"]).issubset(
        core_params.keys()
    )

    # 2. SoakValidator.select_top_candidates(..., max_pareto_candidates=2) selects Top-2 + Stock
    trials = [
        _make_trial(0, avg_fps=60.0, low_1=57.0, low_0_1=52.0, power_w=6.2, dt_dt=0.45, peak_batt=42.5, gpu_max=1, p7_max=3302400),
        _make_trial(1, avg_fps=59.2, low_1=55.8, low_0_1=49.8, power_w=4.8, dt_dt=0.20, peak_batt=41.0, gpu_max=2, p7_max=2860800),
        _make_trial(2, avg_fps=52.0, low_1=47.0, low_0_1=42.0, power_w=3.8, dt_dt=0.10, peak_batt=39.5, gpu_max=3, p7_max=2380800),
    ]
    top2 = SoakValidator.select_top_candidates(trials, baseline, max_pareto_candidates=2)
    assert len(top2) == 3  # 2 pareto + stock_baseline
    assert top2[-1][0] == "stock_baseline"

    # 3. ProfileCompiler.compile(..., from_audit=True) + CLI compile --from-audit
    audit = KonabessAuditReport(
        audited_at="2026-11-27T16:00:00Z",
        device_info={"model": "23117RK66C", "soc": "SM8650", "kernel_release": "6.1.138", "android_sdk": 36, "device_serial": "wifi"},
        dmesg_start_marker="K70P_START",
        levels=[
            KonabessLevelResult(
                pwrlevel=3, freq_mhz=525, actual_gpu_mean_mhz=525.0, actual_gpu_min_mhz=525,
                freq_adherence_pct=99.5, gpu_busy_mean_pct=96.0, gpu_bus_mean_mhz=5472.0,
                avg_fps=54.0, low_1pct_fps=49.0, low_0_1pct_fps=44.0, p99_frame_ms=20.0,
                avg_power_w=3.9, power_median_w=3.9, power_std_w=0.15, fps_per_watt=13.85,
                t_batt_start_c=36.0, t_batt_peak_c=39.5, dt_dt_c_per_min=0.12,
                cpu_mean_mhz={"policy7": 2380.0}, batt_voltage_mean_mv=3900.0,
                stability_status="STABLE",
            ),
            KonabessLevelResult(
                pwrlevel=2, freq_mhz=650, actual_gpu_mean_mhz=650.0, actual_gpu_min_mhz=650,
                freq_adherence_pct=99.0, gpu_busy_mean_pct=95.0, gpu_bus_mean_mhz=6864.0,
                avg_fps=59.5, low_1pct_fps=55.5, low_0_1pct_fps=50.0, p99_frame_ms=18.0,
                avg_power_w=4.8, power_median_w=4.8, power_std_w=0.20, fps_per_watt=12.40,
                t_batt_start_c=36.5, t_batt_peak_c=40.8, dt_dt_c_per_min=0.20,
                cpu_mean_mhz={"policy7": 2630.0}, batt_voltage_mean_mv=3880.0,
                stability_status="STABLE",
            ),
            KonabessLevelResult(
                pwrlevel=1, freq_mhz=770, actual_gpu_mean_mhz=770.0, actual_gpu_min_mhz=770,
                freq_adherence_pct=98.0, gpu_busy_mean_pct=93.0, gpu_bus_mean_mhz=6864.0,
                avg_fps=60.0, low_1pct_fps=57.0, low_0_1pct_fps=52.0, p99_frame_ms=17.5,
                avg_power_w=6.2, power_median_w=6.2, power_std_w=0.25, fps_per_watt=9.68,
                t_batt_start_c=37.0, t_batt_peak_c=42.2, dt_dt_c_per_min=0.45,
                cpu_mean_mhz={"policy7": 2860.0}, batt_voltage_mean_mv=3850.0,
                stability_status="STABLE",
            ),
            KonabessLevelResult(
                pwrlevel=0, freq_mhz=903, avg_fps=60.0, low_1pct_fps=57.0, low_0_1pct_fps=51.0,
                p99_frame_ms=17.5, avg_power_w=8.0, power_median_w=8.0, fps_per_watt=7.5,
                dt_dt_c_per_min=0.9, stability_status="UNSTABLE_UNDERVOLT", dmesg_faults=["kgsl page fault"],
            ),
        ],
        vf_knee_levels=[{"pwrlevel": 2, "freq_mhz": 650, "fps_per_watt": 12.4, "avg_fps": 59.5, "avg_power_w": 4.8, "reason": "Optimal knee"}],
    )

    sample_soak = SoakValidationResult(
        candidate_name="tier2_sustained",
        passed=True,
        avg_fps_early=59.6,
        avg_fps_late=59.1,
        throttle_drop_pct=0.84,
        tail_dT_dt=0.04,
        t_batt_peak_c=42.8,
        avg_power_w=4.85,
        daemon_override_pct=0.0,
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True)
    (runs_dir / "capabilities.json").write_text(json.dumps(caps.model_dump(), indent=2), encoding="utf-8")
    (runs_dir / "stock_baseline.json").write_text(json.dumps(baseline.model_dump(), indent=2), encoding="utf-8")
    audit.save(runs_dir / "konabess_audit.json")
    (runs_dir / "soak_results.json").write_text(json.dumps([sample_soak.model_dump()], indent=2), encoding="utf-8")

    prof_from_audit = ProfileCompiler().compile(caps=caps, baseline=baseline, trials=[], konabess_audit=audit, from_audit=True)
    stages = prof_from_audit["modes"]["auto"]["stages"]
    assert stages["stage_0_burst"]["gpu_max_pwrlevel"] == 1  # highest STABLE (0 is UNSTABLE)
    assert stages["stage_1_sweetspot"]["gpu_max_pwrlevel"] == 3  # highest FPS/W >= 90% of 60fps (54fps)

    # 4. ReportExporter & CLI export-report + compile --from-audit
    bundle_p, md_p = export_ai_reports(runs_dir=runs_dir)
    assert bundle_p.exists() and md_p.exists()
    bundle = json.loads(bundle_p.read_text(encoding="utf-8"))
    assert bundle["konabess_audit"]["levels"][3]["dmesg_faults"] == ["kgsl page fault"]
    md_text = md_p.read_text(encoding="utf-8")
    assert "## 2. Konabess GPU V/F Audit" in md_text
    assert "kgsl page fault" in md_text
    assert "Power Med±Std W" in md_text
    assert b"\r\n" not in md_p.read_bytes()

    cli_runner = CliRunner()
    out_prof = tmp_path / "profiles_audit.json"
    out_html = tmp_path / "report_audit.html"
    res_comp = cli_runner.invoke(
        app,
        [
            "compile",
            "--capabilities", str(runs_dir / "capabilities.json"),
            "--baseline", str(runs_dir / "stock_baseline.json"),
            "--konabess-audit", str(runs_dir / "konabess_audit.json"),
            "--from-audit",
            "--output", str(out_prof),
            "--html-report", str(out_html),
        ],
    )
    assert res_comp.exit_code == 0, res_comp.stdout
    assert out_prof.exists()

    res_exp = cli_runner.invoke(
        app,
        ["export-report", "--runs-dir", str(runs_dir)],
    )
    assert res_exp.exit_code == 0, res_exp.stdout
