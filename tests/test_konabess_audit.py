"""Unit tests for lab/konabess_audit.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lab import SafetyAbortError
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
from lab.konabess_audit import KonabessAuditReport, KonabessAuditor
from lab.perfetto_runner import PerfettoConfig, PerfettoMetrics
from lab.safety import SafetyGuard
from lab.telemetry_stream import TelemetrySample, TelemetryStream, TelemetrySummary, TelemetryTarget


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
                scaling_available_frequencies=[307200, 1516800, 2265600],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
            "policy2": CpuPolicyCapability(
                policy_id=2,
                affected_cpus=[2, 3, 4],
                scaling_available_frequencies=[499200, 1996800, 3148800],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy2/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
            "policy5": CpuPolicyCapability(
                policy_id=5,
                affected_cpus=[5, 6],
                scaling_available_frequencies=[499200, 1996800, 2956800],
                scaling_min_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_min_freq",
                scaling_max_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq",
                scaling_cur_freq_path="/sys/devices/system/cpu/cpufreq/policy5/scaling_cur_freq",
                walt_paths=WaltPaths(),
            ),
            "policy7": CpuPolicyCapability(
                policy_id=7,
                affected_cpus=[7],
                scaling_available_frequencies=[614400, 2380800, 3302400],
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
                GpuPwrLevel(pwrlevel=3, freq_mhz=401, freq_hz=401000000),
                GpuPwrLevel(pwrlevel=4, freq_mhz=290, freq_hz=290000000),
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
            verified_idle_power_w=1.4,
        ),
        uclamp=UclampCapability(
            top_app_min_path="/dev/cpuctl/top-app/cpu.uclamp.min",
            top_app_max_path="/dev/cpuctl/top-app/cpu.uclamp.max",
            writable=True,
        ),
        display=DisplayCapability(dfps_enable_path=None),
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
        gpu=GpuSnapshot(min_pwrlevel=4, max_pwrlevel=0, bus_split=1),
        walt={"policy0": WaltSnapshot(up_rate_limit_us=500, down_rate_limit_us=2000, hispeed_load=90)},
        uclamp=UclampSnapshot(top_app_min="0.00", top_app_max="max"),
        vm={"swappiness": 100, "vfs_cache_pressure": 100},
        android_settings={"system": {"screen_brightness": "120", "screen_brightness_mode": "0"}, "global": {}, "secure": {}},
    )


class FakeAdb:
    def __init__(self, fault_by_level: dict[int, str] | None = None) -> None:
        self.writes: list[tuple[str, str]] = []
        self.sysfs_state: dict[str, str] = {
            "/sys/class/kgsl/kgsl-3d0/min_pwrlevel": "4",
            "/sys/class/kgsl/kgsl-3d0/max_pwrlevel": "0",
        }
        self.markers: list[str] = []
        self.dmesg_lines: list[str] = ["[    1.0] boot ok"]
        self.fault_by_level = fault_by_level or {}

    def write_kmsg_marker(self, marker: str) -> None:
        self.markers.append(marker)
        self.dmesg_lines.append(marker)
        if "_PWR_" in marker:
            lvl = int(marker.split("_PWR_")[-1])
            if lvl in self.fault_by_level:
                self.dmesg_lines.append(self.fault_by_level[lvl])

    def get_dmesg_tail(self, lines: int = 200) -> str:
        return "\n".join(self.dmesg_lines[-lines:])

    def write_sysfs(self, path: str, value: Any, verify: bool = True, su: bool = True) -> None:
        val_s = str(value)
        self.writes.append((path, val_s))
        self.sysfs_state[path] = val_s

    def read_sysfs(self, path: str, su: bool = True) -> str:
        return self.sysfs_state.get(path, "0")

    def shell(self, cmd: str, su: bool = False, timeout_s: float | None = None, check: bool = True) -> Any:
        return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()


class FakeCooldown:
    def __init__(self) -> None:
        self.calls = 0

    def wait_until_cool(self) -> None:
        self.calls += 1


class ScriptedPerfettoRunner:
    def __init__(self, metrics_by_pwr: dict[int, PerfettoMetrics]) -> None:
        self.metrics_by_pwr = metrics_by_pwr
        self.calls: list[int] = []

    def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
        lvl = int(trace_path.stem.split("_")[-1])
        self.calls.append(lvl)
        return self.metrics_by_pwr[lvl]


def _make_telemetry_factory(adb: FakeAdb, power_by_pwr: dict[int, float]):
    class FakeTelemetry:
        def __init__(self, _adb: FakeAdb, _caps: DeviceCapabilities) -> None:
            self.adb = _adb
            self.pwr = 0

        def start(self) -> None:
            self.pwr = int(self.adb.sysfs_state.get("/sys/class/kgsl/kgsl-3d0/max_pwrlevel", "0"))

        def get_latest(self) -> TelemetrySample:
            pw_mw = power_by_pwr.get(self.pwr, 5.0) * 1000.0
            return TelemetrySample(
                ts_ms=2000,
                batt_status="Discharging",
                batt_pct=80,
                power_mw=pw_mw,
                t_batt_c=36.0,
                t_skin_c=36.0,
                t_soc_c=60.0,
                gpu_max_lvl=self.pwr,
                gpu_min_lvl=self.pwr,
            )

        def stop(self) -> list[TelemetrySample]:
            pw_mw = power_by_pwr.get(self.pwr, 5.0) * 1000.0
            return [
                TelemetrySample(
                    ts_ms=1000,
                    batt_status="Discharging",
                    batt_pct=80,
                    power_mw=pw_mw,
                    t_batt_c=36.0,
                    t_skin_c=36.0,
                    t_soc_c=60.0,
                    gpu_max_lvl=self.pwr,
                    gpu_min_lvl=self.pwr,
                ),
                TelemetrySample(
                    ts_ms=61000,
                    batt_status="Discharging",
                    batt_pct=79,
                    power_mw=pw_mw,
                    t_batt_c=36.4,
                    t_skin_c=36.3,
                    t_soc_c=62.0,
                    gpu_max_lvl=self.pwr,
                    gpu_min_lvl=self.pwr,
                ),
            ]

        @staticmethod
        def summarize(samples: list[TelemetrySample], target: TelemetryTarget | None = None) -> TelemetrySummary:
            return TelemetryStream.summarize(samples, target=target)

    return FakeTelemetry


def test_konabess_gpu_fault_detection_and_forced_rollback(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = FakeAdb(
        fault_by_level={
            0: "[  245.12] kgsl-3d0: GPU page fault at 0xdeadbeef",
            1: "[  310.55] kgsl-3d0: fence timeout recovery triggered",
        }
    )
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline)
    cooldown = FakeCooldown()

    metrics_by_pwr = {
        0: PerfettoMetrics(frame_count=100, avg_fps=60.0, low_1pct_fps=57.0, low_0_1pct_fps=52.0, p99_frame_ms=17.0, jank_ratio_pct=1.0, frametime_cv=0.05),
        1: PerfettoMetrics(frame_count=100, avg_fps=59.9, low_1pct_fps=56.0, low_0_1pct_fps=50.0, p99_frame_ms=17.5, jank_ratio_pct=1.5, frametime_cv=0.06),
        2: PerfettoMetrics(frame_count=100, avg_fps=59.8, low_1pct_fps=56.2, low_0_1pct_fps=50.1, p99_frame_ms=18.0, jank_ratio_pct=1.8, frametime_cv=0.07),
        3: PerfettoMetrics(frame_count=100, avg_fps=49.0, low_1pct_fps=44.0, low_0_1pct_fps=39.0, p99_frame_ms=22.0, jank_ratio_pct=5.0, frametime_cv=0.12),
        4: PerfettoMetrics(frame_count=100, avg_fps=38.0, low_1pct_fps=33.0, low_0_1pct_fps=29.0, p99_frame_ms=28.0, jank_ratio_pct=9.0, frametime_cv=0.16),
    }
    power_by_pwr = {0: 8.2, 1: 6.8, 2: 4.9, 3: 4.1, 4: 3.0}

    auditor = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb, power_by_pwr),
        perfetto_runner=ScriptedPerfettoRunner(metrics_by_pwr),  # type: ignore[arg-type]
        safety=safety,
        cooldown=cooldown,
        baseline=baseline,
    )
    report = auditor.run_audit("com.miHoYo.GenshinImpact", step_duration_s=20.0, output_dir=tmp_path)

    by_lvl = {lvl.pwrlevel: lvl for lvl in report.levels}
    assert by_lvl[0].stability_status == "UNSTABLE_UNDERVOLT"
    assert any("page fault" in f.lower() for f in by_lvl[0].dmesg_faults)
    assert by_lvl[1].stability_status == "UNSTABLE_UNDERVOLT"
    assert any("fence timeout" in f.lower() for f in by_lvl[1].dmesg_faults)
    assert by_lvl[2].stability_status == "STABLE"
    assert adb.sysfs_state[caps.gpu.min_pwrlevel_path] == "4"
    assert adb.sysfs_state[caps.gpu.max_pwrlevel_path] == "0"

    # Verify stop_on_fault=True stops immediately after first faulted level
    adb2 = FakeAdb(fault_by_level={0: "[ 12.0] adreno_err: gpu hang detected"})
    auditor2 = KonabessAuditor(
        adb=adb2,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb2, power_by_pwr),
        perfetto_runner=ScriptedPerfettoRunner(metrics_by_pwr),  # type: ignore[arg-type]
        safety=SafetyGuard(adb=adb2, caps=caps, baseline=baseline),
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    stopped_report = auditor2.run_audit(
        "com.miHoYo.GenshinImpact",
        step_duration_s=20.0,
        output_dir=tmp_path,
        stop_on_fault=True,
        order="descending",
    )
    assert len(stopped_report.levels) == 1
    assert stopped_report.levels[0].stability_status == "UNSTABLE_UNDERVOLT"
    assert adb2.sysfs_state[caps.gpu.min_pwrlevel_path] == "4"
    assert adb2.sysfs_state[caps.gpu.max_pwrlevel_path] == "0"


def test_konabess_ascending_default_fast_levels_and_quality_flags(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = FakeAdb()
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline)

    # Build 12-level K70P GPU table to verify fast=True selects [7,6,4,2,1,0] ascending
    k70p_table = [
        GpuPwrLevel(pwrlevel=0, freq_mhz=903, freq_hz=903000000),
        GpuPwrLevel(pwrlevel=1, freq_mhz=834, freq_hz=834000000),
        GpuPwrLevel(pwrlevel=2, freq_mhz=770, freq_hz=770000000),
        GpuPwrLevel(pwrlevel=3, freq_mhz=720, freq_hz=720000000),
        GpuPwrLevel(pwrlevel=4, freq_mhz=680, freq_hz=680000000),
        GpuPwrLevel(pwrlevel=5, freq_mhz=629, freq_hz=629000000),
        GpuPwrLevel(pwrlevel=6, freq_mhz=578, freq_hz=578000000),
        GpuPwrLevel(pwrlevel=7, freq_mhz=500, freq_hz=500000000),
        GpuPwrLevel(pwrlevel=8, freq_mhz=422, freq_hz=422000000),
        GpuPwrLevel(pwrlevel=9, freq_mhz=366, freq_hz=366000000),
        GpuPwrLevel(pwrlevel=10, freq_mhz=310, freq_hz=310000000),
        GpuPwrLevel(pwrlevel=11, freq_mhz=272, freq_hz=272000000),
    ]
    fast_lvls = KonabessAuditor.select_levels(k70p_table, order="ascending", fast=True)
    assert [lvl.pwrlevel for lvl in fast_lvls] == [7, 6, 4, 2, 1, 0]
    explicit_lvls = KonabessAuditor.select_levels(k70p_table, levels=[2, 1, 0])
    assert [lvl.pwrlevel for lvl in explicit_lvls] == [2, 1, 0]

    # Verify run_audit default order is ascending (4 -> 3 -> 2 -> 1 -> 0) and records extended metrics
    metrics_by_pwr = {
        lvl.pwrlevel: PerfettoMetrics(
            frame_count=100,
            avg_fps=58.0,
            low_1pct_fps=54.0,
            low_0_1pct_fps=49.0,
            p99_frame_ms=18.5,
            jank_ratio_pct=1.2,
            frametime_cv=0.06,
            actual_gpu_mean_mhz=float(lvl.freq_mhz) if lvl.pwrlevel != 0 else 770.0,
            actual_gpu_min_mhz=lvl.freq_mhz if lvl.pwrlevel != 0 else 770,
            freq_adherence_pct=99.0 if lvl.pwrlevel != 0 else 80.0,
        )
        for lvl in caps.gpu.pwrlevel_table
    }
    runner = ScriptedPerfettoRunner(metrics_by_pwr)

    class RichTelemetry:
        def __init__(self, _adb: FakeAdb, _caps: DeviceCapabilities) -> None:
            self.pwr = 0

        def start(self) -> None:
            self.pwr = int(adb.sysfs_state.get(caps.gpu.max_pwrlevel_path, "0"))

        def get_latest(self) -> TelemetrySample:
            return TelemetrySample(ts_ms=2000, batt_status="Discharging", batt_pct=80, power_mw=5000.0, t_batt_c=37.0)

        def stop(self) -> list[TelemetrySample]:
            # pwrlevel 4 is GPU-underutilized (70%), pwrlevel 0 is thermally throttled (80% adh)
            busy = 70.0 if self.pwr == 4 else 95.0
            return [
                TelemetrySample(
                    ts_ms=1000,
                    batt_status="Discharging",
                    batt_pct=80,
                    power_mw=2000.0,
                    t_batt_c=35.5,
                    gpu_busy_pct=busy,
                    gpu_bus_khz=6864000,
                    batt_voltage_mv=3920.0,
                    p7_cur_khz=2553600,
                ),
                TelemetrySample(
                    ts_ms=10000,
                    batt_status="Discharging",
                    batt_pct=80,
                    power_mw=4800.0,
                    t_batt_c=36.0,
                    gpu_busy_pct=busy,
                    gpu_bus_khz=6864000,
                    batt_voltage_mv=3900.0,
                    p7_cur_khz=2553600,
                ),
                TelemetrySample(
                    ts_ms=61000,
                    batt_status="Discharging",
                    batt_pct=79,
                    power_mw=5000.0,
                    t_batt_c=36.3,
                    gpu_busy_pct=busy,
                    gpu_bus_khz=6864000,
                    batt_voltage_mv=3880.0,
                    p7_cur_khz=2553600,
                ),
            ]

        @staticmethod
        def summarize(samples: list[TelemetrySample], target: TelemetryTarget | None = None, warmup_s: float = 0.0) -> TelemetrySummary:
            return TelemetryStream.summarize(samples, target=target, warmup_s=warmup_s)

    seen_steps: list[int] = []
    auditor = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=RichTelemetry,
        perfetto_runner=runner,  # type: ignore[arg-type]
        safety=safety,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    report = auditor.run_audit(
        "com.miHoYo.GenshinImpact",
        output_dir=tmp_path,
        on_step_complete=lambda r: seen_steps.append(r.pwrlevel),
    )
    assert runner.calls == [4, 3, 2, 1, 0]
    assert seen_steps == [4, 3, 2, 1, 0]

    by_lvl = {lvl.pwrlevel: lvl for lvl in report.levels}
    assert "GPU_UNDERUTILIZED" in by_lvl[4].data_quality_flags
    assert "THERMAL_THROTTLED" in by_lvl[0].data_quality_flags
    assert by_lvl[2].gpu_bus_mean_mhz == pytest.approx(6864.0)
    assert by_lvl[2].power_median_w == pytest.approx(4.9)


def test_konabess_bus_min_anomaly_and_vf_knee_detection(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = FakeAdb()
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline)

    metrics_by_pwr = {
        0: PerfettoMetrics(frame_count=100, avg_fps=60.0, low_1pct_fps=58.0, low_0_1pct_fps=54.0, p99_frame_ms=17.0, jank_ratio_pct=1.0, frametime_cv=0.05),
        1: PerfettoMetrics(frame_count=100, avg_fps=59.9, low_1pct_fps=57.0, low_0_1pct_fps=52.0, p99_frame_ms=17.5, jank_ratio_pct=1.2, frametime_cv=0.06),
        2: PerfettoMetrics(frame_count=100, avg_fps=59.5, low_1pct_fps=56.0, low_0_1pct_fps=50.0, p99_frame_ms=18.2, jank_ratio_pct=1.6, frametime_cv=0.07),
        3: PerfettoMetrics(frame_count=100, avg_fps=48.0, low_1pct_fps=43.0, low_0_1pct_fps=38.0, p99_frame_ms=23.0, jank_ratio_pct=6.0, frametime_cv=0.11),
        4: PerfettoMetrics(frame_count=100, avg_fps=32.0, low_1pct_fps=27.0, low_0_1pct_fps=22.0, p99_frame_ms=34.0, jank_ratio_pct=14.0, frametime_cv=0.20),
    }
    # Level 4 (290 MHz) draws 5.8W (>= 90% of 650 MHz 4.8W and 770 MHz 6.2W) -> bus_min pinned high!
    power_by_pwr = {0: 8.5, 1: 6.2, 2: 4.8, 3: 4.0, 4: 5.8}

    auditor = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb, power_by_pwr),
        perfetto_runner=ScriptedPerfettoRunner(metrics_by_pwr),  # type: ignore[arg-type]
        safety=safety,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    report = auditor.run_audit("com.miHoYo.GenshinImpact", output_dir=tmp_path)

    by_lvl = {lvl.pwrlevel: lvl for lvl in report.levels}
    assert by_lvl[4].bus_min_anomaly_warning is True
    assert by_lvl[2].bus_min_anomaly_warning is False
    assert any(item["pwrlevel"] == 4 for item in report.bus_min_anomalies)
    assert report.vf_knee_levels[0]["pwrlevel"] == 2
    assert report.vf_knee_levels[0]["freq_mhz"] == 650

    out_json = tmp_path / "konabess_audit.json"
    report.save(out_json)
    reloaded = KonabessAuditReport.load(out_json)
    assert reloaded.dmesg_start_marker == report.dmesg_start_marker
    assert len(reloaded.levels) == 5


def test_konabess_restores_baseline_on_keyboard_interrupt_and_safety_abort(tmp_path: Path) -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = FakeAdb()
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline)

    class InterruptRunner:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            raise KeyboardInterrupt("user ctrl-c")

    auditor = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb, {0: 5.0}),
        perfetto_runner=InterruptRunner(),  # type: ignore[arg-type]
        safety=safety,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    with pytest.raises(KeyboardInterrupt):
        auditor.run_audit("com.miHoYo.GenshinImpact", output_dir=tmp_path)
    assert adb.sysfs_state[caps.gpu.min_pwrlevel_path] == "4"
    assert adb.sysfs_state[caps.gpu.max_pwrlevel_path] == "0"

    class AbortRunner:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            raise SafetyAbortError("t_batt_c 47.5 >= 47.0")

    auditor2 = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb, {0: 5.0}),
        perfetto_runner=AbortRunner(),  # type: ignore[arg-type]
        safety=safety,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    report2 = auditor2.run_audit("com.miHoYo.GenshinImpact", output_dir=tmp_path)
    assert len(report2.levels) == 1
    assert report2.levels[0].stability_status == "INVALID"
    assert adb.sysfs_state[caps.gpu.min_pwrlevel_path] == "4"
    assert adb.sysfs_state[caps.gpu.max_pwrlevel_path] == "0"


def test_konabess_watchdog_abort_and_dmesg_drop_resilience(tmp_path: Path) -> None:
    import time

    caps = _make_caps()
    baseline = _make_baseline()
    adb = FakeAdb()
    safety = SafetyGuard(adb=adb, caps=caps, baseline=baseline, watchdog_interval_s=0.05)

    class HotTelemetry:
        def __init__(self, _adb: FakeAdb, _caps: DeviceCapabilities) -> None:
            pass

        def start(self) -> None:
            pass

        def get_latest(self) -> TelemetrySample:
            return TelemetrySample(
                ts_ms=9999,
                batt_status="Discharging",
                batt_pct=80,
                power_mw=6000.0,
                t_batt_c=48.0,
                t_skin_c=40.0,
                t_soc_c=70.0,
            )

        def stop(self) -> list[TelemetrySample]:
            return [self.get_latest()]

        @staticmethod
        def summarize(samples: list[TelemetrySample], target: TelemetryTarget | None = None) -> TelemetrySummary:
            return TelemetryStream.summarize(samples, target=target)

    class SlowRunner:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            time.sleep(0.25)
            return PerfettoMetrics(
                frame_count=100,
                avg_fps=60.0,
                low_1pct_fps=58.0,
                low_0_1pct_fps=55.0,
                p99_frame_ms=17.0,
                jank_ratio_pct=1.0,
                frametime_cv=0.05,
            )

    auditor = KonabessAuditor(
        adb=adb,
        caps=caps,
        telemetry_cls=HotTelemetry,
        perfetto_runner=SlowRunner(),  # type: ignore[arg-type]
        safety=safety,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    report = auditor.run_audit("com.miHoYo.GenshinImpact", output_dir=tmp_path)
    assert len(report.levels) == 1
    assert report.levels[0].stability_status == "INVALID"
    assert "SAFETY_ABORT" in (report.levels[0].invalid_reason or "")
    assert len(safety.restore_calls) >= 1

    # Verify dmesg drop inside except Exception still calls emergency_restore cleanly
    class DropAdb(FakeAdb):
        def __init__(self) -> None:
            super().__init__()
            self._calls = 0

        def get_dmesg_tail(self, lines: int = 200) -> str:
            self._calls += 1
            if self._calls > 1:
                raise RuntimeError("Wi-Fi ADB disconnected")
            return super().get_dmesg_tail(lines=lines)

    class CrashRunner:
        def run_and_analyze(self, config: PerfettoConfig, trace_path: Path) -> PerfettoMetrics:
            raise RuntimeError("perfetto crash")

    adb3 = DropAdb()
    safety3 = SafetyGuard(adb=adb3, caps=caps, baseline=baseline)
    auditor3 = KonabessAuditor(
        adb=adb3,
        caps=caps,
        telemetry_cls=_make_telemetry_factory(adb3, {0: 5.0}),
        perfetto_runner=CrashRunner(),  # type: ignore[arg-type]
        safety=safety3,
        cooldown=FakeCooldown(),
        baseline=baseline,
    )
    rep3 = auditor3.run_audit("com.miHoYo.GenshinImpact", output_dir=tmp_path)
    assert rep3.levels[0].stability_status == "INVALID"
    assert len(safety3.restore_calls) >= 1
