# K70P Precision Tuning Lab & Lean APatch Runtime — Architecture Specification

**Target Hardware & OS:** Redmi K70 Pro (`23117RK66C`) · Qualcomm Snapdragon 8 Gen 3 (`SM8650`) · HyperOS 3.0 · Android 16 (SDK 36) · Linux Kernel 6.1 GKI · Root via APatch (`k70p_runtime`)  
**Status:** Single Source of Truth (SSOT) for Stage 2 parallel builders (`builder-core`, `builder-opt`, `builder-module`) and Stage 3 Red-Team (`auditor`).  
**Schema Baseline:** `1.0.0` · **Module ID:** `k70p_runtime`

---

## 1. Exact Directory Tree (Definition of Done)

Every file listed below MUST exist upon completion of Stage 2 & Stage 3. No undocumented modules or mismatched names are permitted.

```text
k70p-precision-lab/
├── pyproject.toml
├── requirements.txt
├── ARCHITECTURE.md
├── AUDIT_REPORT.md
├── README.md
├── lab/
│   ├── __init__.py
│   ├── cli.py
│   ├── adb_bridge.py
│   ├── preflight.py
│   ├── discovery.py
│   ├── telemetry_stream.py
│   ├── perfetto_runner.py
│   ├── cooldown_gate.py
│   ├── safety.py
│   ├── konabess_audit.py
│   ├── optimizer.py
│   ├── validator.py
│   └── profile_compiler.py
├── module/
│   └── k70p_runtime/
│       ├── module.prop
│       ├── customize.sh
│       ├── service.sh
│       ├── action.sh
│       ├── uninstall.sh
│       ├── bin/
│       │   └── runtime_guard.sh
│       ├── data/
│       │   └── profiles.json
│       └── webroot/
│           ├── index.html
│           ├── app.js
│           └── style.css
└── tests/
    ├── test_shell_mksh_safety.py
    ├── test_webui_bridge.js
    ├── test_perfetto_and_stream.py
    ├── test_konabess_audit.py
    └── test_optimizer_and_compiler.py
```

### 1.1 Runtime & Packaging Requirements
- **Python:** `>=3.11`
- **Core Python Dependencies (`pyproject.toml` & `requirements.txt`):**
  - `pydantic>=2.6,<3.0`
  - `optuna>=3.5,<5.0`
  - `typer>=0.12,<1.0`
  - `rich>=13.7,<15.0`
- **Optional / Lazy-Imported Host Dependencies:**
  - `perfetto>=0.11` (lazy-imported only inside `PerfettoRunner`; NEVER required at import time so offline tests run cleanly)
  - `plotly>=5.20` (lazy-imported only when exporting HTML reports; NEVER required at import time)
- **Dev / Test Dependencies:**
  - `pytest>=8.0`
  - Node.js `>=18` (for `node tests/test_webui_bridge.js`)
- **Builder Ownership Split:**
  - `builder-core`: `pyproject.toml`, `requirements.txt`, `README.md`, `lab/__init__.py`, `lab/adb_bridge.py`, `lab/preflight.py`, `lab/discovery.py`, `lab/telemetry_stream.py`, `lab/perfetto_runner.py`, `lab/cooldown_gate.py`, `lab/safety.py`, `tests/test_perfetto_and_stream.py`
  - `builder-opt`: `lab/konabess_audit.py`, `lab/optimizer.py`, `lab/validator.py`, `lab/profile_compiler.py`, `lab/cli.py`, `tests/test_konabess_audit.py`, `tests/test_optimizer_and_compiler.py`
  - `builder-module`: `module/k70p_runtime/**`, `tests/test_shell_mksh_safety.py`, `tests/test_webui_bridge.js`
  - `auditor`: Red-team verification & `AUDIT_REPORT.md`

---

## 2. Exact JSON Contracts

All JSON files MUST include `"schema_version": "1.0.0"` and serialize deterministically (`json.dumps(model.model_dump(), indent=2)`).

### 2.1 `capabilities.json`

Produced by `DeviceDiscovery.discover_capabilities()`. Captures all verified writable sysfs/dev paths, frequency tables, thermal scaling, and calibrated power units.

| Field | Type | Unit / Constraint | Description |
|---|---|---|---|
| `schema_version` | `str` | `"1.0.0"` | Contract version |
| `discovered_at` | `str` | ISO-8601 UTC | Discovery timestamp |
| `device_serial` | `str` | — | ADB serial |
| `device_model` | `str` | — | `ro.product.model` (e.g., `"23117RK66C"`) |
| `soc` | `str` | — | `ro.board.platform` / `"SM8650"` |
| `kernel_release` | `str` | — | `uname -r` |
| `android_sdk` | `int` | `36` | `ro.build.version.sdk` |
| `cpu_policies` | `dict[str, CpuPolicyCapability]` | keys: `policy0`, `policy2`, `policy5`, `policy7` | 4 SM8650 CPU clusters |
| `cpu_policies[k].policy_id` | `int` | `0 \| 2 \| 5 \| 7` | Sysfs policy number |
| `cpu_policies[k].affected_cpus` | `list[int]` | e.g. `[0,1]`, `[2,3,4]`, `[5,6]`, `[7]` | CPU core IDs |
| `cpu_policies[k].scaling_available_frequencies` | `list[int]` | kHz (sorted ascending) | Valid frequency steps |
| `cpu_policies[k].scaling_min_freq_path` | `str` | abs sysfs path | Writable min freq |
| `cpu_policies[k].scaling_max_freq_path` | `str` | abs sysfs path | Writable max freq |
| `cpu_policies[k].scaling_cur_freq_path` | `str` | abs sysfs path | Readable current freq |
| `cpu_policies[k].walt_paths` | `WaltPaths` | `{up_rate_limit_us, down_rate_limit_us, hispeed_load}` | `str \| None` per field |
| `gpu` | `GpuCapability` | `/sys/class/kgsl/kgsl-3d0/` | KGSL + devfreq metadata |
| `gpu.pwrlevel_table` | `list[GpuPwrLevel]` | `pwrlevel: int`, `freq_mhz: int`, `freq_hz: int` | Ordered by `pwrlevel` ascending |
| `gpu.freq_direction` | `Literal` | `"descending_pwrlevel" \| "ascending_pwrlevel"` | `"descending_pwrlevel"` when `pwrlevel 0` = max freq |
| `gpu.min_pwrlevel_path` | `str` | abs sysfs path | Lower-bound pwrlevel (lowest freq cap in descending mode) |
| `gpu.max_pwrlevel_path` | `str` | abs sysfs path | Upper-bound pwrlevel (highest freq cap in descending mode) |
| `gpu.thermal_pwrlevel_path` | `str` | abs sysfs path | Thermal daemon cap pwrlevel |
| `gpu.gpuclk_path` | `str` | abs sysfs path | Current GPU clock in Hz |
| `gpu.bus_split_path` | `str \| None` | abs sysfs path | KGSL bus split toggle (`0` or `1`) |
| `gpu.devfreq` | `GpuDevfreqPaths` | `{min_freq_path, max_freq_path, cur_freq_path, available_frequencies_path}` | `str \| None` per path |
| `thermal_zones` | `ThermalZonesCapability` | keys: `battery`, `skin`, `soc` | Explicitly separated sensors |
| `thermal_zones.<role>.zone_path` | `str` | abs sysfs `temp` file | e.g. `/sys/class/thermal/thermal_zoneX/temp` |
| `thermal_zones.<role>.type` | `str` | zone type string | `skin` prioritizes `xo-therm` then `quiet-therm` |
| `thermal_zones.<role>.scale_to_c` | `float` | `0.001` or `1.0` | Multiplier `raw * scale_to_c = °C` |
| `power_calibration` | `PowerCalibration` | — | Battery current/voltage calibration |
| `power_calibration.current_now_path` | `str` | abs sysfs path | e.g. `/sys/class/power_supply/battery/current_now` |
| `power_calibration.voltage_now_path` | `str` | abs sysfs path | e.g. `/sys/class/power_supply/battery/voltage_now` |
| `power_calibration.status_path` | `str` | abs sysfs path | e.g. `/sys/class/power_supply/battery/status` |
| `power_calibration.capacity_path` | `str` | abs sysfs path | e.g. `/sys/class/power_supply/battery/capacity` |
| `power_calibration.current_sign` | `Literal[1, -1]` | `+1` or `-1` | Sign multiplier so discharging current > 0 |
| `power_calibration.current_unit_scale` | `float` | to mA (`0.001` for uA) | `raw * current_unit_scale = mA` |
| `power_calibration.voltage_unit_scale` | `float` | to V (`0.000001` for uV) | `raw * voltage_unit_scale = V` |
| `power_calibration.verified_idle_power_w` | `float` | Watts `[0.5, 4.5]` | Verified idle discharge power |
| `uclamp` | `UclampCapability` | `top_app_min_path`, `top_app_max_path`, `writable` | `top-app` cgroup uclamp paths |
| `display` | `DisplayCapability` | `dfps_enable_path: str \| None` | Dynamic FPS toggle sysfs if present |

