"""Hardware discovery, power/thermal calibration, and stock baseline snapshots."""

from __future__ import annotations

import json
import shlex
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from lab import AdbConnectionError, PreflightError, SensorReadError
from lab.adb_bridge import AdbBridge
from lab.perfetto_runner import PerfettoMetrics
from lab.telemetry_stream import TelemetrySummary

_CPUFREQ_BASE = "/sys/devices/system/cpu/cpufreq"
_KGSL_BASE = "/sys/class/kgsl/kgsl-3d0"
_EXPECTED_POLICY_IDS = (0, 2, 5, 7)


class WaltPaths(BaseModel):
    up_rate_limit_us: str | None = None
    down_rate_limit_us: str | None = None
    hispeed_load: str | None = None


class CpuPolicyCapability(BaseModel):
    policy_id: int
    affected_cpus: list[int]
    scaling_available_frequencies: list[int]
    scaling_min_freq_path: str
    scaling_max_freq_path: str
    scaling_cur_freq_path: str
    walt_paths: WaltPaths = Field(default_factory=WaltPaths)


class GpuPwrLevel(BaseModel):
    pwrlevel: int
    freq_mhz: int
    freq_hz: int


class GpuDevfreqPaths(BaseModel):
    min_freq_path: str | None = None
    max_freq_path: str | None = None
    cur_freq_path: str | None = None
    available_frequencies_path: str | None = None


class GpuCapability(BaseModel):
    kgsl_base_path: str = _KGSL_BASE
    pwrlevel_table: list[GpuPwrLevel]
    freq_direction: Literal["descending_pwrlevel", "ascending_pwrlevel"]
    min_pwrlevel_path: str
    max_pwrlevel_path: str
    thermal_pwrlevel_path: str
    gpuclk_path: str
    bus_split_path: str | None = None
    busy_path: str | None = None
    bus_freq_path: str | None = None
    devfreq: GpuDevfreqPaths = Field(default_factory=GpuDevfreqPaths)


class ThermalZoneInfo(BaseModel):
    zone_path: str
    type: str
    scale_to_c: float


class ThermalZonesCapability(BaseModel):
    battery: ThermalZoneInfo
    skin: ThermalZoneInfo
    soc: ThermalZoneInfo


class PowerCalibration(BaseModel):
    current_now_path: str
    voltage_now_path: str
    status_path: str
    capacity_path: str
    current_sign: Literal[1, -1]
    current_unit_scale: float
    voltage_unit_scale: float
    verified_idle_power_w: float


class UclampCapability(BaseModel):
    top_app_min_path: str
    top_app_max_path: str
    writable: bool


class DisplayCapability(BaseModel):
    dfps_enable_path: str | None = None


class DeviceCapabilities(BaseModel):
    schema_version: str = "1.0.0"
    discovered_at: str
    device_serial: str
    device_model: str
    soc: str
    kernel_release: str
    android_sdk: int
    cpu_policies: dict[str, CpuPolicyCapability]
    gpu: GpuCapability
    thermal_zones: ThermalZonesCapability
    power_calibration: PowerCalibration
    uclamp: UclampCapability
    display: DisplayCapability = Field(default_factory=DisplayCapability)


class CpuPolicySnapshot(BaseModel):
    scaling_min_freq: int
    scaling_max_freq: int


class GpuSnapshot(BaseModel):
    min_pwrlevel: int
    max_pwrlevel: int
    bus_split: int | None = None


class WaltSnapshot(BaseModel):
    up_rate_limit_us: int | None = None
    down_rate_limit_us: int | None = None
    hispeed_load: int | None = None


class UclampSnapshot(BaseModel):
    top_app_min: str
    top_app_max: str


class BaselineMetrics(BaseModel):
    perfetto: PerfettoMetrics
    telemetry: TelemetrySummary


