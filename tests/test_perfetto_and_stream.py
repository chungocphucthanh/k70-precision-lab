"""Comprehensive offline unit tests for builder-core (lab core, telemetry, Perfetto, safety)."""

from __future__ import annotations

import io
import math
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import lab
from lab import (
    AdbConnectionError,
    GpuFaultError,
    K70PLabError,
    PreflightError,
    SafetyAbortError,
    SensorReadError,
    __version__,
)
from lab.adb_bridge import AdbBridge, CommandResult
from lab.cooldown_gate import CooldownConfig, CooldownGate
from lab.discovery import (
    CpuPolicyCapability,
    DeviceCapabilities,
    DeviceDiscovery,
    DisplayCapability,
    GpuCapability,
    GpuDevfreqPaths,
    GpuPwrLevel,
    PowerCalibration,
    StockBaseline,
    ThermalZoneInfo,
    ThermalZonesCapability,
    UclampCapability,
    WaltPaths,
)
from lab.perfetto_runner import PerfettoConfig, PerfettoMetrics, PerfettoRunner
from lab.preflight import PreflightChecker
from lab.safety import SafetyGuard, SafetyThresholds
from lab.telemetry_stream import TelemetrySample, TelemetryStream, TelemetryTarget


def _make_caps() -> DeviceCapabilities:
    return DeviceCapabilities(
        discovered_at="2026-11-25T16:00:00Z",
        device_serial="192.168.1.50:5555",
        device_model="23117RK66C",
        soc="SM8650",
        kernel_release="6.1.75-android14",
        android_sdk=36,
        cpu_policies={
            "policy0": CpuPolicyCapability(
                policy_id=0,
                affected_cpus=[0, 1],
                scaling_available_frequencies=[307200, 1056000, 2265600],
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
                scaling_available_frequencies=[499200, 1440000, 3148800],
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
                scaling_available_frequencies=[614400, 1747200, 3302400],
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
            battery=ThermalZoneInfo(
                zone_path="/sys/class/thermal/thermal_zone32/temp",
                type="battery",
                scale_to_c=0.001,
            ),
            skin=ThermalZoneInfo(
                zone_path="/sys/class/thermal/thermal_zone18/temp",
                type="xo-therm",
                scale_to_c=0.001,
            ),
            soc=ThermalZoneInfo(
                zone_path="/sys/class/thermal/thermal_zone4/temp",
                type="cpu-0-0-usr",
                scale_to_c=0.001,
            ),
        ),
        power_calibration=PowerCalibration(
            current_now_path="/sys/class/power_supply/battery/current_now",
            voltage_now_path="/sys/class/power_supply/battery/voltage_now",
            status_path="/sys/class/power_supply/battery/status",
            capacity_path="/sys/class/power_supply/battery/capacity",
            current_sign=-1,
            current_unit_scale=0.001,
            voltage_unit_scale=0.000001,
            verified_idle_power_w=1.5,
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


def _ok(stdout: str = "", stderr: str = "", rc: int = 0) -> CommandResult:
    return CommandResult(returncode=rc, stdout=stdout, stderr=stderr, duration_s=0.01)


class _FakeStreamProc:
    """Thread-safe fake subprocess.Popen for TelemetryStream tests."""

    def __init__(
        self,
        stdout_lines: list[str] | None = None,
        stderr_lines: list[str] | None = None,
        returncode_on_exit: int | None = 0,
        block_until_terminated: bool = True,
        line_delay_s: float = 0.0,
    ) -> None:
        self._stdout_lines = list(stdout_lines or [])
        self._stderr_lines = list(stderr_lines or [])
        self._rc_on_exit = returncode_on_exit
        self._block = block_until_terminated
        self._line_delay_s = line_delay_s
        self._terminated = False
        self._rc: int | None = None if block_until_terminated else returncode_on_exit
        self.stdout = self._LineIter(self, self._stdout_lines, is_stdout=True)
        self.stderr = self._LineIter(self, self._stderr_lines, is_stdout=False)

    class _LineIter:
        def __init__(self, parent: "_FakeStreamProc", lines: list[str], is_stdout: bool) -> None:
            self._parent = parent
            self._lines = lines
            self._idx = 0
            self._is_stdout = is_stdout

        def readline(self) -> str:
            if self._idx < len(self._lines):
                if self._is_stdout and self._parent._line_delay_s > 0:
                    time.sleep(self._parent._line_delay_s)
                line = self._lines[self._idx]
                self._idx += 1
                return line
            if self._parent._block:
                while not self._parent._terminated:
                    time.sleep(0.01)
            return ""

    def poll(self) -> int | None:
        return self._rc

    def terminate(self) -> None:
        self._terminated = True
        self._rc = 0

    def kill(self) -> None:
        self._terminated = True
        self._rc = -9

    def wait(self, timeout: float | None = None) -> int:
        self._terminated = True
        if self._rc is None:
            self._rc = self._rc_on_exit if self._rc_on_exit is not None else 0
        return self._rc


class _FakeTraceProcessor:
    def __init__(self, responses: dict[str, list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.closed = False
        self.queries: list[str] = []

    def query(self, sql: str) -> list[dict[str, Any]]:
        self.queries.append(sql)
        if "FROM trace_bounds" in sql:
            return self.responses.get("trace_bounds", [])
        if "FROM actual_frame_timeline_slice" in sql:
            return self.responses.get("frames", [])
        if "FROM counter c" in sql and "cpu_counter_track" in sql:
            return self.responses.get("cpu", [])
        if "FROM counter c" in sql and "counter_track" in sql:
            return self.responses.get("gpu", [])
        return []

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Exceptions & ADB Bridge
# ---------------------------------------------------------------------------


def test_exception_hierarchy_and_reexports() -> None:
    assert __version__ == "1.0.0"
    assert issubclass(AdbConnectionError, K70PLabError)
    assert issubclass(PreflightError, K70PLabError)
    assert issubclass(SensorReadError, K70PLabError)
    assert issubclass(SafetyAbortError, K70PLabError)
    assert issubclass(GpuFaultError, K70PLabError)

    from lab import adb_bridge, safety

    for exc_cls in (
        K70PLabError,
        AdbConnectionError,
        PreflightError,
        SensorReadError,
        SafetyAbortError,
        GpuFaultError,
    ):
        assert getattr(adb_bridge, exc_cls.__name__) is exc_cls
        assert getattr(safety, exc_cls.__name__) is exc_cls
        assert getattr(lab, exc_cls.__name__) is exc_cls


def test_adb_bridge_wifi_root_sysfs_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    adb = AdbBridge(serial="usb123")
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        calls.append(cmd)
        joined = " ".join(cmd)
        proc = MagicMock()
        proc.poll.return_value = 0
        if "su -c 'id'" in joined:
            proc.communicate.return_value = ("uid=0(root) gid=0(root)\n", "")
            proc.returncode = 0
        elif "tcpip 5555" in joined:
            proc.communicate.return_value = ("restarting in TCP mode port: 5555\n", "")
            proc.returncode = 0
        elif "ip -4 route" in joined:
            proc.communicate.return_value = ("1.1.1.1 via 192.168.1.1 dev wlan0 src 192.168.1.42\n", "")
            proc.returncode = 0
        elif "connect 192.168.1.42:5555" in joined:
            proc.communicate.return_value = ("connected to 192.168.1.42:5555\n", "")
            proc.returncode = 0
        elif "cat /sys/test" in joined:
            proc.communicate.return_value = ("12345\n", "")
            proc.returncode = 0
        elif "printf '%s' 12345 > /sys/test" in joined:
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
        else:
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    assert adb.verify_root() == 0
    adb.enable_tcpip(5555)
    ip = adb.detect_wlan_ip()
    assert ip == "192.168.1.42"
    target = adb.connect_wifi(ip, 5555)
    assert target == "192.168.1.42:5555"
    assert adb.serial == "192.168.1.42:5555"
    adb.write_sysfs("/sys/test", 12345, verify=True)

    # Active proc cleanup
    orphan = MagicMock()
    orphan.poll.return_value = None
    adb._register_proc(orphan)
    assert adb.cleanup_processes() == 1
    orphan.terminate.assert_called_once()
    assert len(adb._active_procs) == 0


def test_adb_bridge_root_failure_and_write_verify_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adb = AdbBridge(serial="s1")
    monkeypatch.setattr(adb, "shell", lambda *a, **kw: _ok("uid=2000(shell)\n"))
    with pytest.raises(AdbConnectionError, match="uid=0"):
        adb.verify_root()

    monkeypatch.setattr(adb, "shell", lambda *a, **kw: _ok("999\n"))
    with pytest.raises(SensorReadError, match="verification failed"):
        adb.write_sysfs("/sys/foo", 123, verify=True)


# ---------------------------------------------------------------------------
# 2. Preflight Checker
# ---------------------------------------------------------------------------


def test_preflight_blocks_conflicting_module_and_charging() -> None:
    adb = MagicMock(spec=AdbBridge)
    adb.serial = "192.168.1.42:5555"
    adb.get_serial.return_value = "192.168.1.42:5555"
    adb.verify_root.return_value = 0

    def fake_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        if "/data/adb/modules" in cmd:
            return _ok("uperf\nk70p_runtime\n")
        if "thermal_zone" in cmd:
            return _ok("35000\n")
        if "dumpsys power" in cmd:
            return _ok("mWakefulness=Awake\n")
        return _ok("")

    adb.shell.side_effect = fake_shell
    adb.read_sysfs.side_effect = lambda path, su=True: (
        "Charging" if "status" in path else "85"
    )

    checker = PreflightChecker(adb)
    report = checker.run_all(require_screen_on=True, max_start_batt_temp_c=40.0)
    assert report.ok is False
    assert report.checks["no_conflicting_modules"] is False
    assert report.checks["battery_discharging"] is False
    assert "uperf" in report.conflicting_modules
    assert any("uperf" in e for e in report.errors)
    assert any("Discharging" in e for e in report.errors)

    # Bypassing conflicting module still blocks on Charging
    report_bypass = checker.run_all(allow_conflicting_modules=True)
    assert report_bypass.checks["no_conflicting_modules"] is True
    assert report_bypass.ok is False


def test_preflight_passes_and_brightness_lock_restore() -> None:
    adb = MagicMock(spec=AdbBridge)
    adb.serial = "192.168.1.42:5555"
    adb.get_serial.return_value = "192.168.1.42:5555"
    adb.verify_root.return_value = 0
    written_cmds: list[str] = []

    def fake_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        written_cmds.append(cmd)
        if "/data/adb/modules" in cmd:
            return _ok("k70p_runtime\n")
        if "thermal_zone" in cmd:
            return _ok("34500\n")
        if "dumpsys power" in cmd:
            return _ok("Display Power: state=ON\n")
        if cmd == "settings get system screen_brightness_mode":
            return _ok("1\n")
        if cmd == "settings get system screen_brightness":
            return _ok("180\n")
        return _ok("")

    adb.shell.side_effect = fake_shell
    adb.read_sysfs.side_effect = lambda path, su=True: (
        "Discharging" if "status" in path else "78"
    )

    checker = PreflightChecker(adb)
    report = checker.run_all()
    assert report.ok is True
    assert report.battery_status == "Discharging"
    assert report.battery_pct == 78
    assert report.battery_temp_c == 34.5

    saved = checker.lock_brightness(120)
    assert saved == {"screen_brightness_mode": "1", "screen_brightness": "180"}
    checker.restore_brightness()
    assert any("settings put system screen_brightness 120" in c for c in written_cmds)
    assert any("settings put system screen_brightness 180" in c for c in written_cmds)
    assert any("settings put system screen_brightness_mode 1" in c for c in written_cmds)


# ---------------------------------------------------------------------------
# 3. Device Discovery & Calibration
# ---------------------------------------------------------------------------


def test_device_discovery_and_stock_baseline_roundtrip(tmp_path: Path) -> None:
    adb = MagicMock(spec=AdbBridge)
    adb.get_serial.return_value = "192.168.1.42:5555"

    sysfs_map = {
        "/sys/devices/system/cpu/cpufreq/policy0/scaling_available_frequencies": "307200 1056000 2265600",
        "/sys/devices/system/cpu/cpufreq/policy0/affected_cpus": "0 1",
        "/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq": "307200",
        "/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq": "2265600",
        "/sys/devices/system/cpu/cpufreq/policy0/walt/up_rate_limit_us": "500",
        "/sys/devices/system/cpu/cpufreq/policy0/walt/down_rate_limit_us": "2000",
        "/sys/devices/system/cpu/cpufreq/policy0/walt/hispeed_load": "90",
        "/sys/devices/system/cpu/cpufreq/policy2/scaling_available_frequencies": "499200 1996800 3148800",
        "/sys/devices/system/cpu/cpufreq/policy2/affected_cpus": "2 3 4",
        "/sys/devices/system/cpu/cpufreq/policy2/scaling_min_freq": "499200",
        "/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq": "3148800",
        "/sys/devices/system/cpu/cpufreq/policy5/scaling_available_frequencies": "499200 1996800 2956800",
        "/sys/devices/system/cpu/cpufreq/policy5/affected_cpus": "5 6",
        "/sys/devices/system/cpu/cpufreq/policy5/scaling_min_freq": "499200",
        "/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq": "2956800",
        "/sys/devices/system/cpu/cpufreq/policy7/scaling_available_frequencies": "614400 2380800 3302400",
        "/sys/devices/system/cpu/cpufreq/policy7/affected_cpus": "7",
        "/sys/devices/system/cpu/cpufreq/policy7/scaling_min_freq": "614400",
        "/sys/devices/system/cpu/cpufreq/policy7/scaling_max_freq": "3302400",
        "/sys/class/kgsl/kgsl-3d0/min_pwrlevel": "5",
        "/sys/class/kgsl/kgsl-3d0/max_pwrlevel": "0",
        "/sys/class/kgsl/kgsl-3d0/bus_split": "1",
        "/sys/class/kgsl/kgsl-3d0/gpu_available_frequencies": "903000000 770000000 650000000 290000000",
        "/sys/class/power_supply/battery/status": "Discharging",
        "/sys/class/power_supply/battery/current_now": "-350000",
        "/sys/class/power_supply/battery/voltage_now": "4100000",
        "/dev/cpuctl/top-app/cpu.uclamp.min": "0.00",
        "/dev/cpuctl/top-app/cpu.uclamp.max": "max",
        "/proc/sys/vm/swappiness": "100",
        "/proc/sys/vm/vfs_cache_pressure": "100",
        "/proc/sys/vm/dirty_ratio": "20",
        "/proc/sys/vm/dirty_background_ratio": "10",
        "/proc/sys/vm/page_cluster": "0",
        "/sys/devices/virtual/mi_display/disp_feature/disp-DSI-0/dfps_enable": "1",
    }

    adb.read_sysfs.side_effect = lambda p, su=True: sysfs_map[p]

    def fake_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        if cmd == "getprop ro.product.model":
            return _ok("23117RK66C\n")
        if cmd == "getprop ro.soc.model":
            return _ok("SM8650\n")
        if cmd == "uname -r":
            return _ok("6.1.75\n")
        if cmd == "getprop ro.build.version.sdk":
            return _ok("36\n")
        if cmd.startswith("test -f "):
            p = cmd[len("test -f ") :].strip("'")
            if p in sysfs_map or "policy0/walt/" in p:
                return _ok("", rc=0)
            return _ok("", rc=1)
        if cmd.startswith("test -w "):
            return _ok("", rc=0)
        if "thermal_zone*" in cmd:
            return _ok(
                "/sys/class/thermal/thermal_zone4|cpu-0-0-usr|48200\n"
                "/sys/class/thermal/thermal_zone12|quiet-therm|34100\n"
                "/sys/class/thermal/thermal_zone18|xo-therm|33800\n"
                "/sys/class/thermal/thermal_zone32|battery|33500\n"
            )
        if cmd == "settings get system screen_brightness":
            return _ok("120\n")
        if cmd == "settings get system screen_brightness_mode":
            return _ok("0\n")
        if cmd == "settings get global stay_on_while_plugged_in":
            return _ok("0\n")
        return _ok("")

    adb.shell.side_effect = fake_shell

    disc = DeviceDiscovery(adb)
    # Speed up calibrate_power by avoiding 3s sleep
    caps = disc.discover_capabilities(verify_idle_power=True)
    assert caps.schema_version == "1.0.0"
    assert set(caps.cpu_policies.keys()) == {"policy0", "policy2", "policy5", "policy7"}
    assert caps.gpu.freq_direction == "descending_pwrlevel"
    assert caps.gpu.pwrlevel_table[0].freq_mhz == 903
    assert caps.thermal_zones.skin.type == "xo-therm"
    assert caps.power_calibration.current_sign == -1
    assert 1.40 <= caps.power_calibration.verified_idle_power_w <= 1.50

    baseline = disc.capture_stock_baseline(caps)
    assert baseline.android_settings["system"]["screen_brightness"] == "120"
    assert baseline.dfps_enable == 1

    caps_path = tmp_path / "capabilities.json"
    base_path = tmp_path / "stock_baseline.json"
    disc.save_capabilities(caps, caps_path)
    disc.save_stock_baseline(baseline, base_path)
    assert disc.load_capabilities(caps_path) == caps
    assert disc.load_stock_baseline(base_path) == baseline


# ---------------------------------------------------------------------------
# 4. Telemetry Stream: mksh Safety, Healthcheck, stderr, & Summary Math
# ---------------------------------------------------------------------------


def test_telemetry_remote_loop_mksh_safe() -> None:
    caps = _make_caps()
    adb = MagicMock(spec=AdbBridge)
    stream = TelemetryStream(adb, caps)
    cmd = stream.build_remote_loop_command()

    assert "\r" not in cmd
    assert "<<" not in cmd
    assert "[[" not in cmd
    assert "((" not in cmd
    assert "&>" not in cmd
    assert "source " not in cmd
    assert "function " not in cmd
    assert not re.search(r"\$\{[^}]*[%|#][^}]*\|", cmd)
    assert ",".join(TelemetryStream.CSV_HEADER) in cmd
    assert "-999" not in cmd
    assert '"NA"' in cmd or "'NA'" in cmd or "=NA" in cmd


def test_telemetry_parse_na_and_daemon_override_formula() -> None:
    row_na = (
        "1000,Discharging,80,NA,36.20,NA,62.00,"
        "1056000,1958400,1440000,2553600,1440000,2553600,1747200,2860800,"
        "650,1,1,5,NA,0.000"
    )
    sample = TelemetryStream.parse_csv_row(row_na)
    assert sample.power_mw is None
    assert sample.t_skin_c is None
    assert sample.psi_mem_some10 is None
    assert sample.t_batt_c == 36.2
    assert sample.gpu_mhz == 650

    target = TelemetryTarget(
        p0_max_khz=1958400,
        p7_max_khz=2860800,
        gpu_max_lvl=1,
        gpu_min_lvl=5,
        gpu_freq_direction="descending_pwrlevel",
    )
    samples = [
        # 1. Exact match
        TelemetrySample(
            ts_ms=0,
            power_mw=4000.0,
            t_batt_c=36.0,
            t_skin_c=37.0,
            t_soc_c=60.0,
            p0_max_khz=1958400,
            p7_max_khz=2860800,
            gpu_max_lvl=1,
            gpu_min_lvl=5,
            gpu_therm_lvl=1,
        ),
        # 2. Overridden by thermal_pwrlevel > target.gpu_max_lvl (descending)
        TelemetrySample(
            ts_ms=30000,
            power_mw=5000.0,
            t_batt_c=36.5,
            t_skin_c=37.5,
            t_soc_c=65.0,
            p0_max_khz=1958400,
            p7_max_khz=2860800,
            gpu_max_lvl=1,
            gpu_min_lvl=5,
            gpu_therm_lvl=2,
        ),
        # 3. Overridden by p7_max_khz mismatch
        TelemetrySample(
            ts_ms=60000,
            power_mw=None,
            t_batt_c=37.0,
            t_skin_c=38.0,
            t_soc_c=66.0,
            p0_max_khz=1958400,
            p7_max_khz=2380800,
            gpu_max_lvl=1,
            gpu_min_lvl=5,
            gpu_therm_lvl=1,
        ),
        # 4. All target fields None -> skipped from denominator!
        TelemetrySample(ts_ms=90000, power_mw=6000.0, t_batt_c=37.5),
    ]

    summary = TelemetryStream.summarize(samples, target=target)
    assert summary.sample_count == 4
    assert summary.valid_power_samples == 3
    assert summary.avg_power_w == pytest.approx(5.0, rel=1e-6)
    assert summary.t_batt_start_c == 36.0
    assert summary.t_batt_peak_c == 37.5
    assert summary.dt_batt_dt_c_per_min == pytest.approx(1.0, rel=1e-4)
    # 2 overridden out of 3 valid-target samples = 66.666...%
    assert summary.daemon_override_pct == pytest.approx(200.0 / 3.0, rel=1e-4)


def test_telemetry_startup_healthcheck_captures_stderr_on_failure(tmp_path: Path) -> None:
    caps = _make_caps()

    # Case 1: Early exit with stderr -> raises AdbConnectionError containing stderr
    adb = MagicMock(spec=AdbBridge)
    early_proc = _FakeStreamProc(
        stdout_lines=["ts_ms,batt_status\n"],
        stderr_lines=["su: permission denied\n"],
        returncode_on_exit=1,
        block_until_terminated=False,
    )
    adb.popen_su_stream.return_value = early_proc
    stream = TelemetryStream(adb, caps, startup_timeout_s=0.5)
    with pytest.raises(AdbConnectionError, match="su: permission denied"):
        stream.start()
    adb.close_stream.assert_called_once_with(early_proc)

    # Case 2: Timeout waiting for first valid CSV sample -> raises SensorReadError with stderr
    adb2 = MagicMock(spec=AdbBridge)
    hang_proc = _FakeStreamProc(
        stdout_lines=[",".join(TelemetryStream.CSV_HEADER) + "\n"],
        stderr_lines=["can't open /sys/class/thermal/thermal_zone32/temp\n"],
        block_until_terminated=True,
    )
    adb2.popen_su_stream.return_value = hang_proc
    stream2 = TelemetryStream(adb2, caps, startup_timeout_s=0.15)
    with pytest.raises(SensorReadError, match="thermal_zone32"):
        stream2.start()
    adb2.close_stream.assert_called_once_with(hang_proc)

    # Case 3: Healthy stream writes CSV & captures stderr concurrently
    adb3 = MagicMock(spec=AdbBridge)
    valid_row = (
        "1700000000000,Discharging,85,4200.0,35.5,35.8,60.2,"
        "1056000,2265600,1440000,3148800,1440000,2956800,1747200,3302400,"
        "650,0,0,5,0.100,0.000\n"
    )
    ok_proc = _FakeStreamProc(
        stdout_lines=[",".join(TelemetryStream.CSV_HEADER) + "\n", valid_row],
        stderr_lines=["minor warning\n"],
        block_until_terminated=True,
    )
    adb3.popen_su_stream.return_value = ok_proc
    csv_out = tmp_path / "telemetry.csv"
    stream3 = TelemetryStream(adb3, caps, csv_path=csv_out, startup_timeout_s=1.0)
    stream3.start()
    samples = stream3.stop()
    assert len(samples) == 1
    assert samples[0].batt_pct == 85
    assert "minor warning" in stream3.get_stderr_tail()
    assert csv_out.exists()


# ---------------------------------------------------------------------------
# 5. Perfetto Runner (Offline, Lazy Import, Zero-Frame Guard, Math)
# ---------------------------------------------------------------------------


def test_perfetto_lazy_import_and_pbtxt_render() -> None:
    assert "perfetto" not in sys.modules
    runner = PerfettoRunner(trace_processor_factory=lambda _p: _FakeTraceProcessor({}))
    pbtxt = runner.render_pbtxt(PerfettoConfig(duration_ms=25000, buffer_size_kb=32768))
    assert "android.surfaceflinger.frametimeline" in pbtxt
    assert "linux.ftrace" in pbtxt
    assert "power/cpu_frequency" in pbtxt
    assert "power/gpu_frequency" in pbtxt
    assert "kgsl/kgsl_pwrlevel" in pbtxt
    assert "thermal/thermal_temperature" in pbtxt
    assert "duration_ms: 25000" in pbtxt
    assert "size_kb: 32768" in pbtxt
    assert "perfetto" not in sys.modules


def test_perfetto_empty_trace_and_zero_frames_guard(tmp_path: Path) -> None:
    empty_trace = tmp_path / "empty.pftrace"
    empty_trace.write_bytes(b"")
    runner = PerfettoRunner(trace_processor_factory=lambda _p: _FakeTraceProcessor({}))
    metrics_empty = runner.analyze_trace(empty_trace, PerfettoConfig())
    assert metrics_empty.frame_count == 0
    assert metrics_empty.avg_fps == 0.0
    assert metrics_empty.invalid_reason == "NO_FRAMES_CAPTURED"

    nonempty_trace = tmp_path / "no_frames.pftrace"
    nonempty_trace.write_bytes(b"dummy")
    tp = _FakeTraceProcessor(
        {
            "trace_bounds": [{"start_ts": 0, "end_ts": 20_000_000_000}],
            "frames": [],
        }
    )
    runner2 = PerfettoRunner(trace_processor_factory=lambda _p: tp)
    metrics_zero = runner2.analyze_trace(
        nonempty_trace, PerfettoConfig(target_package="com.missing.app")
    )
    assert tp.closed is True
    assert metrics_zero.frame_count == 0
    assert metrics_zero.invalid_reason == "NO_FRAMES_CAPTURED"
    assert not math.isnan(metrics_zero.avg_fps)


def test_perfetto_warmup_dedup_metrics_and_throttle_onset(tmp_path: Path) -> None:
    trace_file = tmp_path / "sample.pftrace"
    trace_file.write_bytes(b"dummy")

    warmup_s = 5.0
    cutoff_ns = 5_000_000_000
    end_ns = 25_000_000_000  # 20s post-warmup

    frames: list[dict[str, Any]] = [
        # Pre-warmup frame (must be filtered out)
        {
            "ts_ns": 1_000_000_000,
            "actual_dur_ns": 10_000_000,
            "display_frame_token": 1,
            "present_type": "Presented",
            "jank_type": "None",
            "on_time_finish": 1,
            "process_name": "com.miHoYo.GenshinImpact",
        },
        # Dropped frame (must be filtered out)
        {
            "ts_ns": cutoff_ns + 50_000_000,
            "actual_dur_ns": 16_000_000,
            "display_frame_token": 999,
            "present_type": "Dropped Frame",
            "jank_type": "App Deadline Missed",
            "on_time_finish": 0,
            "process_name": "com.miHoYo.GenshinImpact",
        },
    ]

    # 101 presented frames spaced at ~16.667ms (60 FPS), with duplicate token for frame 10
    step_ns = 16_666_667
    for idx in range(101):
        ts = cutoff_ns + idx * step_ns
        frames.append(
            {
                "ts_ns": ts,
                "actual_dur_ns": 8_000_000,
                "display_frame_token": 100 + idx,
                "present_type": "Presented",
                "jank_type": "App Deadline Missed" if idx == 50 else "None",
                "on_time_finish": 0 if idx == 50 else 1,
                "process_name": "com.miHoYo.GenshinImpact",
            }
        )
    # Duplicate multi-layer surface entry for display_frame_token 110
    frames.append(
        {
            "ts_ns": cutoff_ns + 10 * step_ns + 100_000,
            "actual_dur_ns": 7_900_000,
            "display_frame_token": 110,
            "present_type": "Presented",
            "jank_type": "None",
            "on_time_finish": 1,
            "process_name": "com.miHoYo.GenshinImpact",
        }
    )

    # CPU7 drops from 3302400 kHz to 1747200 kHz at t = cutoff_ns + 10s
    cpu_rows = [
        {"ts_ns": cutoff_ns, "freq_khz": 3302400, "cpu_id": 7},
        {"ts_ns": cutoff_ns + 10_000_000_000, "freq_khz": 1747200, "cpu_id": 7},
    ]
    gpu_rows = [
        {"ts_ns": cutoff_ns, "raw_value": 650000000, "track_name": "gpufreq"},
        {"ts_ns": cutoff_ns + 10_000_000_000, "raw_value": 525000000, "track_name": "gpufreq"},
    ]

    tp = _FakeTraceProcessor(
        {
            "trace_bounds": [{"start_ts": 0, "end_ts": end_ns}],
            "frames": frames,
            "cpu": cpu_rows,
            "gpu": gpu_rows,
        }
    )
    runner = PerfettoRunner(trace_processor_factory=lambda _p: tp)
    metrics = runner.analyze_trace(
        trace_file,
        PerfettoConfig(warmup_s=warmup_s, target_package="com.miHoYo.GenshinImpact"),
    )

    assert metrics.invalid_reason is None
    assert metrics.frame_count == 101
    assert metrics.avg_fps == pytest.approx(60.0, rel=1e-2)
    assert metrics.jank_ratio_pct == pytest.approx(100.0 / 101.0, rel=1e-2)
    assert metrics.cpu_freq_dist_mhz["policy7"][3302] == pytest.approx(0.5, rel=1e-3)
    assert metrics.cpu_freq_dist_mhz["policy7"][1747] == pytest.approx(0.5, rel=1e-3)
    assert metrics.gpu_freq_dist_mhz[650] == pytest.approx(0.5, rel=1e-3)
    assert metrics.gpu_freq_dist_mhz[525] == pytest.approx(0.5, rel=1e-3)
    assert metrics.throttle_onset_s is not None and metrics.throttle_onset_s >= 10.0


# ---------------------------------------------------------------------------
# 6. Cooldown Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_batt",
    ["-999", "0", "80000", "95000", "nan", "inf"],
)
def test_cooldown_gate_rejects_invalid_sensors(bad_batt: str) -> None:
    caps = _make_caps()
    adb = MagicMock(spec=AdbBridge)
    adb.read_sysfs.side_effect = lambda p, su=True: (
        "Discharging"
        if "status" in p
        else (bad_batt if p == caps.thermal_zones.battery.zone_path else "35000")
    )
    gate = CooldownGate(adb, caps, CooldownConfig(poll_interval_s=0.01, max_wait_s=0.1))
    with pytest.raises(SensorReadError):
        gate.wait_until_cool()


def test_cooldown_gate_aborts_on_charging_and_validates_stability() -> None:
    caps = _make_caps()
    adb = MagicMock(spec=AdbBridge)
    adb.read_sysfs.side_effect = lambda p, su=True: (
        "Charging" if "status" in p else "35000"
    )
    gate = CooldownGate(adb, caps, CooldownConfig(poll_interval_s=0.01))
    with pytest.raises(SafetyAbortError, match="Charging"):
        gate.wait_until_cool()

    # Stability window + start_temp_c tolerance mode
    batt_seq = iter(["38000", "36600", "36400", "36300", "36200"])
    adb2 = MagicMock(spec=AdbBridge)
    adb2.read_sysfs.side_effect = lambda p, su=True: (
        "Discharging"
        if "status" in p
        else (next(batt_seq) if p == caps.thermal_zones.battery.zone_path else "35500")
    )
    gate2 = CooldownGate(
        adb2,
        caps,
        CooldownConfig(
            start_temp_c=36.0,
            start_temp_tolerance_c=0.5,
            target_skin_c=36.0,
            poll_interval_s=0.0,
            max_wait_s=5.0,
            stable_window_samples=3,
        ),
    )
    res = gate2.wait_until_cool()
    assert res.passed is True
    assert res.timed_out is False
    assert res.final_batt_c == pytest.approx(36.2, rel=1e-4)


# ---------------------------------------------------------------------------
# 7. Safety Guard & Rollback Verification
# ---------------------------------------------------------------------------


def _make_baseline() -> StockBaseline:
    from lab.discovery import (
        CpuPolicySnapshot,
        GpuSnapshot,
        UclampSnapshot,
        WaltSnapshot,
    )

    return StockBaseline(
        captured_at="2026-11-25T16:05:00Z",
        cpu_policies={
            "policy0": CpuPolicySnapshot(scaling_min_freq=307200, scaling_max_freq=2265600),
            "policy2": CpuPolicySnapshot(scaling_min_freq=499200, scaling_max_freq=3148800),
            "policy5": CpuPolicySnapshot(scaling_min_freq=499200, scaling_max_freq=2956800),
            "policy7": CpuPolicySnapshot(scaling_min_freq=614400, scaling_max_freq=3302400),
        },
        gpu=GpuSnapshot(min_pwrlevel=5, max_pwrlevel=0, bus_split=1),
        walt={
            "policy0": WaltSnapshot(up_rate_limit_us=500, down_rate_limit_us=2000, hispeed_load=90)
        },
        uclamp=UclampSnapshot(top_app_min="0.00", top_app_max="max"),
        vm={"swappiness": 100},
        dfps_enable=1,
        android_settings={
            "system": {"screen_brightness": "120", "screen_brightness_mode": "0"},
            "global": {"stay_on_while_plugged_in": "0"},
            "secure": {},
        },
    )


def test_safety_thresholds_and_check_sample_aborts() -> None:
    defaults = SafetyThresholds()
    assert defaults.max_batt_c == 45.5
    assert defaults.max_soc_c == 90.0
    assert defaults.heartbeat_timeout_s == 10.0

    caps = _make_caps()
    baseline = _make_baseline()
    adb = MagicMock(spec=AdbBridge)
    guard = SafetyGuard(adb, caps, baseline=baseline)

    # T_batt >= 45.5 triggers SafetyAbortError + full rollback
    with pytest.raises(SafetyAbortError, match="45.50"):
        guard.check_sample(TelemetrySample(ts_ms=1000, t_batt_c=45.5, t_soc_c=70.0))
    assert guard.aborted is True
    assert len(guard.restore_calls) == 1
    written_paths = [c.args[0] for c in adb.write_sysfs.call_args_list]
    assert caps.cpu_policies["policy7"].scaling_max_freq_path in written_paths
    assert caps.gpu.max_pwrlevel_path in written_paths
    assert caps.uclamp.top_app_min_path in written_paths
    assert caps.display.dfps_enable_path in written_paths

    # T_soc >= 90.0 triggers SafetyAbortError
    adb.reset_mock()
    guard2 = SafetyGuard(adb, caps, baseline=baseline)
    with pytest.raises(SafetyAbortError, match="90.00"):
        guard2.check_sample(TelemetrySample(ts_ms=2000, t_batt_c=40.0, t_soc_c=90.0))
    assert guard2.aborted is True


def test_safety_watchdog_heartbeat_timeout_and_context_rollback() -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = MagicMock(spec=AdbBridge)
    aborted_reasons: list[str] = []

    fake_stream = MagicMock(spec=TelemetryStream)
    fake_stream.get_latest.return_value = None

    guard = SafetyGuard(
        adb,
        caps,
        baseline=baseline,
        thresholds=SafetyThresholds(heartbeat_timeout_s=0.12),
        on_abort=aborted_reasons.append,
        watchdog_interval_s=0.02,
    )
    guard.start_watchdog(stream=fake_stream)
    deadline = time.monotonic() + 2.0
    while not guard.aborted and time.monotonic() < deadline:
        time.sleep(0.02)
    guard.stop_watchdog()

    assert guard.aborted is True
    assert aborted_reasons and "heartbeat lost" in aborted_reasons[0].lower()
    assert len(guard.restore_calls) == 1

    # Context manager triggers rollback on Wi-Fi drop (AdbConnectionError) and restores signal handlers
    adb2 = MagicMock(spec=AdbBridge)
    prev_int = signal.getsignal(signal.SIGINT)
    guard2 = SafetyGuard(adb2, caps, baseline=baseline)
    with pytest.raises(AdbConnectionError):
        with guard2:
            raise AdbConnectionError("Wi-Fi ADB connection dropped")

    assert signal.getsignal(signal.SIGINT) is prev_int
    assert guard2.aborted is True
    assert len(guard2.restore_calls) == 1
    shell_cmds = [c.args[0] for c in adb2.shell.call_args_list]
    assert any("settings put system screen_brightness 120" in c for c in shell_cmds)


def test_safety_dmesg_gpu_fault_scanning_with_marker() -> None:
    caps = _make_caps()
    adb = MagicMock(spec=AdbBridge)
    guard = SafetyGuard(adb, caps)

    dmesg = "\n".join(
        [
            "[100.0] kgsl-3d0: gpu page fault before marker",
            "[101.0] K70P_AUDIT_START_12345",
            "[102.0] normal kernel log line",
            "[103.0] kgsl kgsl-3d0: gpu fault addr=0xdeadbeef",
            "[104.0] adreno_gmu_err: GMU firmware hang recovery",
        ]
    )

    faults = guard.scan_dmesg_gpu_faults(dmesg, since_marker="K70P_AUDIT_START_12345")
    assert len(faults) == 2
    assert "before marker" not in "\n".join(faults)

    with pytest.raises(GpuFaultError, match="GPU fault"):
        guard.assert_no_gpu_faults(dmesg, since_marker="K70P_AUDIT_START_12345")

    clean_dmesg = "[101.0] K70P_AUDIT_START_12345\n[102.0] normal ok\n"
    guard.assert_no_gpu_faults(clean_dmesg, since_marker="K70P_AUDIT_START_12345")


def test_perfetto_extract_frame_series(tmp_path: Path) -> None:
    trace_file = tmp_path / "soak.pftrace"
    trace_file.write_bytes(b"dummy")

    warmup_s = 5.0
    cutoff_ns = 5_000_000_000
    frames: list[dict[str, Any]] = [
        # Pre-warmup ignored
        {
            "ts_ns": 1_000_000_000,
            "actual_dur_ns": 8_000_000,
            "display_frame_token": 1,
            "present_type": "Presented",
            "jank_type": "None",
            "on_time_finish": 1,
            "process_name": "com.miHoYo.GenshinImpact",
        }
    ]
    # First 5 frames at ~60 FPS (16.67ms), next 5 frames throttled to ~30 FPS (33.33ms)
    cur_ts = cutoff_ns
    for idx in range(6):
        frames.append(
            {
                "ts_ns": cur_ts,
                "actual_dur_ns": 8_000_000,
                "display_frame_token": 10 + idx,
                "present_type": "Presented",
                "jank_type": "None",
                "on_time_finish": 1,
                "process_name": "com.miHoYo.GenshinImpact",
            }
        )
        cur_ts += 16_666_667
    for idx in range(5):
        cur_ts += 16_666_667  # total step 33.333ms from previous
        frames.append(
            {
                "ts_ns": cur_ts,
                "actual_dur_ns": 8_000_000,
                "display_frame_token": 20 + idx,
                "present_type": "Presented",
                "jank_type": "None",
                "on_time_finish": 1,
                "process_name": "com.miHoYo.GenshinImpact",
            }
        )
        cur_ts += 16_666_667

    tp = _FakeTraceProcessor(
        {
            "trace_bounds": [{"start_ts": 0, "end_ts": 20_000_000_000}],
            "frames": frames,
        }
    )
    runner = PerfettoRunner(trace_processor_factory=lambda _p: tp)
    ts_s, ft_ms = runner.extract_frame_series(
        trace_file,
        PerfettoConfig(warmup_s=warmup_s, target_package="com.miHoYo.GenshinImpact"),
    )
    assert tp.closed is True
    assert len(ts_s) == 10
    assert len(ft_ms) == 10
    assert ts_s[0] >= warmup_s
    assert ft_ms[0] == pytest.approx(16.667, rel=1e-2)
    assert ft_ms[-1] == pytest.approx(33.333, rel=1e-2)

    empty_file = tmp_path / "empty_series.pftrace"
    empty_file.write_bytes(b"")
    assert runner.extract_frame_series(empty_file, PerfettoConfig()) == ([], [])


def test_perfetto_record_trace_selinux_path_and_cleanup(tmp_path: Path) -> None:
    import base64

    # 1. Config is piped via su stdin (no /data/local/tmp push), trace writes to /data/misc/perfetto-traces/
    adb = MagicMock(spec=AdbBridge)
    shell_cmds: list[str] = []

    def fake_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        shell_cmds.append(cmd)
        return _ok("")

    adb.shell.side_effect = fake_shell
    runner = PerfettoRunner(adb=adb)
    cfg = PerfettoConfig(duration_ms=5000)
    out_path = tmp_path / "out.pftrace"
    runner.record_trace(cfg, out_path)

    adb.push.assert_not_called()
    perfetto_cmds = [c for c in shell_cmds if "/system/bin/perfetto" in c]
    assert len(perfetto_cmds) == 1
    assert "-o /data/misc/perfetto-traces/" in perfetto_cmds[0]
    assert "/data/local/tmp/" not in perfetto_cmds[0]
    b64_token = perfetto_cmds[0].split("printf '%s' ")[1].split(" | base64 -d")[0]
    assert base64.b64decode(b64_token).decode("utf-8") == runner.render_pbtxt(cfg)
    pulled_remote = adb.pull.call_args.args[0]
    assert pulled_remote.startswith("/data/misc/perfetto-traces/")
    assert any(c.startswith("rm -f ") and "/data/misc/perfetto-traces/" in c for c in shell_cmds)

    # 2. If direct pull from /data/misc/perfetto-traces/ fails with AdbConnectionError,
    #    fallback uses pull_via_su directly (never /data/local/tmp) and still removes remote trace.
    adb2 = MagicMock(spec=AdbBridge)
    shell_cmds2: list[str] = []
    adb2.shell.side_effect = lambda cmd, su=False, **kw: (shell_cmds2.append(cmd) or _ok(""))
    adb2.pull.side_effect = AdbConnectionError("permission denied")

    runner2 = PerfettoRunner(adb=adb2)
    out_path2 = tmp_path / "out2.pftrace"
    runner2.record_trace(PerfettoConfig(duration_ms=5000), out_path2)

    adb2.push.assert_not_called()
    adb2.pull_via_su.assert_called_once()
    assert adb2.pull_via_su.call_args.args[0].startswith("/data/misc/perfetto-traces/")
    assert adb2.pull_via_su.call_args.args[1] == out_path2
    assert any(c.startswith("rm -f ") and "/data/misc/perfetto-traces/" in c for c in shell_cmds2)


def test_adb_bridge_push_via_su_and_pull_via_su(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adb = AdbBridge(serial="192.168.100.6:5555")
    src = tmp_path / "payload.txt"
    src.write_text("hello-k70p\n", encoding="utf-8", newline="\n")

    recorded: list[tuple[list[str], Any]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        proc = MagicMock()
        proc.poll.return_value = 0
        proc.returncode = 0
        if "exec-out" in cmd:
            proc.communicate.return_value = (b"TRACE_BYTES\x00\x01", b"")
            recorded.append((cmd, None))
        else:
            def _comm(input: str | None = None, timeout: float | None = None) -> tuple[str, str]:
                recorded.append((cmd, input))
                return ("", "")

            proc.communicate.side_effect = _comm
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    adb.push_via_su(src, "/data/adb/modules/k70p_runtime/data/profiles.json", mode="644")
    assert len(recorded) == 1
    assert "base64 -d >" in " ".join(recorded[0][0])
    import base64

    assert base64.b64decode(recorded[0][1]).decode("utf-8") == "hello-k70p\n"

    dst = tmp_path / "pulled.pftrace"
    adb.pull_via_su("/data/misc/perfetto-traces/t.pftrace", dst)
    assert dst.read_bytes() == b"TRACE_BYTES\x00\x01"
    assert "exec-out" in recorded[1][0]


def test_skin_sensor_priority_safety_threshold_and_cooldown_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. SafetyGuard defaults allow 51.15C xo-therm skin reading while aborting at >= 65.0C
    caps = _make_caps()
    baseline = _make_baseline()
    adb = MagicMock(spec=AdbBridge)
    guard = SafetyGuard(adb, caps, baseline=baseline)
    assert guard.thresholds.max_skin_c == 65.0
    guard.check_sample(TelemetrySample(ts_ms=1000, t_batt_c=39.0, t_skin_c=51.15, t_soc_c=72.0))
    assert guard.aborted is False
    with pytest.raises(SafetyAbortError, match="65.00"):
        guard.check_sample(TelemetrySample(ts_ms=2000, t_batt_c=39.0, t_skin_c=65.0, t_soc_c=72.0))

    # Optional max_skin_c=None disables skin abort cleanly
    guard_noskin = SafetyGuard(
        adb, caps, baseline=baseline, thresholds=SafetyThresholds(max_skin_c=None)
    )
    guard_noskin.check_sample(TelemetrySample(ts_ms=3000, t_batt_c=39.0, t_skin_c=70.0, t_soc_c=72.0))
    assert guard_noskin.aborted is False

    # 2. CooldownGate defaults target_skin_c=None so hot xo-therm (42.5C) doesn't block cool battery
    adb_cd = MagicMock(spec=AdbBridge)
    adb_cd.read_sysfs.side_effect = lambda p, su=True: (
        "Discharging"
        if "status" in p
        else ("36000" if p == caps.thermal_zones.battery.zone_path else "42500")
    )
    gate = CooldownGate(adb_cd, caps, CooldownConfig(poll_interval_s=0.0, max_wait_s=1.0, stable_window_samples=2))
    assert gate.config.target_skin_c is None
    res = gate.wait_until_cool()
    assert res.passed is True
    assert res.final_skin_c == pytest.approx(42.5)

    # 3. DeviceDiscovery prioritizes shell_back over xo-therm when present
    adb_disc = MagicMock(spec=AdbBridge)
    adb_disc.shell.return_value = _ok(
        "/sys/class/thermal/thermal_zone4|cpu-0-0-0|48200\n"
        "/sys/class/thermal/thermal_zone55|xo-therm|38100\n"
        "/sys/class/thermal/thermal_zone60|shell_back|34200\n"
        "/sys/class/thermal/thermal_zone74|battery|33500\n"
    )
    zones = DeviceDiscovery(adb_disc)._discover_thermal_zones()
    assert zones.skin.type == "shell_back"
    assert zones.battery.type == "battery"
    assert zones.soc.type == "cpu-0-0-0"


def test_gpu_busy_and_bus_freq_discovery_and_24col_stream_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Discovery probes gpu_busy_percentage and devfreq *gpubw* cur_freq
    adb_disc = MagicMock(spec=AdbBridge)
    adb_disc.read_sysfs.side_effect = lambda p, su=True: (
        "5"
        if "min_pwrlevel" in p
        else ("0" if "max_pwrlevel" in p else "903000000 770000000 650000000 290000000")
    )

    def disc_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        if "gpu_available_frequencies" in cmd or "gpu_busy_percentage" in cmd:
            return _ok("", rc=0)
        if "/sys/class/devfreq/*" in cmd:
            return _ok(
                "/sys/class/devfreq/soc:qcom,cpu-llcc-ddr-bw/cur_freq|1708000\n"
                "/sys/class/devfreq/3d00000.qcom,kgsl-gpubw/cur_freq|6864000\n"
            )
        return _ok("", rc=1)

    adb_disc.shell.side_effect = disc_shell
    gpu_cap = DeviceDiscovery(adb_disc)._discover_gpu()
    assert gpu_cap.busy_path == "/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage"
    assert gpu_cap.bus_freq_path == "/sys/class/devfreq/3d00000.qcom,kgsl-gpubw/cur_freq"

    # 2. 24-col TelemetryStream command safety + parse + warmup_s + median/std/cpu stats
    caps = _make_caps()
    caps.gpu.busy_path = gpu_cap.busy_path
    caps.gpu.bus_freq_path = gpu_cap.bus_freq_path
    stream = TelemetryStream(MagicMock(spec=AdbBridge), caps)
    cmd = stream.build_remote_loop_command()
    assert "\r" not in cmd
    assert "<<" not in cmd
    assert not re.search(r"\$\{[^}]*[%|#][^}]*\|", cmd)
    assert len(TelemetryStream.CSV_HEADER) == 24

    row_24 = (
        "10000,Discharging,79,5500.0,37.2,41.0,66.0,"
        "1516800,2265600,2553600,3148800,2553600,2956800,2860800,3302400,"
        "770,1,1,5,0.050,0.000,92.5,6864000,3890.5"
    )
    parsed24 = TelemetryStream.parse_csv_row(row_24)
    assert parsed24.gpu_busy_pct == pytest.approx(92.5)
    assert parsed24.gpu_bus_khz == 6864000
    assert parsed24.batt_voltage_mv == pytest.approx(3890.5)

    # Warmup sample at t=0 (power 1.5W) must be discarded when warmup_s=10.0
    samples = [
        TelemetrySample(
            ts_ms=0,
            batt_pct=81,
            power_mw=1500.0,
            t_batt_c=36.0,
            p7_cur_khz=1000000,
            gpu_mhz=290,
            gpu_busy_pct=10.0,
            gpu_bus_khz=2000000,
            batt_voltage_mv=4000.0,
        ),
        TelemetrySample(
            ts_ms=10000,
            batt_pct=80,
            power_mw=5000.0,
            t_batt_c=37.0,
            p7_cur_khz=2860000,
            gpu_mhz=770,
            gpu_busy_pct=92.0,
            gpu_bus_khz=6864000,
            batt_voltage_mv=3900.0,
        ),
        TelemetrySample(
            ts_ms=20000,
            batt_pct=79,
            power_mw=5200.0,
            t_batt_c=37.2,
            p7_cur_khz=2860000,
            gpu_mhz=770,
            gpu_busy_pct=96.0,
            gpu_bus_khz=6864000,
            batt_voltage_mv=3880.0,
        ),
        TelemetrySample(
            ts_ms=30000,
            batt_pct=79,
            power_mw=8200.0,
            t_batt_c=37.5,
            p7_cur_khz=2860000,
            gpu_mhz=700,
            gpu_busy_pct=88.0,
            gpu_bus_khz=5472000,
            batt_voltage_mv=3860.0,
        ),
    ]
    summary = TelemetryStream.summarize(samples, warmup_s=10.0)
    assert summary.sample_count == 3
    assert summary.power_median_w == pytest.approx(5.2)
    assert summary.power_std_w > 1.2
    assert summary.gpu_busy_mean_pct == pytest.approx(92.0)
    assert summary.gpu_bus_mean_mhz == pytest.approx(6400.0)
    assert summary.batt_pct_end == 79
    assert summary.batt_voltage_mean_mv == pytest.approx(3880.0)
    assert summary.t_batt_start_c == pytest.approx(37.0)
    assert summary.t_batt_end_c == pytest.approx(37.5)
    assert summary.cpu_mean_mhz["policy7"] == pytest.approx(2860.0)


def test_perfetto_gpu_adherence_fallback_and_quality_flags(tmp_path: Path) -> None:
    from lab.perfetto_runner import (
        compute_gpu_adherence_from_samples,
        evaluate_data_quality_flags,
    )

    trace_file = tmp_path / "adh.pftrace"
    trace_file.write_bytes(b"dummy")
    cutoff_ns = 5_000_000_000
    frames = [
        {
            "ts_ns": cutoff_ns + i * 16_666_667,
            "actual_dur_ns": 8_000_000,
            "display_frame_token": 100 + i,
            "present_type": "Presented",
            "jank_type": "None",
            "on_time_finish": 1,
            "process_name": "com.miHoYo.GenshinImpact",
        }
        for i in range(10)
    ]
    # 9s at 770MHz (within +/-5% of 770MHz), 1s at 500MHz -> 90% adherence (<92% => THERMAL_THROTTLED)
    gpu_rows = [
        {"ts_ns": cutoff_ns, "raw_value": 770_000_000, "track_name": "gpufreq"},
        {"ts_ns": cutoff_ns + 9_000_000_000, "raw_value": 500_000_000, "track_name": "gpufreq"},
    ]
    tp = _FakeTraceProcessor(
        {
            "trace_bounds": [{"start_ts": 0, "end_ts": 15_000_000_000}],
            "frames": frames,
            "cpu": [],
            "gpu": gpu_rows,
        }
    )
    runner = PerfettoRunner(trace_processor_factory=lambda _p: tp)
    metrics = runner.analyze_trace(
        trace_file,
        PerfettoConfig(warmup_s=5.0, target_gpu_mhz=770, target_package="com.miHoYo.GenshinImpact"),
    )
    assert metrics.actual_gpu_min_mhz == 500
    assert metrics.actual_gpu_mean_mhz == pytest.approx(743.0)
    assert metrics.freq_adherence_pct == pytest.approx(90.0)
    assert "THERMAL_THROTTLED" in metrics.data_quality_flags

    # 2Hz fallback + quality flags
    fb_mean, fb_min, fb_adh = compute_gpu_adherence_from_samples(
        [
            TelemetrySample(ts_ms=0, gpu_mhz=290),
            TelemetrySample(ts_ms=10000, gpu_mhz=770),
            TelemetrySample(ts_ms=11000, gpu_mhz=770),
        ],
        target_gpu_mhz=770,
        warmup_s=10.0,
    )
    assert fb_mean == pytest.approx(770.0)
    assert fb_min == 770
    assert fb_adh == pytest.approx(100.0)

    flags = evaluate_data_quality_flags(
        gpu_busy_mean_pct=70.0,
        freq_adherence_pct=88.0,
        daemon_override_pct=0.0,
        power_std_w=1.5,
    )
    assert flags == ["GPU_UNDERUTILIZED", "THERMAL_THROTTLED", "HIGH_POWER_NOISE"]


def test_cooldown_gate_conditional_auto_home_and_pause_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caps = _make_caps()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    # 1. Already cool -> MUST NOT press KEYCODE_HOME
    adb_cool = MagicMock(spec=AdbBridge)
    adb_cool.read_sysfs.side_effect = lambda p, su=True: (
        "Discharging"
        if "status" in p
        else ("35800" if p == caps.thermal_zones.battery.zone_path else "38000")
    )
    gate_cool = CooldownGate(
        adb_cool,
        caps,
        CooldownConfig(target_batt_c=36.5, auto_home=True, target_package="com.miHoYo.GenshinImpact"),
    )
    res_cool = gate_cool.wait_until_cool()
    assert res_cool.passed is True
    assert res_cool.used_auto_home is False
    cool_shells = [c.args[0] for c in adb_cool.shell.call_args_list]
    assert not any("KEYCODE_HOME" in c for c in cool_shells)

    # 2. Hot -> presses KEYCODE_HOME, cools down, resumes via task_id, detects gpu_busy < 20% pause until resumed >= 20%
    adb_hot = MagicMock(spec=AdbBridge)
    batt_temps = iter(["39000", "37200", "36200", "36100", "36000"])
    busy_vals = iter(["8 %", "10 %", "12 %", "88 %"])

    def hot_read_sysfs(p: str, su: bool = True) -> str:
        if "status" in p:
            return "Discharging"
        if p == caps.thermal_zones.battery.zone_path:
            return next(batt_temps, "36000")
        if "gpu_busy_percentage" in p:
            return next(busy_vals, "88 %")
        return "39000"

    adb_hot.read_sysfs.side_effect = hot_read_sysfs

    def hot_shell(cmd: str, su: bool = False, **kw: Any) -> CommandResult:
        if cmd == "dumpsys activity activities":
            return _ok("  Task{abc #42 visible=true com.miHoYo.GenshinImpact/Main}\n")
        return _ok("")

    adb_hot.shell.side_effect = hot_shell
    msgs: list[str] = []
    gate_hot = CooldownGate(
        adb_hot,
        caps,
        CooldownConfig(
            target_batt_c=36.5,
            auto_home=True,
            target_package="com.miHoYo.GenshinImpact",
            poll_interval_s=0.0,
            live_poll_interval_s=0.0,
            resume_settle_s=0.0,
            resume_gpu_busy_check_s=0.0,
            resume_manual_timeout_s=1.0,
        ),
    )
    res_hot = gate_hot.wait_until_cool(on_status=msgs.append)
    assert res_hot.passed is True
    assert res_hot.used_auto_home is True
    assert res_hot.pause_detected is True
    assert res_hot.resumed_gpu_busy_pct == pytest.approx(88.0)

    hot_shells = [c.args[0] for c in adb_hot.shell.call_args_list]
    assert "input keyevent KEYCODE_HOME" in hot_shells
    assert "am task move-to-front 42" in hot_shells
    assert any("PAUSED" in m for m in msgs)


def test_safety_reset_state_across_sequential_watchdogs() -> None:
    caps = _make_caps()
    baseline = _make_baseline()
    adb = MagicMock(spec=AdbBridge)
    guard = SafetyGuard(
        adb,
        caps,
        baseline=baseline,
        thresholds=SafetyThresholds(max_batt_c=45.5, heartbeat_timeout_s=5.0),
        watchdog_interval_s=0.02,
    )

    with pytest.raises(SafetyAbortError):
        guard.check_sample(TelemetrySample(ts_ms=1000, t_batt_c=46.0))
    assert guard.aborted is True
    assert len(guard.restore_calls) == 1

    # Reset state for next sequential trial; restore history preserved
    guard.reset_state()
    assert guard.aborted is False
    assert guard.abort_reason is None
    assert len(guard.restore_calls) == 1

    # Re-run live watchdog with a fresh sample matching previous ts_ms=1000 (safe value)
    fake_stream = MagicMock(spec=TelemetryStream)
    fake_stream.get_latest.return_value = TelemetrySample(
        ts_ms=1000, t_batt_c=38.0, t_soc_c=65.0
    )
    guard.start_watchdog(stream=fake_stream)
    time.sleep(0.08)
    guard.stop_watchdog()
    assert guard.aborted is False
    assert len(guard.restore_calls) == 1