**Example `capabilities.json`:**
```json
{
  "schema_version": "1.0.0",
  "discovered_at": "2026-11-25T16:00:00Z",
  "device_serial": "abc12345",
  "device_model": "23117RK66C",
  "soc": "SM8650",
  "kernel_release": "6.1.75-android14-11-g123456",
  "android_sdk": 36,
  "cpu_policies": {
    "policy0": {
      "policy_id": 0,
      "affected_cpus": [0, 1],
      "scaling_available_frequencies": [307200, 614400, 1056000, 1516800, 1958400, 2265600],
      "scaling_min_freq_path": "/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq",
      "scaling_max_freq_path": "/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq",
      "scaling_cur_freq_path": "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq",
      "walt_paths": {
        "up_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy0/walt/up_rate_limit_us",
        "down_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy0/walt/down_rate_limit_us",
        "hispeed_load": "/sys/devices/system/cpu/cpufreq/policy0/walt/hispeed_load"
      }
    },
    "policy2": {
      "policy_id": 2,
      "affected_cpus": [2, 3, 4],
      "scaling_available_frequencies": [499200, 940800, 1440000, 1996800, 2553600, 3148800],
      "scaling_min_freq_path": "/sys/devices/system/cpu/cpufreq/policy2/scaling_min_freq",
      "scaling_max_freq_path": "/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq",
      "scaling_cur_freq_path": "/sys/devices/system/cpu/cpufreq/policy2/scaling_cur_freq",
      "walt_paths": {
        "up_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy2/walt/up_rate_limit_us",
        "down_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy2/walt/down_rate_limit_us",
        "hispeed_load": "/sys/devices/system/cpu/cpufreq/policy2/walt/hispeed_load"
      }
    },
    "policy5": {
      "policy_id": 5,
      "affected_cpus": [5, 6],
      "scaling_available_frequencies": [499200, 940800, 1440000, 1996800, 2553600, 2956800],
      "scaling_min_freq_path": "/sys/devices/system/cpu/cpufreq/policy5/scaling_min_freq",
      "scaling_max_freq_path": "/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq",
      "scaling_cur_freq_path": "/sys/devices/system/cpu/cpufreq/policy5/scaling_cur_freq",
      "walt_paths": {
        "up_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy5/walt/up_rate_limit_us",
        "down_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy5/walt/down_rate_limit_us",
        "hispeed_load": "/sys/devices/system/cpu/cpufreq/policy5/walt/hispeed_load"
      }
    },
    "policy7": {
      "policy_id": 7,
      "affected_cpus": [7],
      "scaling_available_frequencies": [614400, 1152000, 1747200, 2380800, 2860800, 3302400],
      "scaling_min_freq_path": "/sys/devices/system/cpu/cpufreq/policy7/scaling_min_freq",
      "scaling_max_freq_path": "/sys/devices/system/cpu/cpufreq/policy7/scaling_max_freq",
      "scaling_cur_freq_path": "/sys/devices/system/cpu/cpufreq/policy7/scaling_cur_freq",
      "walt_paths": {
        "up_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy7/walt/up_rate_limit_us",
        "down_rate_limit_us": "/sys/devices/system/cpu/cpufreq/policy7/walt/down_rate_limit_us",
        "hispeed_load": "/sys/devices/system/cpu/cpufreq/policy7/walt/hispeed_load"
      }
    }
  },
  "gpu": {
    "kgsl_base_path": "/sys/class/kgsl/kgsl-3d0",
    "pwrlevel_table": [
      {"pwrlevel": 0, "freq_mhz": 903, "freq_hz": 903000000},
      {"pwrlevel": 1, "freq_mhz": 770, "freq_hz": 770000000},
      {"pwrlevel": 2, "freq_mhz": 650, "freq_hz": 650000000},
      {"pwrlevel": 3, "freq_mhz": 525, "freq_hz": 525000000},
      {"pwrlevel": 4, "freq_mhz": 401, "freq_hz": 401000000},
      {"pwrlevel": 5, "freq_mhz": 290, "freq_hz": 290000000}
    ],
    "freq_direction": "descending_pwrlevel",
    "min_pwrlevel_path": "/sys/class/kgsl/kgsl-3d0/min_pwrlevel",
    "max_pwrlevel_path": "/sys/class/kgsl/kgsl-3d0/max_pwrlevel",
    "thermal_pwrlevel_path": "/sys/class/kgsl/kgsl-3d0/thermal_pwrlevel",
    "gpuclk_path": "/sys/class/kgsl/kgsl-3d0/gpuclk",
    "bus_split_path": "/sys/class/kgsl/kgsl-3d0/bus_split",
    "devfreq": {
      "min_freq_path": "/sys/class/kgsl/kgsl-3d0/devfreq/min_freq",
      "max_freq_path": "/sys/class/kgsl/kgsl-3d0/devfreq/max_freq",
      "cur_freq_path": "/sys/class/kgsl/kgsl-3d0/devfreq/cur_freq",
      "available_frequencies_path": "/sys/class/kgsl/kgsl-3d0/devfreq/available_frequencies"
    }
  },
  "thermal_zones": {
    "battery": {"zone_path": "/sys/class/thermal/thermal_zone32/temp", "type": "battery", "scale_to_c": 0.001},
    "skin": {"zone_path": "/sys/class/thermal/thermal_zone18/temp", "type": "xo-therm", "scale_to_c": 0.001},
    "soc": {"zone_path": "/sys/class/thermal/thermal_zone4/temp", "type": "cpu-0-0-usr", "scale_to_c": 0.001}
  },
  "power_calibration": {
    "current_now_path": "/sys/class/power_supply/battery/current_now",
    "voltage_now_path": "/sys/class/power_supply/battery/voltage_now",
    "status_path": "/sys/class/power_supply/battery/status",
    "capacity_path": "/sys/class/power_supply/battery/capacity",
    "current_sign": -1,
    "current_unit_scale": 0.001,
    "voltage_unit_scale": 0.000001,
    "verified_idle_power_w": 1.42
  },
  "uclamp": {
    "top_app_min_path": "/dev/cpuctl/top-app/cpu.uclamp.min",
    "top_app_max_path": "/dev/cpuctl/top-app/cpu.uclamp.max",
    "writable": true
  },
  "display": {
    "dfps_enable_path": "/sys/devices/virtual/mi_display/disp_feature/disp-DSI-0/dfps_enable"
  }
}
```

---

### 2.2 `stock_baseline.json`

Pre-tuning immutable snapshot used by `SafetyGuard.emergency_restore()` and `ProfileCompiler` (`baseline` & `modes.stock`).

**Fields:**
- `schema_version`: `"1.0.0"`
- `captured_at`: `str` (ISO-8601 UTC)
- `cpu_policies`: `dict[str, CpuPolicySnapshot]` (`policy0`, `policy2`, `policy5`, `policy7` -> `{"scaling_min_freq": int, "scaling_max_freq": int}`)
- `gpu`: `{"min_pwrlevel": int, "max_pwrlevel": int, "bus_split": int | None}`
- `walt`: `dict[str, WaltSnapshot]` (`policy0..7` -> `{"up_rate_limit_us": int | None, "down_rate_limit_us": int | None, "hispeed_load": int | None}`)
- `uclamp`: `{"top_app_min": str, "top_app_max": str}` (raw sysfs value string, e.g. `"0.00"` or `"1024"` / `"max"`)
- `vm`: `dict[str, int]` (`swappiness`, `vfs_cache_pressure`, `dirty_ratio`, `dirty_background_ratio`, `page_cluster`)
- `dfps_enable`: `int | None`
- `android_settings`: `{"system": dict[str, str], "global": dict[str, str], "secure": dict[str, str]}` (includes `screen_brightness`, `screen_brightness_mode`, etc.)
- `baseline_metrics`: `{"perfetto": PerfettoMetrics, "telemetry": TelemetrySummary} | None`

**Example `stock_baseline.json`:**
```json
{
  "schema_version": "1.0.0",
  "captured_at": "2026-11-25T16:05:00Z",
  "cpu_policies": {
    "policy0": {"scaling_min_freq": 307200, "scaling_max_freq": 2265600},
    "policy2": {"scaling_min_freq": 499200, "scaling_max_freq": 3148800},
    "policy5": {"scaling_min_freq": 499200, "scaling_max_freq": 2956800},
    "policy7": {"scaling_min_freq": 614400, "scaling_max_freq": 3302400}
  },
  "gpu": {"min_pwrlevel": 5, "max_pwrlevel": 0, "bus_split": 1},
  "walt": {
    "policy0": {"up_rate_limit_us": 500, "down_rate_limit_us": 2000, "hispeed_load": 90},
    "policy2": {"up_rate_limit_us": 500, "down_rate_limit_us": 2000, "hispeed_load": 90},
    "policy5": {"up_rate_limit_us": 500, "down_rate_limit_us": 2000, "hispeed_load": 90},
    "policy7": {"up_rate_limit_us": 500, "down_rate_limit_us": 2000, "hispeed_load": 90}
  },
  "uclamp": {"top_app_min": "0.00", "top_app_max": "max"},
  "vm": {
    "swappiness": 100,
    "vfs_cache_pressure": 100,
    "dirty_ratio": 20,
    "dirty_background_ratio": 10,
    "page_cluster": 0
  },
  "dfps_enable": 1,
  "android_settings": {
    "system": {"screen_brightness": "120", "screen_brightness_mode": "0"},
    "global": {"stay_on_while_plugged_in": "0"},
    "secure": {}
  },
  "baseline_metrics": {
    "perfetto": {
      "frame_count": 1480,
      "avg_fps": 58.9,
      "low_1pct_fps": 49.2,
      "low_0_1pct_fps": 38.5,
      "p99_frame_ms": 22.1,
      "jank_ratio_pct": 4.2,
      "frametime_cv": 0.14,
      "cpu_freq_dist_mhz": {"policy7": {"2380": 0.45, "2860": 0.35}},
      "gpu_freq_dist_mhz": {"525": 0.60, "650": 0.40},
      "throttle_onset_s": 42.0,
      "invalid_reason": null
    },
    "telemetry": {
      "sample_count": 60,
      "valid_power_samples": 60,
      "na_count": 0,
      "duration_s": 30.0,
      "t_batt_start_c": 35.8,
      "t_batt_peak_c": 38.9,
      "t_skin_peak_c": 39.4,
      "t_soc_peak_c": 68.5,
      "dt_batt_dt_c_per_min": 1.15,
      "avg_power_w": 6.45,
      "daemon_override_pct": 0.0
    }
  }
}
```

---

### 2.3 `trial_result.json`

Emitted per Optuna trial and soak run.

**Fields:**
- `schema_version`: `"1.0.0"`
- `trial_id`: `int`
- `params`: `dict[str, int | float | str | bool]`
- `perfetto`: `PerfettoMetrics`
- `telemetry`: `TelemetrySummary` (`daemon_override_pct`, `t_batt_start_c`, `t_batt_peak_c`, `t_skin_peak_c`, `t_soc_peak_c`, `dt_batt_dt_c_per_min`, `avg_power_w`, `sample_count`, `valid_power_samples`, `na_count`, `duration_s`)
- `perf_score`: `float`
- `invalid_reason`: `str | None`
- `aborted_by_safety`: `bool`