class StockBaseline(BaseModel):
    schema_version: str = "1.0.0"
    captured_at: str
    cpu_policies: dict[str, CpuPolicySnapshot]
    gpu: GpuSnapshot
    walt: dict[str, WaltSnapshot]
    uclamp: UclampSnapshot
    vm: dict[str, int]
    dfps_enable: int | None = None
    android_settings: dict[str, dict[str, str]]
    baseline_metrics: BaselineMetrics | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DeviceDiscovery:
    """Probes sysfs capabilities, calibrates power sensors, and snapshots stock settings."""

    def __init__(self, adb: AdbBridge) -> None:
        self.adb = adb

    def _file_exists(self, path: str) -> bool:
        res = self.adb.shell(f"test -f {shlex.quote(path)}", su=True, check=False)
        return res.returncode == 0

    def _file_writable(self, path: str) -> bool:
        res = self.adb.shell(f"test -w {shlex.quote(path)}", su=True, check=False)
        return res.returncode == 0

    def _discover_cpu_policies(self) -> dict[str, CpuPolicyCapability]:
        policies: dict[str, CpuPolicyCapability] = {}
        for pid in _EXPECTED_POLICY_IDS:
            key = f"policy{pid}"
            base = f"{_CPUFREQ_BASE}/{key}"
            min_path = f"{base}/scaling_min_freq"
            max_path = f"{base}/scaling_max_freq"
            cur_path = f"{base}/scaling_cur_freq"
            avail_path = f"{base}/scaling_available_frequencies"
            cpus_path = f"{base}/affected_cpus"

            try:
                avail_raw = self.adb.read_sysfs(avail_path, su=True)
                freqs = sorted({int(tok) for tok in avail_raw.split() if tok.strip()})
                if not freqs:
                    raise SensorReadError(f"Empty scaling_available_frequencies for {key}")
                cpus_raw = self.adb.read_sysfs(cpus_path, su=True)
                affected = sorted(int(tok) for tok in cpus_raw.split() if tok.strip())
            except ValueError as exc:
                raise SensorReadError(f"Invalid CPU policy data for {key}: {exc}") from exc

            walt_up = f"{base}/walt/up_rate_limit_us"
            walt_down = f"{base}/walt/down_rate_limit_us"
            walt_hispeed = f"{base}/walt/hispeed_load"
            walt_paths = WaltPaths(
                up_rate_limit_us=walt_up if self._file_exists(walt_up) else None,
                down_rate_limit_us=walt_down if self._file_exists(walt_down) else None,
                hispeed_load=walt_hispeed if self._file_exists(walt_hispeed) else None,
            )

            policies[key] = CpuPolicyCapability(
                policy_id=pid,
                affected_cpus=affected,
                scaling_available_frequencies=freqs,
                scaling_min_freq_path=min_path,
                scaling_max_freq_path=max_path,
                scaling_cur_freq_path=cur_path,
                walt_paths=walt_paths,
            )
        return policies

    def _discover_gpu(self) -> GpuCapability:
        min_pwr_path = f"{_KGSL_BASE}/min_pwrlevel"
        max_pwr_path = f"{_KGSL_BASE}/max_pwrlevel"
        therm_pwr_path = f"{_KGSL_BASE}/thermal_pwrlevel"
        gpuclk_path = f"{_KGSL_BASE}/gpuclk"
        bus_split_path = f"{_KGSL_BASE}/bus_split"

        devfreq_base = f"{_KGSL_BASE}/devfreq"
        dev_min = f"{devfreq_base}/min_freq"
        dev_max = f"{devfreq_base}/max_freq"
        dev_cur = f"{devfreq_base}/cur_freq"
        dev_avail = f"{devfreq_base}/available_frequencies"

        devfreq = GpuDevfreqPaths(
            min_freq_path=dev_min if self._file_exists(dev_min) else None,
            max_freq_path=dev_max if self._file_exists(dev_max) else None,
            cur_freq_path=dev_cur if self._file_exists(dev_cur) else None,
            available_frequencies_path=dev_avail if self._file_exists(dev_avail) else None,
        )

        min_pwr_val = int(self.adb.read_sysfs(min_pwr_path, su=True))
        max_pwr_val = int(self.adb.read_sysfs(max_pwr_path, su=True))

        kgsl_avail_path = f"{_KGSL_BASE}/gpu_available_frequencies"
        raw_freqs: list[int] = []
        from_kgsl_native = False
        if self._file_exists(kgsl_avail_path):
            raw_freqs = [
                int(tok)
                for tok in self.adb.read_sysfs(kgsl_avail_path, su=True).split()
                if tok.strip()
            ]
            from_kgsl_native = True
        elif devfreq.available_frequencies_path:
            raw_freqs = [
                int(tok)
                for tok in self.adb.read_sysfs(devfreq.available_frequencies_path, su=True).split()
                if tok.strip()
            ]

        if not raw_freqs:
            raise SensorReadError("Unable to read GPU available frequencies from KGSL/devfreq")

        # Normalize Hz if values are reported in MHz/kHz
        freqs_hz = [
            f * 1_000_000 if f < 10_000 else (f * 1_000 if f < 10_000_000 else f)
            for f in raw_freqs
        ]

        if from_kgsl_native and len(freqs_hz) >= 2 and freqs_hz[0] != freqs_hz[-1]:
            freq_direction: Literal["descending_pwrlevel", "ascending_pwrlevel"] = (
                "descending_pwrlevel" if freqs_hz[0] > freqs_hz[-1] else "ascending_pwrlevel"
            )
            ordered_hz = freqs_hz
        else:
            if max_pwr_val <= min_pwr_val:
                freq_direction = "descending_pwrlevel"
                ordered_hz = sorted(set(freqs_hz), reverse=True)
            else:
                freq_direction = "ascending_pwrlevel"
                ordered_hz = sorted(set(freqs_hz))

        table = [
            GpuPwrLevel(
                pwrlevel=idx,
                freq_mhz=round(hz / 1_000_000),
                freq_hz=hz,
            )
            for idx, hz in enumerate(ordered_hz)
        ]

        busy_path: str | None = None
        for cand_busy in (
            f"{_KGSL_BASE}/gpu_busy_percentage",
            f"{_KGSL_BASE}/gpubusy",
        ):
            if self._file_exists(cand_busy):
                busy_path = cand_busy
                break

        bus_freq_path = self._discover_bus_freq_path()

        return GpuCapability(
            kgsl_base_path=_KGSL_BASE,
            pwrlevel_table=table,
            freq_direction=freq_direction,
            min_pwrlevel_path=min_pwr_path,
            max_pwrlevel_path=max_pwr_path,
            thermal_pwrlevel_path=therm_pwr_path,
            gpuclk_path=gpuclk_path,
            bus_split_path=bus_split_path if self._file_exists(bus_split_path) else None,
            busy_path=busy_path,
            bus_freq_path=bus_freq_path,
            devfreq=devfreq,
        )

    def _discover_bus_freq_path(self) -> str | None:
        """Probe /sys/class/devfreq/* for GPU/DDR/LLCC bus bandwidth cur_freq."""
        cmd = (
            "for d in /sys/class/devfreq/*; do "
            '[ -r "$d/cur_freq" ] || continue; '
            'v=$(cat "$d/cur_freq" 2>/dev/null); '
            '[ -n "$v" ] && printf "%s|%s\\n" "$d/cur_freq" "$v"; '
            "done"
        )
        res = self.adb.shell(cmd, su=True, check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return None

        candidates: list[tuple[str, str]] = []
        for line in res.stdout.splitlines():
            parts = line.strip().split("|", maxsplit=1)
            if len(parts) != 2:
                continue
            path_str, raw_val = parts[0].strip(), parts[1].strip()
            if not path_str or not raw_val:
                continue
            try:
                float(raw_val.split()[0])
            except ValueError:
                continue
            node_name = path_str.rsplit("/", 2)[-2].lower()
            candidates.append((node_name, path_str))

        for needle in ("gpubw", "gpu-ddr", "llcc", "ddr"):
            for node_name, path_str in candidates:
                if needle in node_name:
                    return path_str
        return None

    def _discover_thermal_zones(self) -> ThermalZonesCapability:
        cmd = (
            "for z in /sys/class/thermal/thermal_zone*; do "
            '[ -f "$z/type" ] && [ -f "$z/temp" ] || continue; '
            'printf "%s|%s|%s\\n" "$z" "$(cat "$z/type" 2>/dev/null)" "$(cat "$z/temp" 2>/dev/null)"; '
            "done"
        )
        res = self.adb.shell(cmd, su=True, check=True)
        zones: list[tuple[str, str, float]] = []
        for line in res.stdout.splitlines():
            parts = line.strip().split("|")
            if len(parts) != 3:
                continue
            z_dir, z_type, raw_s = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not z_type or not raw_s:
                continue
            try:
                raw_val = float(raw_s)
            except ValueError:
                continue
            if raw_val == -999 or raw_val <= 0:
                continue
            scale = 0.001 if abs(raw_val) > 200 else 1.0
            zones.append((f"{z_dir}/temp", z_type, scale))

        def _pick(matchers: list[tuple[str, bool]]) -> ThermalZoneInfo | None:
            for needle, exact in matchers:
                for path, ztype, scale in zones:
                    low = ztype.lower()
                    if (low == needle) if exact else (needle in low):
                        return ThermalZoneInfo(zone_path=path, type=ztype, scale_to_c=scale)
            return None

        battery = _pick([("battery", True), ("batt", False)])
        skin = _pick([
            ("shell_back", True),
            ("shell_frame", True),
            ("shell_front", True),
            ("skin-msm-therm", True),
            ("xo-therm", True),
            ("xo-therm", False),
            ("quiet-therm", True),
            ("quiet-therm", False),
            ("skin", False),
            ("shell", False),
        ])
        soc = _pick([
            ("cpu-0-0-usr", True),
            ("cpu-1-0-usr", True),
            ("cpuss-0-usr", True),
            ("cpu-0-0", False),
            ("cpu", False),
            ("socd", False),
            ("soc", False),
        ])

        missing = [
            name
            for name, found in (("battery", battery), ("skin", skin), ("soc", soc))
            if found is None
        ]
        if missing:
            raise SensorReadError(f"Could not discover required thermal zone(s): {missing}")

        assert battery is not None and skin is not None and soc is not None
        return ThermalZonesCapability(battery=battery, skin=skin, soc=soc)

    def calibrate_power(
        self,
        duration_s: float = 3.0,
        verify_idle_power: bool = True,
    ) -> PowerCalibration:
        """Calibrate battery current sign and voltage/current unit scales while discharging."""
        current_path = "/sys/class/power_supply/battery/current_now"
        voltage_path = "/sys/class/power_supply/battery/voltage_now"
        status_path = "/sys/class/power_supply/battery/status"
        capacity_path = "/sys/class/power_supply/battery/capacity"

        status = self.adb.read_sysfs(status_path, su=True)
        if status != "Discharging":
            raise PreflightError(
                f"Power calibration requires battery status 'Discharging', got {status!r}."
            )

        n_samples = 3 if duration_s > 0 else 1
        sleep_step = duration_s / max(1, n_samples - 1) if n_samples > 1 else 0.0
        currents: list[float] = []
        voltages: list[float] = []

        for idx in range(n_samples):
            try:
                cur_raw = float(self.adb.read_sysfs(current_path, su=True))
                volt_raw = float(self.adb.read_sysfs(voltage_path, su=True))
            except ValueError as exc:
                raise SensorReadError(f"Non-numeric battery power reading: {exc}") from exc
            currents.append(cur_raw)
            voltages.append(volt_raw)
            if idx < n_samples - 1 and sleep_step > 0:
                time.sleep(sleep_step)

        med_i = statistics.median(currents)
        med_v = statistics.median(voltages)
        if med_i == 0 or med_v <= 0:
            raise SensorReadError(
                f"Invalid calibration readings: current_now={med_i}, voltage_now={med_v}"
            )

        current_sign: Literal[1, -1] = -1 if med_i < 0 else 1

        if med_v > 100_000:
            voltage_unit_scale = 0.000001
        elif med_v > 100:
            voltage_unit_scale = 0.001
        else:
            voltage_unit_scale = 1.0

        abs_i = abs(med_i)
        if abs_i > 10_000:
            current_unit_scale = 0.001
        elif abs_i > 10:
            current_unit_scale = 1.0
        else:
            current_unit_scale = 1000.0

        idle_power_w = round(
            (current_sign * med_i * current_unit_scale) * (med_v * voltage_unit_scale) / 1000.0,
            4,
        )
        if verify_idle_power and not (0.5 <= idle_power_w <= 4.5):
            raise SensorReadError(
                f"Calibrated idle discharge power {idle_power_w:.2f} W outside [0.5, 4.5] W."
            )

        return PowerCalibration(
            current_now_path=current_path,
            voltage_now_path=voltage_path,
            status_path=status_path,
            capacity_path=capacity_path,
            current_sign=current_sign,
            current_unit_scale=current_unit_scale,
            voltage_unit_scale=voltage_unit_scale,
            verified_idle_power_w=idle_power_w,
        )

    def _discover_uclamp(self) -> UclampCapability:
        min_path = "/dev/cpuctl/top-app/cpu.uclamp.min"
        max_path = "/dev/cpuctl/top-app/cpu.uclamp.max"
        writable = self._file_writable(min_path) and self._file_writable(max_path)
        return UclampCapability(
            top_app_min_path=min_path,
            top_app_max_path=max_path,
            writable=writable,
        )

    def _discover_display(self) -> DisplayCapability:
        candidates = (
            "/sys/devices/virtual/mi_display/disp_feature/disp-DSI-0/dfps_enable",
            "/sys/class/drm/card0-DSI-1/dfps_enable",
        )
        for path in candidates:
            if self._file_exists(path):
                return DisplayCapability(dfps_enable_path=path)
        return DisplayCapability(dfps_enable_path=None)

    def discover_capabilities(self, verify_idle_power: bool = True) -> DeviceCapabilities:
        """Discover and verify all CPU, GPU, thermal, power, uclamp, and display capabilities."""
        serial = self.adb.get_serial()
        model = self.adb.shell("getprop ro.product.model", su=False).stdout.strip() or "unknown"
        soc_model = self.adb.shell("getprop ro.soc.model", su=False).stdout.strip()
        platform = self.adb.shell("getprop ro.board.platform", su=False).stdout.strip()
        soc = soc_model or platform or "SM8650"
        kernel_release = self.adb.shell("uname -r", su=False).stdout.strip()
        sdk_raw = self.adb.shell("getprop ro.build.version.sdk", su=False).stdout.strip()
        android_sdk = int(sdk_raw) if sdk_raw.isdigit() else 0

        return DeviceCapabilities(
            discovered_at=_utc_now_iso(),
            device_serial=serial,
            device_model=model,
            soc=soc,
            kernel_release=kernel_release,
            android_sdk=android_sdk,
            cpu_policies=self._discover_cpu_policies(),
            gpu=self._discover_gpu(),
            thermal_zones=self._discover_thermal_zones(),
            power_calibration=self.calibrate_power(verify_idle_power=verify_idle_power),
            uclamp=self._discover_uclamp(),
            display=self._discover_display(),
        )

    def capture_stock_baseline(
        self,
        caps: DeviceCapabilities,
        baseline_metrics: BaselineMetrics | None = None,
    ) -> StockBaseline:
        """Capture immutable stock sysfs, WALT, uclamp, VM, and Android settings snapshot."""
        cpu_snap: dict[str, CpuPolicySnapshot] = {}
        walt_snap: dict[str, WaltSnapshot] = {}

        for key, pol in caps.cpu_policies.items():
            cpu_snap[key] = CpuPolicySnapshot(
                scaling_min_freq=int(self.adb.read_sysfs(pol.scaling_min_freq_path, su=True)),
                scaling_max_freq=int(self.adb.read_sysfs(pol.scaling_max_freq_path, su=True)),
            )
            walt_snap[key] = WaltSnapshot(
                up_rate_limit_us=(
                    int(self.adb.read_sysfs(pol.walt_paths.up_rate_limit_us, su=True))
                    if pol.walt_paths.up_rate_limit_us
                    else None
                ),
                down_rate_limit_us=(
                    int(self.adb.read_sysfs(pol.walt_paths.down_rate_limit_us, su=True))
                    if pol.walt_paths.down_rate_limit_us
                    else None
                ),
                hispeed_load=(
                    int(self.adb.read_sysfs(pol.walt_paths.hispeed_load, su=True))
                    if pol.walt_paths.hispeed_load
                    else None
                ),
            )

        bus_split_val: int | None = None
        if caps.gpu.bus_split_path:
            bus_split_val = int(self.adb.read_sysfs(caps.gpu.bus_split_path, su=True))

        gpu_snap = GpuSnapshot(
            min_pwrlevel=int(self.adb.read_sysfs(caps.gpu.min_pwrlevel_path, su=True)),
            max_pwrlevel=int(self.adb.read_sysfs(caps.gpu.max_pwrlevel_path, su=True)),
            bus_split=bus_split_val,
        )

        uclamp_snap = UclampSnapshot(
            top_app_min=self.adb.read_sysfs(caps.uclamp.top_app_min_path, su=True),
            top_app_max=self.adb.read_sysfs(caps.uclamp.top_app_max_path, su=True),
        )

        vm_keys = (
            "swappiness",
            "vfs_cache_pressure",
            "dirty_ratio",
            "dirty_background_ratio",
            "page_cluster",
        )
        vm_snap: dict[str, int] = {}
        for k in vm_keys:
            try:
                vm_snap[k] = int(self.adb.read_sysfs(f"/proc/sys/vm/{k}", su=True))
            except (SensorReadError, ValueError, AdbConnectionError):
                continue

        dfps_val: int | None = None
        if caps.display.dfps_enable_path:
            try:
                dfps_val = int(self.adb.read_sysfs(caps.display.dfps_enable_path, su=True))
            except (SensorReadError, ValueError, AdbConnectionError):
                dfps_val = None

        android_settings: dict[str, dict[str, str]] = {
            "system": {},
            "global": {},
            "secure": {},
        }
        settings_keys = {
            "system": ("screen_brightness", "screen_brightness_mode"),
            "global": ("stay_on_while_plugged_in",),
            "secure": (),
        }
        for ns, keys in settings_keys.items():
            for skey in keys:
                res = self.adb.shell(f"settings get {ns} {skey}", su=True, check=False)
                val = res.stdout.strip()
                if res.returncode == 0 and val and val.lower() != "null":
                    android_settings[ns][skey] = val

        return StockBaseline(
            captured_at=_utc_now_iso(),
            cpu_policies=cpu_snap,
            gpu=gpu_snap,
            walt=walt_snap,
            uclamp=uclamp_snap,
            vm=vm_snap,
            dfps_enable=dfps_val,
            android_settings=android_settings,
            baseline_metrics=baseline_metrics,
        )

    def save_capabilities(self, caps: DeviceCapabilities, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(caps.model_dump(), indent=2) + "\n", encoding="utf-8")

    def load_capabilities(self, path: Path) -> DeviceCapabilities:
        return DeviceCapabilities.model_validate_json(path.read_text(encoding="utf-8"))

    def save_stock_baseline(self, baseline: StockBaseline, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(baseline.model_dump(), indent=2) + "\n", encoding="utf-8")

    def load_stock_baseline(self, path: Path) -> StockBaseline:
        return StockBaseline.model_validate_json(path.read_text(encoding="utf-8"))


__all__ = [
    "WaltPaths",
    "CpuPolicyCapability",
    "GpuPwrLevel",
    "GpuDevfreqPaths",
    "GpuCapability",
    "ThermalZoneInfo",
    "ThermalZonesCapability",
    "PowerCalibration",
    "UclampCapability",
    "DisplayCapability",
    "DeviceCapabilities",
    "CpuPolicySnapshot",
    "GpuSnapshot",
    "WaltSnapshot",
    "UclampSnapshot",
    "BaselineMetrics",
    "StockBaseline",
    "DeviceDiscovery",
]