**Example `trial_result.json`:**
```json
{
  "schema_version": "1.0.0",
  "trial_id": 14,
  "params": {
    "p0_max_khz": 1958400,
    "p2_max_khz": 2553600,
    "p5_max_khz": 2553600,
    "p7_max_khz": 2860800,
    "gpu_max_pwrlevel": 1,
    "gpu_min_pwrlevel": 5,
    "uclamp_top_min": 256,
    "walt_up_rate_us": 1000,
    "walt_down_rate_us": 2000,
    "walt_hispeed_load": 85
  },
  "perfetto": {
    "frame_count": 1502,
    "avg_fps": 59.8,
    "low_1pct_fps": 54.6,
    "low_0_1pct_fps": 46.1,
    "p99_frame_ms": 18.4,
    "jank_ratio_pct": 1.8,
    "frametime_cv": 0.08,
    "cpu_freq_dist_mhz": {"policy7": {"2380": 0.72, "2860": 0.28}},
    "gpu_freq_dist_mhz": {"525": 0.55, "650": 0.45},
    "throttle_onset_s": null,
    "invalid_reason": null
  },
  "telemetry": {
    "sample_count": 60,
    "valid_power_samples": 60,
    "na_count": 0,
    "duration_s": 30.0,
    "t_batt_start_c": 36.1,
    "t_batt_peak_c": 38.4,
    "t_skin_peak_c": 39.0,
    "t_soc_peak_c": 65.2,
    "dt_batt_dt_c_per_min": 0.46,
    "avg_power_w": 5.32,
    "daemon_override_pct": 0.0
  },
  "perf_score": 0.9281,
  "invalid_reason": null,
  "aborted_by_safety": false
}
```

---

### 2.4 `konabess_audit.json`

Produced by `KonabessAuditor.run_audit()`. Tests each KGSL `pwrlevel` step individually (`min_pwrlevel == max_pwrlevel == level`) while scanning kernel `dmesg` for GPU undervolt faults and detecting `bus_min` anomalies.

**Fields:**
- `schema_version`: `"1.0.0"`
- `audited_at`: `str` (ISO-8601 UTC)
- `device_info`: `dict[str, str | int]` (`model`, `soc`, `kernel_release`, `android_sdk`, `device_serial`)
- `dmesg_start_marker`: `str` (unique marker anchored via `write_kmsg_marker`)
- `levels`: `list[KonabessLevelResult]`:
  - `pwrlevel`: `int`
  - `freq_mhz`: `int`
  - `avg_fps`: `float`
  - `low_1pct_fps`: `float`
  - `low_0_1pct_fps`: `float`
  - `p99_frame_ms`: `float`
  - `avg_power_w`: `float`
  - `fps_per_watt`: `float`
  - `dt_dt_c_per_min`: `float`
  - `stability_status`: `Literal["STABLE", "UNSTABLE_UNDERVOLT", "INVALID"]`
  - `dmesg_faults`: `list[str]`
  - `bus_min_anomaly_warning`: `bool`
  - `invalid_reason`: `str | None`
- `vf_knee_levels`: `list[dict[str, int | float | str]]` (summary of V/F sweetspot knee levels)
- `bus_min_anomalies`: `list[dict[str, int | float | str]]`

**Example `konabess_audit.json`:**
```json
{
  "schema_version": "1.0.0",
  "audited_at": "2026-11-25T16:15:00Z",
  "device_info": {
    "model": "23117RK66C",
    "soc": "SM8650",
    "kernel_release": "6.1.75-android14-11-g123456",
    "android_sdk": 36,
    "device_serial": "abc12345"
  },
  "dmesg_start_marker": "K70P_AUDIT_START_1732551300",
  "levels": [
    {
      "pwrlevel": 0,
      "freq_mhz": 903,
      "avg_fps": 60.0,
      "low_1pct_fps": 57.1,
      "low_0_1pct_fps": 52.0,
      "p99_frame_ms": 17.5,
      "avg_power_w": 7.85,
      "fps_per_watt": 7.64,
      "dt_dt_c_per_min": 0.95,
      "stability_status": "STABLE",
      "dmesg_faults": [],
      "bus_min_anomaly_warning": false,
      "invalid_reason": null
    },
    {
      "pwrlevel": 2,
      "freq_mhz": 650,
      "avg_fps": 59.8,
      "low_1pct_fps": 56.2,
      "low_0_1pct_fps": 50.1,
      "p99_frame_ms": 18.1,
      "avg_power_w": 4.92,
      "fps_per_watt": 12.15,
      "dt_dt_c_per_min": 0.38,
      "stability_status": "STABLE",
      "dmesg_faults": [],
      "bus_min_anomaly_warning": false,
      "invalid_reason": null
    }
  ],
  "vf_knee_levels": [
    {"pwrlevel": 2, "freq_mhz": 650, "fps_per_watt": 12.15, "reason": "Optimal efficiency knee"}
  ],
  "bus_min_anomalies": []
}
```

---

### 2.5 `profiles.json`

Versioned schema produced by `lab/profile_compiler.py` AND consumed by BOTH `module/k70p_runtime/bin/runtime_guard.sh` (`awk` parser) and `module/k70p_runtime/webroot/app.js`.

**Strict Structural Invariants:**
- Must be formatted with `json.dumps(payload, indent=2)` (2-space indent, one field per line for scalar leaves, `game_packages` as array of strings).
- `module_id` MUST equal `"k70p_runtime"`.
- `active_mode` MUST be one of `"auto" | "tec_cooler" | "cool" | "stock"`.
- `daily` MUST unlock 100% CPU/GPU min..max frequencies, keep all CPU cores (`cpu0..cpu7`, including A520) online, and apply clean WALT/VM (without touching HyperOS `dfps_enable`, which is only restored to `baseline` on `uninstall.sh`).
- `modes.auto.stages` MUST contain `stage_0_burst`, `stage_1_sweetspot`, `stage_2_sustained`, `stage_3_safety` with explicit `enter_temp_c` / `recover_temp_c`:
  - `stage_0_burst`: `enter_temp_c: 0.0`, `recover_temp_c: 0.0`
  - `stage_1_sweetspot`: `enter_temp_c: 41.0`, `recover_temp_c: 39.8`
  - `stage_2_sustained`: `enter_temp_c: 43.2`, `recover_temp_c: 42.0`
  - `stage_3_safety`: `enter_temp_c: 45.2`, `recover_temp_c: 43.5`
- `modes.tec_cooler`: 100% unlocked CPU/GPU + emergency guard:
  - `emergency_batt_c: 46.5`, `recover_batt_c: 44.0`
  - `emergency_soc_c: 92.0`, `recover_soc_c: 84.0`
- `modes.cool`: target `<= 41.5` °C with explicit `enter_temp_c` / `recover_temp_c` thresholds (`stage_1_cool`: `39.5` / `38.2`, `stage_2_cool_cap`: `41.5` / `40.0`).
- `modes.stock`: restores `baseline`.
- `games`: per-package `games.<pkg>` overrides (e.g., `preferred_mode`, `fps_target`, `p7_max`, `gpu_max_pwrlevel`, `uclamp_top_min`).

**Complete `profiles.json` Example:**
```json
{
  "schema_version": "1.0.0",
  "module_id": "k70p_runtime",
  "active_mode": "auto",
  "updated_at": "2026-11-25T16:30:00Z",
  "game_packages": [
    "com.miHoYo.GenshinImpact",
    "com.HoYoverse.Nap",
    "com.tencent.tmgp.sgame"
  ],
  "sysfs_paths": {
    "p0_min": "/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq",
    "p0_max": "/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq",
    "p2_min": "/sys/devices/system/cpu/cpufreq/policy2/scaling_min_freq",
    "p2_max": "/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq",
    "p5_min": "/sys/devices/system/cpu/cpufreq/policy5/scaling_min_freq",
    "p5_max": "/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq",
    "p7_min": "/sys/devices/system/cpu/cpufreq/policy7/scaling_min_freq",
    "p7_max": "/sys/devices/system/cpu/cpufreq/policy7/scaling_max_freq",
    "gpu_min_pwrlevel": "/sys/class/kgsl/kgsl-3d0/min_pwrlevel",
    "gpu_max_pwrlevel": "/sys/class/kgsl/kgsl-3d0/max_pwrlevel",
    "gpu_bus_split": "/sys/class/kgsl/kgsl-3d0/bus_split",
    "uclamp_top_min": "/dev/cpuctl/top-app/cpu.uclamp.min",
    "uclamp_top_max": "/dev/cpuctl/top-app/cpu.uclamp.max",
    "dfps_enable": "/sys/devices/virtual/mi_display/disp_feature/disp-DSI-0/dfps_enable",
    "batt_temp": "/sys/class/thermal/thermal_zone32/temp",
    "skin_temp": "/sys/class/thermal/thermal_zone18/temp",
    "soc_temp": "/sys/class/thermal/thermal_zone4/temp",
    "batt_scale": "0.001",
    "skin_scale": "0.001",
    "soc_scale": "0.001",
    "vm_swappiness": "/proc/sys/vm/swappiness",
    "vm_vfs_cache_pressure": "/proc/sys/vm/vfs_cache_pressure",
    "walt_p0_up": "/sys/devices/system/cpu/cpufreq/policy0/walt/up_rate_limit_us",
    "walt_p0_down": "/sys/devices/system/cpu/cpufreq/policy0/walt/down_rate_limit_us",
    "walt_p0_hispeed": "/sys/devices/system/cpu/cpufreq/policy0/walt/hispeed_load",
    "walt_p2_up": "/sys/devices/system/cpu/cpufreq/policy2/walt/up_rate_limit_us",
    "walt_p2_down": "/sys/devices/system/cpu/cpufreq/policy2/walt/down_rate_limit_us",
    "walt_p2_hispeed": "/sys/devices/system/cpu/cpufreq/policy2/walt/hispeed_load",
    "walt_p5_up": "/sys/devices/system/cpu/cpufreq/policy5/walt/up_rate_limit_us",
    "walt_p5_down": "/sys/devices/system/cpu/cpufreq/policy5/walt/down_rate_limit_us",
    "walt_p5_hispeed": "/sys/devices/system/cpu/cpufreq/policy5/walt/hispeed_load",
    "walt_p7_up": "/sys/devices/system/cpu/cpufreq/policy7/walt/up_rate_limit_us",
    "walt_p7_down": "/sys/devices/system/cpu/cpufreq/policy7/walt/down_rate_limit_us",
    "walt_p7_hispeed": "/sys/devices/system/cpu/cpufreq/policy7/walt/hispeed_load"
  },
  "baseline": {
    "p0_min": 307200,
    "p0_max": 2265600,
    "p2_min": 499200,
    "p2_max": 3148800,
    "p5_min": 499200,
    "p5_max": 2956800,
    "p7_min": 614400,
    "p7_max": 3302400,
    "gpu_min_pwrlevel": 5,
    "gpu_max_pwrlevel": 0,
    "gpu_bus_split": 1,
    "uclamp_top_min": "0.00",
    "uclamp_top_max": "max",
    "dfps_enable": 1,
    "vm_swappiness": 100,
    "vm_vfs_cache_pressure": 100,
    "walt_up_rate_us": 500,
    "walt_down_rate_us": 2000,
    "walt_hispeed_load": 90
  },
  "daily": {
    "all_cores_online": 1,
    "p0_min": 307200,
    "p0_max": 2265600,
    "p2_min": 499200,
    "p2_max": 3148800,
    "p5_min": 499200,
    "p5_max": 2956800,
    "p7_min": 614400,
    "p7_max": 3302400,
    "gpu_min_pwrlevel": 5,
    "gpu_max_pwrlevel": 0,
    "gpu_bus_split": 1,
    "uclamp_top_min": "0.00",
    "uclamp_top_max": "max",
    "dfps_enable": 0,
    "vm_swappiness": 60,
    "vm_vfs_cache_pressure": 80,
    "walt_up_rate_us": 1000,
    "walt_down_rate_us": 2000,
    "walt_hispeed_load": 90
  },
  "modes": {
    "auto": {
      "stages": {
        "stage_0_burst": {
          "enter_temp_c": 0.0,
          "recover_temp_c": 0.0,
          "p0_max": 2265600,
          "p2_max": 3148800,
          "p5_max": 2956800,
          "p7_max": 3302400,
          "gpu_max_pwrlevel": 0,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "25.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 500,
          "walt_down_rate_us": 4000,
          "walt_hispeed_load": 80,
          "dfps_enable": 0
        },
        "stage_1_sweetspot": {
          "enter_temp_c": 41.0,
          "recover_temp_c": 39.8,
          "p0_max": 1958400,
          "p2_max": 2553600,
          "p5_max": 2553600,
          "p7_max": 2860800,
          "gpu_max_pwrlevel": 1,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "15.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 1000,
          "walt_down_rate_us": 2000,
          "walt_hispeed_load": 85,
          "dfps_enable": 0
        },
        "stage_2_sustained": {
          "enter_temp_c": 43.2,
          "recover_temp_c": 42.0,
          "p0_max": 1516800,
          "p2_max": 1996800,
          "p5_max": 1996800,
          "p7_max": 2380800,
          "gpu_max_pwrlevel": 2,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "10.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 2000,
          "walt_down_rate_us": 1000,
          "walt_hispeed_load": 90,
          "dfps_enable": 0
        },
        "stage_3_safety": {
          "enter_temp_c": 45.2,
          "recover_temp_c": 43.5,
          "p0_max": 1516800,
          "p2_max": 1440000,
          "p5_max": 1440000,
          "p7_max": 1747200,
          "gpu_max_pwrlevel": 3,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "0.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 4000,
          "walt_down_rate_us": 500,
          "walt_hispeed_load": 95,
          "dfps_enable": 0
        }
      }
    },
    "tec_cooler": {
      "emergency_batt_c": 46.5,
      "recover_batt_c": 44.0,
      "emergency_soc_c": 92.0,
      "recover_soc_c": 84.0,
      "p0_max": 2265600,
      "p2_max": 3148800,
      "p5_max": 2956800,
      "p7_max": 3302400,
      "gpu_max_pwrlevel": 0,
      "gpu_min_pwrlevel": 5,
      "uclamp_top_min": "35.00",
      "uclamp_top_max": "max",
      "walt_up_rate_us": 500,
      "walt_down_rate_us": 8000,
      "walt_hispeed_load": 75,
      "dfps_enable": 0,
      "emergency_fallback": {
        "p0_max": 1516800,
        "p2_max": 1440000,
        "p5_max": 1440000,
        "p7_max": 1747200,
        "gpu_max_pwrlevel": 3,
        "gpu_min_pwrlevel": 5,
        "uclamp_top_min": "0.00",
        "uclamp_top_max": "max",
        "walt_up_rate_us": 4000,
        "walt_down_rate_us": 500,
        "walt_hispeed_load": 95,
        "dfps_enable": 0
      }
    },
    "cool": {
      "target_temp_c": 41.5,
      "stages": {
        "stage_1_cool": {
          "enter_temp_c": 0.0,
          "recover_temp_c": 0.0,
          "p0_max": 1516800,
          "p2_max": 1996800,
          "p5_max": 1996800,
          "p7_max": 2380800,
          "gpu_max_pwrlevel": 2,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "5.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 2000,
          "walt_down_rate_us": 1000,
          "walt_hispeed_load": 90,
          "dfps_enable": 0
        },
        "stage_2_cool_cap": {
          "enter_temp_c": 41.5,
          "recover_temp_c": 40.0,
          "p0_max": 1056000,
          "p2_max": 1440000,
          "p5_max": 1440000,
          "p7_max": 1747200,
          "gpu_max_pwrlevel": 3,
          "gpu_min_pwrlevel": 5,
          "uclamp_top_min": "0.00",
          "uclamp_top_max": "max",
          "walt_up_rate_us": 4000,
          "walt_down_rate_us": 500,
          "walt_hispeed_load": 95,
          "dfps_enable": 0
        }
      }
    },
    "stock": {
      "restore_baseline": true
    }
  },
  "games": {
    "com.miHoYo.GenshinImpact": {
      "preferred_mode": "auto",
      "fps_target": 60,
      "p7_max": 2860800,
      "gpu_max_pwrlevel": 1,
      "dfps_enable": 0
    }
  }
}
```

---

### 2.6 `runtime_state.json`

Written atomically by `runtime_guard.sh` into `$MODDIR/data/runtime_state.json` and read by `webroot/app.js`.

| Field | Type | Unit / Values | Description |
|---|---|---|---|
| `schema_version` | `str` | `"1.0.0"` | Schema version |
| `daemon_pid` | `int` | PID | Active `runtime_guard.sh` PID |
| `timestamp` | `int` | Unix epoch seconds | Last state update time |
| `screen_on` | `bool` | `true \| false` | Current display wake state |
| `active_mode` | `str` | `"auto" \| "tec_cooler" \| "cool" \| "stock"` | Active policy mode |
| `foreground_pkg` | `str` | package name or `"none"` | Focused Android app package |
| `is_game` | `bool` | `true \| false` | Whether `foreground_pkg` is in `game_packages` |
| `active_stage` | `str` | e.g. `"daily"`, `"stage_1_sweetspot"`, `"stock"`, `"screen_off"` | Currently enforced stage |
| `t_batt_c` | `float \| null` | °C | Battery temp (`null` if sensor unreadable) |
| `t_skin_c` | `float \| null` | °C | Skin temp (`null` if sensor unreadable) |
| `t_soc_c` | `float \| null` | °C | SoC temp (`null` if sensor unreadable) |
| `last_error` | `str \| null` | message or `null` | Last non-fatal error string |

**Example `runtime_state.json`:**
```json
{
  "schema_version": "1.0.0",
  "daemon_pid": 14822,
  "timestamp": 1764088200,
  "screen_on": true,
  "active_mode": "auto",
  "foreground_pkg": "com.miHoYo.GenshinImpact",
  "is_game": true,
  "active_stage": "stage_1_sweetspot",
  "t_batt_c": 41.3,
  "t_skin_c": 40.1,
  "t_soc_c": 69.4,
  "last_error": null
}
```

---

## 3. Exact Persistent Telemetry Stream CSV Specification

`TelemetryStream` spawns ONE persistent `adb shell "su -c '<remote_loop>'"` stream sampling at **2 Hz (500 ms period)**.

### 3.1 Exact CSV Header & Column Order (21 Columns)

```csv
ts_ms,batt_status,batt_pct,power_mw,t_batt_c,t_skin_c,t_soc_c,p0_cur_khz,p0_max_khz,p2_cur_khz,p2_max_khz,p5_cur_khz,p5_max_khz,p7_cur_khz,p7_max_khz,gpu_mhz,gpu_therm_lvl,gpu_max_lvl,gpu_min_lvl,psi_mem_some10,psi_mem_full10
```

| # | Column | Type | Unit | Source / Conversion |
|---|---|---|---|---|
| 1 | `ts_ms` | `int` | ms | Unix epoch milliseconds (`date +%s%3N` or fallback `${s}000`) |
| 2 | `batt_status` | `str` | enum | `Charging`, `Discharging`, `Full`, `Not charging`, `Unknown`, or `NA` |
| 3 | `batt_pct` | `int` | `%` | `0..100` from `capacity_path`, or `NA` |
| 4 | `power_mw` | `float` | mW | `(current_sign * raw_current * current_unit_scale) * (raw_voltage * voltage_unit_scale)` (positive = discharging, negative = charging), or `NA` |
| 5 | `t_batt_c` | `float` | °C | `raw * battery.scale_to_c`, or `NA` |
| 6 | `t_skin_c` | `float` | °C | `raw * skin.scale_to_c`, or `NA` |
| 7 | `t_soc_c` | `float` | °C | `raw * soc.scale_to_c`, or `NA` |
| 8 | `p0_cur_khz` | `int` | kHz | `policy0/scaling_cur_freq`, or `NA` |
| 9 | `p0_max_khz` | `int` | kHz | `policy0/scaling_max_freq`, or `NA` |
| 10 | `p2_cur_khz` | `int` | kHz | `policy2/scaling_cur_freq`, or `NA` |
| 11 | `p2_max_khz` | `int` | kHz | `policy2/scaling_max_freq`, or `NA` |
| 12 | `p5_cur_khz` | `int` | kHz | `policy5/scaling_cur_freq`, or `NA` |
| 13 | `p5_max_khz` | `int` | kHz | `policy5/scaling_max_freq`, or `NA` |
| 14 | `p7_cur_khz` | `int` | kHz | `policy7/scaling_cur_freq`, or `NA` |
| 15 | `p7_max_khz` | `int` | kHz | `policy7/scaling_max_freq`, or `NA` |
| 16 | `gpu_mhz` | `int` | MHz | `int(gpuclk_hz / 1000000)`, or `NA` |
| 17 | `gpu_therm_lvl` | `int` | pwrlevel | `kgsl-3d0/thermal_pwrlevel`, or `NA` |
| 18 | `gpu_max_lvl` | `int` | pwrlevel | `kgsl-3d0/max_pwrlevel`, or `NA` |
| 19 | `gpu_min_lvl` | `int` | pwrlevel | `kgsl-3d0/min_pwrlevel`, or `NA` |
| 20 | `psi_mem_some10` | `float` | `%` | `avg10` of `some` line in `/proc/pressure/memory`, or `NA` |
| 21 | `psi_mem_full10` | `float` | `%` | `avg10` of `full` line in `/proc/pressure/memory`, or `NA` |

### 3.2 Invalid-Sensor Handling Rules
- **NEVER emit `-999`, `-1`, or `0` as an error sentinel.**
- Whenever any sysfs/proc file is missing, unreadable, empty, or non-numeric, the remote stream MUST emit literal `NA` for that column.
- `TelemetryStream.parse_csv_row(line)` maps `"NA"` (case-insensitive) and empty fields to `None` on `TelemetrySample`.
- `TelemetrySummary.avg_power_w` is computed strictly over samples where `power_mw is not None` (`mean(power_mw) / 1000.0`, or `0.0` if `valid_power_samples == 0`).
- `TelemetrySummary.dt_batt_dt_c_per_min` is computed by ordinary least squares linear regression slope of `t_batt_c` vs `(ts_ms - ts_0_ms) / 60000.0` over valid `t_batt_c` samples (or `0.0` if `< 2` valid samples or `duration == 0`).

### 3.3 Exact `daemon_override_pct` Formula
Given a `TelemetryTarget` specifying the intended caps for the run (`p0_max_khz`, `p2_max_khz`, `p5_max_khz`, `p7_max_khz`, `gpu_max_lvl`, `gpu_min_lvl`, `gpu_freq_direction`):
For each sample $s_i$:
1. Collect all configured non-`None` target fields whose corresponding sample field is not `None`. If zero fields are available for sample $s_i$, skip $s_i$ (not counted in denominator).
2. Sample $s_i$ is marked `overridden = True` if ANY of the following holds:
   - For any configured CPU policy $p \in \{0, 2, 5, 7\}$: `s_i.p{p}_max_khz != target.p{p}_max_khz`
   - If `target.gpu_max_lvl is not None`:
     - `s_i.gpu_max_lvl is not None and s_i.gpu_max_lvl != target.gpu_max_lvl`, OR
     - (`s_i.gpu_therm_lvl is not None` and thermal daemon tightened GPU below target: `s_i.gpu_therm_lvl > target.gpu_max_lvl` when `gpu_freq_direction == "descending_pwrlevel"`, or `s_i.gpu_therm_lvl < target.gpu_max_lvl` when `"ascending_pwrlevel"`)
   - If `target.gpu_min_lvl is not None` and `s_i.gpu_min_lvl is not None`: `s_i.gpu_min_lvl != target.gpu_min_lvl`
3. Formula:
$$\text{daemon\_override\_pct} = \begin{cases} 0.0 & \text{if } N_{\text{valid\_target\_samples}} = 0 \\ 100.0 \times \frac{N_{\text{overridden}}}{N_{\text{valid\_target\_samples}}} & \text{otherwise} \end{cases}$$

---

## 4. Exact Python API Contracts (Builder A ↔ Builder B)

### 4.1 Exception Hierarchy (Defined in `lab/__init__.py`, re-exported in `lab/safety.py` and `lab/adb_bridge.py`)

```python
class K70PLabError(Exception):
    """Base exception for all K70P Precision Lab failures."""

class AdbConnectionError(K70PLabError):
    """ADB transport, device offline, or su root escalation failure."""

class PreflightError(K70PLabError):
    """Pre-run device readiness check failed."""

class SensorReadError(K70PLabError):
    """Missing, unreadable, or uncalibrated sysfs/thermal/power sensor."""

class SafetyAbortError(K70PLabError):
    """Hard thermal, battery, or sensor-loss safety limit breached."""

class GpuFaultError(K70PLabError):
    """Kernel dmesg reported KGSL/Adreno GPU fault or hang."""
```

### 4.2 Module-by-Module Signatures

#### `lab/adb_bridge.py`
```python
class CommandResult(BaseModel):
    returncode: int
    stdout: str
    stderr: str
    duration_s: float

class AdbBridge:
    def __init__(self, serial: str | None = None, adb_bin: str = "adb", default_timeout_s: float = 15.0) -> None: ...
    def run(self, args: list[str], timeout_s: float | None = None, check: bool = True) -> CommandResult: ...
    def shell(self, cmd: str, su: bool = False, timeout_s: float | None = None, check: bool = True) -> CommandResult: ...
    def read_sysfs(self, path: str, su: bool = True) -> str: ...
    def write_sysfs(self, path: str, value: str | int | float, verify: bool = True, su: bool = True) -> None: ...
    def push(self, local_path: Path | str, remote_path: str, timeout_s: float = 60.0) -> None: ...
    def pull(self, remote_path: str, local_path: Path | str, timeout_s: float = 60.0) -> None: ...
    def popen_su_stream(self, remote_cmd: str) -> subprocess.Popen[str]: ...
    def get_dmesg_tail(self, lines: int = 200) -> str: ...
    def write_kmsg_marker(self, marker: str) -> None: ...
```

#### `lab/preflight.py`
```python
class PreflightReport(BaseModel):
    ok: bool
    checks: dict[str, bool]
    device_serial: str
    root_uid: int
    perfetto_available: bool
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)

class PreflightChecker:
    def __init__(self, adb: AdbBridge) -> None: ...
    def run_all(self, require_screen_on: bool = True, max_start_batt_temp_c: float = 40.0) -> PreflightReport: ...
```

#### `lab/discovery.py`
Models: `WaltPaths`, `CpuPolicyCapability`, `GpuPwrLevel`, `GpuDevfreqPaths`, `GpuCapability`, `ThermalZoneInfo`, `ThermalZonesCapability`, `PowerCalibration`, `UclampCapability`, `DisplayCapability`, `DeviceCapabilities`, `CpuPolicySnapshot`, `GpuSnapshot`, `WaltSnapshot`, `UclampSnapshot`, `BaselineMetrics`, `StockBaseline`.
```python
class DeviceDiscovery:
    def __init__(self, adb: AdbBridge) -> None: ...
    def discover_capabilities(self, verify_idle_power: bool = True) -> DeviceCapabilities: ...
    def calibrate_power(self, duration_s: float = 3.0) -> PowerCalibration: ...
    def capture_stock_baseline(self, caps: DeviceCapabilities, baseline_metrics: BaselineMetrics | None = None) -> StockBaseline: ...
    def save_capabilities(self, caps: DeviceCapabilities, path: Path) -> None: ...
    def load_capabilities(self, path: Path) -> DeviceCapabilities: ...
    def save_stock_baseline(self, baseline: StockBaseline, path: Path) -> None: ...
    def load_stock_baseline(self, path: Path) -> StockBaseline: ...
```

#### `lab/telemetry_stream.py`
```python
class TelemetrySample(BaseModel):
    ts_ms: int
    batt_status: str | None = None
    batt_pct: int | None = None
    power_mw: float | None = None
    t_batt_c: float | None = None
    t_skin_c: float | None = None
    t_soc_c: float | None = None
    p0_cur_khz: int | None = None
    p0_max_khz: int | None = None
    p2_cur_khz: int | None = None
    p2_max_khz: int | None = None
    p5_cur_khz: int | None = None
    p5_max_khz: int | None = None
    p7_cur_khz: int | None = None
    p7_max_khz: int | None = None
    gpu_mhz: int | None = None
    gpu_therm_lvl: int | None = None
    gpu_max_lvl: int | None = None
    gpu_min_lvl: int | None = None
    psi_mem_some10: float | None = None
    psi_mem_full10: float | None = None

class TelemetryTarget(BaseModel):
    p0_max_khz: int | None = None
    p2_max_khz: int | None = None
    p5_max_khz: int | None = None
    p7_max_khz: int | None = None
    gpu_max_lvl: int | None = None
    gpu_min_lvl: int | None = None
    gpu_freq_direction: Literal["descending_pwrlevel", "ascending_pwrlevel"] = "descending_pwrlevel"

class TelemetrySummary(BaseModel):
    sample_count: int
    valid_power_samples: int
    na_count: int
    duration_s: float
    t_batt_start_c: float
    t_batt_peak_c: float
    t_skin_peak_c: float
    t_soc_peak_c: float
    dt_batt_dt_c_per_min: float
    avg_power_w: float
    daemon_override_pct: float

class TelemetryStream:
    CSV_HEADER: ClassVar[list[str]]
    def __init__(self, adb: AdbBridge, caps: DeviceCapabilities, interval_ms: int = 500, csv_path: Path | None = None) -> None: ...
    def build_remote_loop_command(self) -> str: ...
    def start(self) -> None: ...
    def stop(self) -> list[TelemetrySample]: ...
    def get_samples(self) -> list[TelemetrySample]: ...
    def get_latest(self) -> TelemetrySample | None: ...
    @staticmethod
    def parse_csv_row(line: str) -> TelemetrySample: ...
    @staticmethod
    def summarize(samples: list[TelemetrySample], target: TelemetryTarget | None = None) -> TelemetrySummary: ...
```

#### `lab/perfetto_runner.py`
**Lazy Import & Offline Testability Requirement:**
- `perfetto` (`perfetto.trace_processor`) and `plotly` MUST NEVER be imported at module top-level. Import `perfetto.trace_processor.TraceProcessor` lazily inside `_open_trace_processor(trace_path)` ONLY when `trace_processor_factory` is `None`.
- Accepting `trace_processor_factory: Callable[[str], Any] | None = None` in `PerfettoRunner.__init__` allows unit tests to inject a fake/mock TraceProcessor exposing `.query(sql: str)` and `.close()` with zero network calls and without `perfetto` installed.

```python
class PerfettoConfig(BaseModel):
    duration_ms: int = 30000
    warmup_s: float = 5.0
    target_package: str | None = None
    buffer_size_kb: int = 65536
    ftrace_events: list[str] = Field(default_factory=lambda: [
        "power/cpu_frequency",
        "power/gpu_frequency",
        "kgsl/kgsl_pwrlevel",
        "thermal/thermal_temperature",
    ])

class PerfettoMetrics(BaseModel):
    frame_count: int
    avg_fps: float
    low_1pct_fps: float
    low_0_1pct_fps: float
    p99_frame_ms: float
    jank_ratio_pct: float
    frametime_cv: float
    cpu_freq_dist_mhz: dict[str, dict[int, float]] = Field(default_factory=dict)
    gpu_freq_dist_mhz: dict[int, float] = Field(default_factory=dict)
    throttle_onset_s: float | None = None
    invalid_reason: str | None = None

class PerfettoRunner:
    def __init__(self, adb: AdbBridge | None = None, trace_processor_factory: Callable[[str], Any] | None = None) -> None: ...
    def render_pbtxt(self, config: PerfettoConfig) -> str: ...
    def record_trace(self, config: PerfettoConfig, local_trace_path: Path) -> Path: ...
    def analyze_trace(self, trace_path: Path, config: PerfettoConfig) -> PerfettoMetrics: ...
    def run_and_analyze(self, config: PerfettoConfig, local_trace_path: Path) -> PerfettoMetrics: ...
```

#### `lab/cooldown_gate.py`
```python
class CooldownConfig(BaseModel):
    target_batt_c: float = 36.5
    target_skin_c: float = 36.0
    max_wait_s: float = 600.0
    poll_interval_s: float = 5.0
    stable_window_samples: int = 3

class CooldownResult(BaseModel):
    passed: bool
    waited_s: float
    final_batt_c: float
    final_skin_c: float
    timed_out: bool

class CooldownGate:
    def __init__(self, adb: AdbBridge, caps: DeviceCapabilities, config: CooldownConfig | None = None) -> None: ...
    def wait_until_cool(self, telemetry: TelemetryStream | None = None) -> CooldownResult: ...
```

#### `lab/safety.py`
```python
class SafetyThresholds(BaseModel):
    max_batt_c: float = 47.0
    max_skin_c: float = 48.0
    max_soc_c: float = 95.0
    min_batt_pct: int = 10
    max_consec_na: int = 10

class SafetyGuard:
    def __init__(self, adb: AdbBridge, caps: DeviceCapabilities, baseline: StockBaseline | None = None, thresholds: SafetyThresholds | None = None) -> None: ...
    def check_sample(self, sample: TelemetrySample) -> None: ...
    def scan_dmesg_gpu_faults(self, dmesg_text: str, since_marker: str | None = None) -> list[str]: ...
    def assert_no_gpu_faults(self, dmesg_text: str, since_marker: str | None = None) -> None: ...
    def emergency_restore(self, reason: str) -> None: ...
    def __enter__(self) -> "SafetyGuard": ...
    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None: ...
```

#### Builder B Modules (`konabess_audit.py`, `optimizer.py`, `validator.py`, `profile_compiler.py`, `cli.py`)
- `lab/konabess_audit.py`: `KonabessLevelResult`, `KonabessAuditReport`, `KonabessAuditor(adb, caps, telemetry_cls, perfetto_runner, safety, cooldown)` with `run_audit(target_package: str, step_duration_s: float = 20.0, warmup_s: float = 5.0) -> KonabessAuditReport`.
- `lab/optimizer.py`: `TrialResult`, `OptimizationConfig`, `MultiObjectiveOptimizer(adb, caps, baseline, safety, cooldown, telemetry_cls, perfetto_runner)` with `compute_perf_score(...)`, `evaluate_trial(...)`, `optimize(n_trials: int = 30) -> list[TrialResult]`.
- `lab/validator.py`: `SoakValidationConfig`, `SoakValidationResult`, `SoakValidator(...)` with `validate_candidate(params, config) -> SoakValidationResult` and `evaluate_soak_metrics(frame_timestamps_s, frame_times_ms, telemetry_samples, target_temp_c) -> SoakValidationResult`.
- `lab/profile_compiler.py`: `ProfileCompiler` with `compile(caps, baseline, trials, konabess_audit=None, soak_results=None, game_packages=None) -> dict[str, Any]` and `write_profiles(profiles_dict, output_path: Path) -> None`.
- `lab/cli.py`: `typer` CLI with subcommands `preflight`, `discover`, `konabess-audit`, `optimize`, `soak`, `compile-profiles`.

---

## 5. Exact Perfetto `.pbtxt` Config & SQL Queries

### 5.1 `.pbtxt` Template (`PerfettoRunner.render_pbtxt`)

```protobuf
buffers: {
  size_kb: 65536
  fill_policy: RING_BUFFER
}
data_sources: {
  config {
    name: "android.surfaceflinger.frametimeline"
  }
}
data_sources: {
  config {
    name: "linux.ftrace"
    ftrace_config {
      ftrace_events: "power/cpu_frequency"
      ftrace_events: "power/gpu_frequency"
      ftrace_events: "kgsl/kgsl_pwrlevel"
      ftrace_events: "thermal/thermal_temperature"
      buffer_size_kb: 16384
      drain_period_ms: 250
    }
  }
}
duration_ms: 30000
write_into_file: true
file_write_period_ms: 2500
```

### 5.2 Exact PerfettoSQL Queries

**Query 1 — Trace Bounds (used to compute post-warmup cutoff `cutoff_ts = start_ts + int(warmup_s * 1e9)`):**
```sql
SELECT start_ts, end_ts FROM trace_bounds;
```

**Query 2 — SurfaceFlinger Frame Timeline (post-warmup, deduplicated by `(upid, display_frame_token)`):**
```sql
SELECT
  a.ts AS ts_ns,
  a.dur AS actual_dur_ns,
  e.dur AS expected_dur_ns,
  a.display_frame_token,
  a.surface_frame_token,
  a.present_type,
  a.jank_type,
  a.on_time_finish,
  p.name AS process_name,
  t.name AS thread_name
FROM actual_frame_timeline_slice a
LEFT JOIN expected_frame_timeline_slice e
  ON a.surface_frame_token = e.surface_frame_token
  AND a.upid = e.upid
LEFT JOIN process p
  ON a.upid = p.upid
LEFT JOIN thread t
  ON p.upid = t.upid AND t.is_main_thread = 1
WHERE a.ts >= :warmup_cutoff_ts
  AND (:target_package IS NULL OR p.name = :target_package)
ORDER BY a.ts ASC;
```
*(Note: When substituting parameters cleanly for `TraceProcessor.query(sql)`, bind or sanitize `:warmup_cutoff_ts` as integer and `:target_package` as escaped SQL literal or `IS NULL` branch.)*

**Query 3 — CPU Frequency Counter Events:**
```sql
SELECT
  c.ts AS ts_ns,
  c.value AS freq_khz,
  ct.cpu AS cpu_id
FROM counter c
JOIN cpu_counter_track ct ON c.track_id = ct.id
WHERE ct.name = 'cpufreq'
  AND c.ts >= :warmup_cutoff_ts
ORDER BY ct.cpu ASC, c.ts ASC;
```

**Query 4 — GPU Frequency & KGSL Powerlevel Counter Events:**
```sql
SELECT
  c.ts AS ts_ns,
  c.value AS raw_value,
  t.name AS track_name
FROM counter c
JOIN counter_track t ON c.track_id = t.id
WHERE t.name IN ('gpufreq', 'kgsl_pwrlevel')
  AND c.ts >= :warmup_cutoff_ts
ORDER BY t.name ASC, c.ts ASC;
```

**Query 5 — Thermal Temperature Counter Events:**
```sql
SELECT
  c.ts AS ts_ns,
  c.value AS temp_raw,
  t.name AS track_name
FROM counter c
JOIN counter_track t ON c.track_id = t.id
WHERE t.name LIKE 'thermal%'
  AND c.ts >= :warmup_cutoff_ts
ORDER BY t.name ASC, c.ts ASC;
```

### 5.3 Warmup Filtering, Zero-Frame Guard, & Exact Metric Formulas

1. **Warmup Filtering:** `warmup_cutoff_ts = trace_start_ts + int(config.warmup_s * 1_000_000_000)`. All slices/counters with `ts_ns < warmup_cutoff_ts` are discarded.
2. **Deduplication & Valid Frames:** Filter out dropped/unspecified frames (`present_type == 'Dropped Frame'` if present, or retain presented frames). Deduplicate multi-layer surfaces by `(process_name, display_frame_token)` keeping earliest `ts_ns` and `MAX(actual_dur_ns)`.
3. **Zero-Frame Guard (`frame_count == 0`):**
   If zero valid frames remain after warmup filtering, return:
   `PerfettoMetrics(frame_count=0, avg_fps=0.0, low_1pct_fps=0.0, low_0_1pct_fps=0.0, p99_frame_ms=0.0, jank_ratio_pct=0.0, frametime_cv=0.0, invalid_reason="NO_FRAMES_CAPTURED")`. Never raise `ZeroDivisionError`.
4. **Frame Times (`frame_times_ms`):**
   Let sorted presentation timestamps be $p_i = (\text{ts\_ns}_i + \text{actual\_dur\_ns}_i)$.
   For $N \ge 2$, consecutive frame intervals are:
   $$\Delta_i = \max\left(1.0,\; \frac{p_i - p_{i-1}}{10^6}\right) \text{ ms}, \quad i = 1 \dots N-1$$
   (For $N = 1$, $\Delta_0 = \max(1.0, \text{actual\_dur\_ns}_0 / 10^6)$).
5. **Exact Formulas:**
   - `avg_fps`: $\frac{1000.0}{\text{mean}(\Delta)}$
   - `low_1pct_fps`: Let $\Delta_{\text{desc}}$ be $\Delta$ sorted descending; $k_{1\%} = \max(1, \lceil 0.01 \cdot |\Delta| \rceil)$; $\text{low\_1pct\_fps} = \frac{1000.0}{\text{mean}(\Delta_{\text{desc}}[0 : k_{1\%}])}$
   - `low_0_1pct_fps`: $k_{0.1\%} = \max(1, \lceil 0.001 \cdot |\Delta| \rceil)$; $\text{low\_0\_1pct\_fps} = \frac{1000.0}{\text{mean}(\Delta_{\text{desc}}[0 : k_{0.1\%}])}$
   - `p99_frame_ms`: Nearest-rank 99th percentile of $\Delta_{\text{asc}}$: $\Delta_{\text{asc}}[\min(|\Delta|-1, \max(0, \lceil 0.99 \cdot |\Delta| \rceil - 1))]$
   - `jank_ratio_pct`: $100.0 \times \frac{\text{count}(\text{jank\_type} \notin \{\text{None}, "", \text{"None"}\} \text{ or } \text{on\_time\_finish} == 0)}{N}$
   - `frametime_cv`: $\frac{\text{pstdev}(\Delta)}{\text{mean}(\Delta)}$ (`0.0` if $|\Delta| < 2$ or mean is `0`)
   - **CPU/GPU Frequency Distributions:** For each track (`policy0/2/5/7` mapped via `affected_cpus` and `gpufreq`), compute residence duration `dt_i = next_ts_ns - ts_ns` (capped at `trace_end_ts`), convert to integer MHz (`freq_khz // 1000` for CPU; `raw_hz // 1_000_000` if `raw_hz > 10_000` else `int(raw_hz)` for GPU), and normalize each MHz bucket to fraction in `[0.0, 1.0]` summing to `1.0`.
   - **`throttle_onset_s`:** Using 1-second buckets of `cpu_id == 7` (Prime X4) or `gpufreq` post-warmup: compute initial baseline `f_init = mean(first 5s)`. `throttle_onset_s` is the first timestamp offset `(t - warmup_cutoff_ts) / 1e9` where a 5-second rolling mean drops $\le 0.85 \times f_{\text{init}}$ and stays $\le 0.85 \times f_{\text{init}}$ for at least 5 consecutive seconds; otherwise `None`.

---

## 6. Exact Optuna Multi-Objective Math, Tier-2 Soak Criteria, & 4-Stage Compiler

### 6.1 Multi-Objective Formulation (Optuna NSGA-II / MOTPE)

Optuna study directions: `["maximize", "minimize", "minimize"]` optimizing:
1. `PerfScore_obj` (maximize)
2. `Power_obj` (minimize, Watts)
3. `dT_batt_dt_obj` (minimize, °C/min)

**Raw `PerfScore` Formula:**
Given `fps_target` (default `60.0`):
$$\text{AvgFPS\_norm} = \min\left(\frac{\text{avg\_fps}}{\text{fps\_target}},\; 1.05\right)$$
$$\text{Low1pct\_norm} = \min\left(\frac{\text{low\_1pct\_fps}}{\text{fps\_target}},\; 1.05\right)$$
$$\text{Low0\_1pct\_norm} = \min\left(\frac{\text{low\_0\_1pct\_fps}}{\text{fps\_target}},\; 1.05\right)$$
$$\text{PerfScore} = 0.45 \cdot \text{AvgFPS\_norm} + 0.35 \cdot \text{Low1pct\_norm} + 0.20 \cdot \text{Low0\_1pct\_norm}$$

**Exact Penalty Rules:**
1. **Invalid / Safety-Aborted Trial (`invalid_reason is not None` or `aborted_by_safety is True`):**
   - `PerfScore_obj = 0.0`
   - `Power_obj = 99.0`
   - `dT_batt_dt_obj = 99.0`
2. **Thermal Daemon Override (`daemon_override_pct > 5.0`):**
   Let $\Delta_{\text{ovr}} = \text{daemon\_override\_pct} - 5.0$:
   - `PerfScore_obj *= max(0.1, 1.0 - Δ_ovr / 50.0)`
   - `Power_obj += 0.25 * Δ_ovr`
   - `dT_batt_dt_obj += 0.15 * Δ_ovr`
3. **Peak Battery Temperature Breach (`t_batt_peak_c > target_temp_c`):**
   Let $\Delta_T = \text{t\_batt\_peak\_c} - \text{target\_temp\_c}$:
   - `PerfScore_obj *= max(0.2, 1.0 - 0.15 * Δ_T)`
   - `Power_obj += 1.0 * Δ_T`
   - `dT_batt_dt_obj += 2.0 * Δ_T`

### 6.2 Tier-2 Soak Validation Criteria (`lab/validator.py`)

Default soak duration: `900s` (15 minutes, configurable via `SoakValidationConfig.duration_s`; warmup `30s`).
A candidate PASSES Tier-2 Soak (`passed == True`) if and only if ALL 5 conditions hold:
1. `invalid_reason is None` and `aborted_by_safety is False`
2. `daemon_override_pct <= 5.0`
3. `t_batt_peak_c <= config.max_batt_c` (`45.0` °C for Auto/Sustained; `41.5` °C for Cool)
4. **`throttle_drop_pct <= 8.0`:**
   Compare early window (first 180s post-warmup) vs late window (last 180s):
   $$\text{throttle\_drop\_pct} = \max\left(0.0,\; 100.0 \times \frac{\text{avg\_fps\_early} - \text{avg\_fps\_late}}{\text{avg\_fps\_early}}\right)$$
5. **`tail_dT_dt <= 0.15` °C/min:**
   Linear regression slope (or endpoint delta over window when 2+ points) of `t_batt_c` over the **last 3 minutes (180 seconds)** of the soak in `°C/min`.

### 6.3 4-Stage Profile Compiler Selection Algorithm (`lab/profile_compiler.py`)

Inputs: valid `trials: list[TrialResult]`, `caps: DeviceCapabilities`, `baseline: StockBaseline`, optional `konabess_audit: KonabessAuditReport`, optional `soak_results`, `game_packages: list[str]`.

1. **Safety Pre-Filtering:**
   - Exclude all trials where `invalid_reason is not None`, `aborted_by_safety is True`, or `daemon_override_pct > 5.0`.
   - If `konabess_audit` is present, build `unsafe_gpu_levels = {lvl.pwrlevel for lvl in konabess_audit.levels if lvl.stability_status != "STABLE" or lvl.bus_min_anomaly_warning}` and exclude trials whose `gpu_max_pwrlevel` or `gpu_min_pwrlevel` falls in `unsafe_gpu_levels`.
2. **Pareto Frontier Extraction:**
   - Extract non-dominated trials maximizing `perf_score`, minimizing `telemetry.avg_power_w`, and minimizing `telemetry.dt_batt_dt_c_per_min`.
   - Fallback if valid pool is empty: synthesize conservative hardware-safe stages from `caps` & `baseline`.
3. **4-Stage Selection for `modes.auto.stages`:**
   Let $P_{\text{burst}} = \max_{t \in \text{valid}} t.\text{perf\_score}$.
   - **`stage_0_burst` (`enter_temp_c: 0.0`, `recover_temp_c: 0.0`):** Trial in valid pool with maximum `perf_score` (tie-break: lowest `avg_power_w`).
   - **`stage_1_sweetspot` (`enter_temp_c: 41.0`, `recover_temp_c: 39.8`):** Pareto trial with `perf_score >= 0.92 * P_burst` maximizing `perf_score / max(avg_power_w, 0.5)` (fallback: highest `perf_score` under lowest power).
   - **`stage_2_sustained` (`enter_temp_c: 43.2`, `recover_temp_c: 42.0`):** Pareto trial with `dt_batt_dt_c_per_min <= 0.25` and `perf_score >= 0.80 * P_burst` maximizing `perf_score` (fallback: trial minimizing `dt_batt_dt_c_per_min` among `perf_score >= 0.75 * P_burst`).
   - **`stage_3_safety` (`enter_temp_c: 45.2`, `recover_temp_c: 43.5`):** Trial with lowest `avg_power_w` (tie-break: lowest `dt_batt_dt_c_per_min`) maintaining `perf_score >= 0.60 * P_burst` (fallback: lowest `avg_power_w` overall).
4. **Mode Compilation:**
   - `daily`: 100% unlocked min/max freqs from `caps`, `all_cores_online: 1` (forces `/sys/devices/system/cpu/cpu{0..7}/online = 1`), clean WALT/VM (`dfps_enable` left untouched; restored to `baseline` only on `uninstall.sh`).
   - `modes.tec_cooler`: 100% unlocked CPU/GPU + `emergency_batt_c: 46.5`, `recover_batt_c: 44.0`, `emergency_soc_c: 92.0`, `recover_soc_c: 84.0`, `emergency_fallback` = `stage_3_safety` caps.
   - `modes.cool`: `target_temp_c: 41.5`; `stage_1_cool` (`0.0 / 0.0`) from trials with `t_batt_peak_c <= 41.5` maximizing `perf_score`, and `stage_2_cool_cap` (`41.5 / 40.0`) from `stage_3_safety`.
   - `modes.stock`: `{"restore_baseline": true}`.

---

## 7. Exact Android `mksh`-Safe JSON Parsing & APatch WebUI Bridge Contract

### 7.1 Strict `mksh` Compatibility Rules (Enforced by `tests/test_shell_mksh_safety.py`)

All shell scripts under `module/k70p_runtime/` (`customize.sh`, `service.sh`, `action.sh`, `uninstall.sh`, `bin/runtime_guard.sh`) MUST obey:
1. Shebang: `#!/system/bin/sh`
2. **NO external runtime interpreters:** NO `jq`, NO `python`, NO `python3`, NO `perl`, NO `node`.
3. **NO heredocs:** `<<` (including `<<EOF`, `<<'EOF'`, `<<-EOF`, `<<<`) is STRICTLY FORBIDDEN (breaks on Android read-only `/` / missing tmpdir).
4. **NO unescaped pipe globs in parameter expansion:** `${var%%|*}`, `${var%|*}`, `${var#*|}`, `${var##*|}` are STRICTLY FORBIDDEN.
5. **NO Bashisms:**
   - NO `[[ ... ]]` (use `[ ... ]`)
   - NO `(( ... ))` (use `$(( ... ))` or `[ ... ]`)
   - NO arrays `arr=(...)` or `${arr[@]}`
   - NO `declare`, `typeset -A`, `function foo` (use `foo() { ... }`), `source` (use `.`), `echo -e` (use `printf`), `set -o pipefail`, or `&>`.
   - (`local var=...` IS permitted in Android `mksh`.)
6. **Mandatory `IFS='|'` Splitting Pattern:**
   ```sh
   old_ifs=$IFS
   IFS='|'
   set -f
   set -- $line
   IFS=$old_ifs
   set +f
   ```
   Every record emitted by `awk` MUST contain non-empty fields (sentinel `"none"` or `"0"` if empty) and MUST NOT end with a trailing `|`.

### 7.2 Deterministic Pretty-Printed JSON + Single-Quoted `awk` Parser

`runtime_guard.sh` parses `$MODDIR/data/profiles.json` on startup, on `SIGHUP` (`trap 'RELOAD=1' HUP`), and when `profiles.json` modification timestamp (`stat -c %Y` or `ls -l`) or `$MODDIR/data/.reload` changes.

Because `profiles.json` is strictly pretty-printed (`json.dumps(..., indent=2)` — one key-value per line, braces on own lines or after `"key": {`), a **single-quoted `awk` script** tracks the JSON object path stack by brace depth and emits clean pipe-delimited records without splitting timestamps on `:` (`index($0, ":")` splits ONLY at the first colon!).

**Exact Emitted Record Schema (`awk` → `while IFS= read -r line`):**
- `META|<schema_version>|<module_id>|<active_mode>`
- `GAME|<package_name>`
- `PATH|<key>|<value>`
- `BASE|<key>|<value>`
- `DAILY|<key>|<value>`
- `STAGE|<mode>|<stage_name>|<key>|<value>` (e.g. `STAGE|auto|stage_1_sweetspot|enter_temp_c|41.0`)
- `MODEVAL|<mode>|<key>|<value>` (e.g. `MODEVAL|tec_cooler|emergency_batt_c|46.5`, `MODEVAL|tec_cooler|p7_max|3302400`)
- `MODEFB|<mode>|<key>|<value>` (for `tec_cooler.emergency_fallback.*`)
- `GAMEOVR|<pkg>|<key>|<value>` (for `games.<pkg>.<key>`)

**Core Single-Quoted `awk` Path-Stack Logic (Reference Contract):**
```sh
parse_profiles() {
    awk '
    function trim(s) {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", s)
        return s
    }
    function unquote(s) {
        s = trim(s)
        sub(/^"/, "", s)
        sub(/"$/, "", s)
        return s
    }
    BEGIN { depth = 0; in_games_arr = 0 }
    {
        line = trim($0)
        if (line == "" || line == "{" || line == "}") {
            if (line == "}" && depth > 0) depth--
            next
        }
        if (line == "}," || line == "]") {
            if (line == "},") { if (depth > 0) depth-- }
            if (line == "]") in_games_arr = 0
            next
        }
        if (line == "],") { in_games_arr = 0; next }

        if (in_games_arr == 1) {
            sub(/,$/, "", line)
            pkg = unquote(line)
            if (pkg != "") printf "GAME|%s\n", pkg
            next
        }

        colon = index(line, ":")
        if (colon == 0) next
        key = unquote(substr(line, 1, colon - 1))
        val = trim(substr(line, colon + 1))

        if (val == "{") {
            depth++
            stack[depth] = key
            next
        }
        if (val == "[") {
            if (depth == 0 && key == "game_packages") in_games_arr = 1
            next
        }

        sub(/,$/, "", val)
        val = unquote(val)
        if (val == "") val = "none"

        if (depth == 0) {
            if (key == "schema_version") schema_v = val
            else if (key == "module_id") mod_id = val
            else if (key == "active_mode") act_mode = val
        } else if (depth == 1 && stack[1] == "sysfs_paths") {
            printf "PATH|%s|%s\n", key, val
        } else if (depth == 1 && stack[1] == "baseline") {
            printf "BASE|%s|%s\n", key, val
        } else if (depth == 1 && stack[1] == "daily") {
            printf "DAILY|%s|%s\n", key, val
        } else if (depth == 2 && stack[1] == "modes") {
            printf "MODEVAL|%s|%s|%s\n", stack[2], key, val
        } else if (depth == 3 && stack[1] == "modes" && stack[3] == "emergency_fallback") {
            printf "MODEFB|%s|%s|%s\n", stack[2], key, val
        } else if (depth == 4 && stack[1] == "modes" && stack[3] == "stages") {
            printf "STAGE|%s|%s|%s|%s\n", stack[2], stack[4], key, val
        } else if (depth == 2 && stack[1] == "games") {
            printf "GAMEOVR|%s|%s|%s\n", stack[2], key, val
        }
    }
    END {
        if (schema_v == "") schema_v = "1.0.0"
        if (mod_id == "") mod_id = "k70p_runtime"
        if (act_mode == "") act_mode = "auto"
        printf "META|%s|%s|%s\n", schema_v, mod_id, act_mode
    }' "$PROFILES_FILE"
}
```
*(Notice: if `schema_version`, `module_id`, `active_mode` appear in any order at depth 0, emitting each as `META_FIELD|<key>|<val>` or emitting `META` in `END {}` guarantees order-independence! Using `END { printf "META|%s|%s|%s\n", ... }` or `TOP|<key>|<val>` is even safer against reordered top-level keys.)*

### 7.3 Atomic State & Config Writes Inside `$MODDIR/data/`

Every write to `$MODDIR/data/runtime_state.json` or `$MODDIR/data/profiles.json` MUST be atomic:
```sh
tmp_file="$MODDIR/data/runtime_state.json.tmp.$$"
printf '{\n  "schema_version": "1.0.0",\n ... \n}\n' > "$tmp_file" && \
    chmod 644 "$tmp_file" && \
    mv -f "$tmp_file" "$MODDIR/data/runtime_state.json"
```
Never truncate `runtime_state.json` or `profiles.json` directly in place with `>`.

### 7.4 Module Lifecycle Scripts (`module/k70p_runtime/`)
- `module.prop`: `id=k70p_runtime`, `name=K70P Precision Runtime`, `version=v1.0.0`, `versionCode=100`, `author=k70p-precision-lab`, `description=...`
- `customize.sh`: sets permissions (`0755` on `bin/runtime_guard.sh`, `service.sh`, `action.sh`, `uninstall.sh`; `0644` on `data/profiles.json` and `webroot/*`).
- `service.sh`: waits for `sys.boot_completed=1`, ensures single instance (checks PID file `$MODDIR/data/guard.pid`), launches `nohup sh "$MODDIR/bin/runtime_guard.sh" >/dev/null 2>&1 &`.
- `action.sh`: supports CLI/tap mode cycling (`auto -> tec_cooler -> cool -> stock -> auto`) or explicit mode setting (`sh "$MODDIR/action.sh" set-mode <mode>`), updates `$MODDIR/data/profiles.json` atomically, touches `$MODDIR/data/.reload` and sends `kill -HUP` to the `guard.pid` daemon.
- `uninstall.sh`: kills `guard.pid`, removes `/data/adb/modules/k70p_runtime` state artifacts cleanly (note: reboot restores kernel defaults, or restores baseline if `runtime_state` active).

### 7.5 APatch WebUI Bridge Contract (`module/k70p_runtime/webroot/app.js`)

APatch / KernelSU WebUI exposes `window.ksu.exec(cmd, optionsJson, callbackName)` with **exact 3-argument semantics**:
1. **Unique Callback & Cleanup:**
   ```javascript
   function ksuExec(cmd, opts = {}, timeoutMs = 8000) {
     return new Promise((resolve, reject) => {
       if (!window.ksu || typeof window.ksu.exec !== 'function') {
         reject(new Error('KSU/APatch WebUI bridge unavailable'));
         return;
       }
       const cbName = '__k70p_cb_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8);
       let settled = false;
       const timer = setTimeout(() => {
         if (settled) return;
         settled = true;
         delete window[cbName];
         reject(new Error('ksu.exec timeout after ' + timeoutMs + 'ms'));
       }, timeoutMs);

       window[cbName] = function (errno, stdout, stderr) {
         if (settled) return;
         settled = true;
         clearTimeout(timer);
         delete window[cbName];
         if (Number(errno) === 0) {
           resolve({ errno: 0, stdout: String(stdout || ''), stderr: String(stderr || '') });
         } else {
           reject(new Error(String(stderr || 'Command failed with errno ' + errno)));
         }
       };

       try {
         window.ksu.exec(cmd, JSON.stringify(opts), cbName);
       } catch (err) {
         if (!settled) {
           settled = true;
           clearTimeout(timer);
           delete window[cbName];
           reject(err);
         }
       }
     });
   }
   ```
2. **Forbidden Patterns & Mandatory Shell Invocation:**
   - **NEVER** use `.join('; ')` to build commands.
   - **ALWAYS** invoke module scripts with `sh "$MODDIR/..."`.
   - **ALWAYS** `exit 0` immediately on the first matching module directory (`k70p_runtime` ID parity everywhere):
     ```javascript
     function buildModuleCmd(scriptRelPath, args = '') {
       const suffix = args ? ' ' + args : '';
       return [
         'for d in /data/adb/modules/k70p_runtime /data/adb/ap/modules/k70p_runtime',
         'do',
         '  if [ -d "$d" ]; then',
         '    sh "$d/' + scriptRelPath + '"' + suffix,
         '    exit 0',
         '  fi',
         'done',
         'exit 1'
       ].join('\n');
     }
     ```
     And for reading `data/runtime_state.json` or `data/profiles.json` safely without `.join('; ')`:
     ```javascript
     function buildReadDataCmd(relPath) {
       return [
         'for d in /data/adb/modules/k70p_runtime /data/adb/ap/modules/k70p_runtime',
         'do',
         '  if [ -f "$d/' + relPath + '" ]; then',
         '    cat "$d/' + relPath + '"',
         '    exit 0',
         '  fi',
         'done',
         'exit 1'
       ].join('\n');
     }
     ```
3. **UI Controls (`index.html`, `app.js`, `style.css`):**
   - Polls `data/runtime_state.json` every `2000ms` + loads `data/profiles.json`.
   - Displays live `active_mode`, `active_stage`, `foreground_pkg`, `is_game`, `screen_on`, `t_batt_c`, `t_skin_c`, `t_soc_c`, `daemon_pid`, `last_error`.
   - Mode switcher buttons (`auto`, `tec_cooler`, `cool`, `stock`) invoking `sh "$d/action.sh" set-mode <mode>` + game package manager toggling `game_packages` atomically.
   - Exports mockable/pure helpers (`ksuExec`, `buildModuleCmd`, `buildReadDataCmd`, `setMode`, `fetchRuntimeState`, `fetchProfiles`) under UMD/CommonJS check (`if (typeof module !== 'undefined' && module.exports) module.exports = ...`) so `node tests/test_webui_bridge.js` tests the actual `app.js` bridge directly in Node without browser DOM dependencies.

---

## 8. Verification Commands (Stage 3 Gate)

```bash
pytest -q
node tests/test_webui_bridge.js
```
All 5 test suites MUST pass offline with zero network calls and zero unmocked ADB device requirements.
