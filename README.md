# K70P Precision Tuning Lab & Lean APatch Runtime

Automated, safety-gated CPU/GPU/WALT/uclamp multi-objective tuning lab and ultra-lean `mksh` APatch runtime daemon for **Redmi K70 Pro (`23117RK66C`) / Qualcomm Snapdragon 8 Gen 3 (`SM8650`) / HyperOS 3.0 / Android 16 (SDK 36) / Linux 6.1 GKI**.

---

## Architecture Overview

1. **Host Measurement & Tuning Lab (`lab/`)**
   - **Preflight & Discovery (`preflight.py`, `discovery.py`):** Verifies root (`uid=0`), conflicting Magisk/APatch modules (`uperf`, `scene_*`, `Tweaks`, `k70p_autotuner`), discharging battery (`> 40%`), thermal zones (`battery`, `skin`, `soc`), SM8650 4 CPU policies (`policy0/2/5/7`), KGSL GPU powerlevels, and current/voltage power calibration.
   - **Persistent 2 Hz Telemetry (`telemetry_stream.py`):** Single persistent `adb shell su -c` CSV stream (no per-tick `adb` forks), strict `NA` sentinel handling, and `daemon_override_pct` detection.
   - **Perfetto Frame & Frequency Tracing (`perfetto_runner.py`):** SurfaceFlinger FrameTimeline (`avg_fps`, `1% Low`, `0.1% Low`, `p99_frame_ms`, `jank_ratio_pct`, `frametime_cv`) + ftrace CPU/GPU frequency residence and throttle onset.
   - **Konabess GPU V/F Auditor (`konabess_audit.py`):** Locks each KGSL `pwrlevel` individually (`min == max == level`), anchors `/dev/kmsg` markers, scans delta `dmesg` for KGSL/Adreno/GMU faults (`UNSTABLE_UNDERVOLT` + forced baseline restore), detects `bus_min` pinning anomalies, and identifies V/F efficiency knees.
   - **Optuna Multi-Objective Optimizer (`optimizer.py`):** NSGA-II / MOTPE optimizing `PerfScore`, `Power (W)`, and `dT_batt/dt` backed by SQLite (`runs/*.db`) with `--resume` support.
   - **Tier-2 Soak Validator (`validator.py`):** Validates Top-3 Pareto candidates + Stock Baseline over 15-minute sustained runs (`throttle_drop_pct <= 8%`, `tail_dT_dt <= 0.15 C/min`, `daemon_override_pct <= 5%`).
   - **Profile Compiler & Packager (`profile_compiler.py`):** Compiles deterministic 4-stage `profiles.json`, generates interactive HTML reports (Plotly with offline HTML fallback), pushes soft reloads, and packages flashable APatch `.zip` archives.

2. **Lean APatch Runtime Module (`module/k70p_runtime/`)**
   - Pure Android `mksh` + single-quoted `awk` JSON parser (`bin/runtime_guard.sh`), zero `jq`/`python` dependencies, zero heredocs, zero idle wake churn on screen-off.
   - 4 runtime modes: **Auto Dynamic** (4-stage hysteresis: `41.0/39.8`, `43.2/42.0`, `45.2/43.5`), **TEC Cooler 100%** (emergency fallback at `46.5/44.0 C` battery or `92.0/84.0 C` SoC), **Cool** (`<= 41.5 C`), and **Stock**.
   - Interactive dark APatch/KernelSU WebUI (`webroot/`).

---

## Important: USB-Unplugged Wi-Fi ADB Requirement

Power calibration and Optuna power measurements read `/sys/class/power_supply/battery/current_now` and `voltage_now`. **If USB is plugged in, USB charging/VBUS distorts battery current readings.**

1. Connect USB briefly and enable Wi-Fi ADB:
   ```bash
   adb tcpip 5555
   adb shell ip -4 route get 1.1.1.1
   adb connect <PHONE_IP>:5555
   ```
2. **Unplug the USB cable** before running `lab doctor`, `lab baseline`, `lab konabess-audit`, `lab express`, or `lab soak`. `PreflightChecker` blocks runs unless `battery/status == "Discharging"` and capacity `> 40%`.

---

## Installation

```bash
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -e ".[all]"
```

Optional host tools:
- `adb` (Android Platform Tools) in `PATH`
- `perfetto>=0.11` and `plotly>=5.20` (installed via `.[all]` or `requirements.txt`; lazy-imported at runtime so offline unit tests work without them)

---

## CLI Workflow (`lab`)

```bash
# 1. Verify Wi-Fi ADB, root, battery discharging, no conflicting modules, & hardware discovery
lab doctor --serial 192.168.1.50:5555

# 2. Capture capabilities.json and immutable stock_baseline.json
lab baseline --serial 192.168.1.50:5555 --target-package com.miHoYo.GenshinImpact

# 3. Audit Konabess GPU V/F table (detects GPU faults, V/F knees, bus_min anomalies)
lab konabess-audit --serial 192.168.1.50:5555 --step-duration 45

# 4. Run Optuna NSGA-II multi-objective tuning (supports --resume on SQLite)
lab express --serial 192.168.1.50:5555 --trials 30 --sampler nsga2 --resume

# 5. Validate Top-3 Pareto candidates + Stock Baseline under 15-min Tier-2 soak
lab soak --serial 192.168.1.50:5555 --duration 900

# 6. Compile 4-stage profiles.json & interactive HTML report
lab compile --output module/k70p_runtime/data/profiles.json --html-report runs/report.html

# 7. Deploy profiles.json to device and trigger SIGHUP soft reload (no reboot)
lab deploy --serial 192.168.1.50:5555

# 8. Package flashable APatch module ZIP (module.prop at root, Unix LF .sh, 0755)
lab pack-module --output dist/k70p_runtime.zip

# Emergency rollback to stock_baseline.json at any time
lab rollback --serial 192.168.1.50:5555
```

---

## APatch Module & WebUI

1. Build the module archive with `lab pack-module --output dist/k70p_runtime.zip`.
2. Flash `dist/k70p_runtime.zip` in **APatch Manager** (or KernelSU) and reboot once.
3. Open the module **WebUI** inside APatch Manager to:
   - Switch modes (`Auto Dynamic`, `TEC Cooler 100%`, `Cool`, `Stock`).
   - Monitor live foreground package, active stage, `T_batt`, `T_skin`, `T_soc`, and daemon PID.
   - Add/remove per-game packages or trigger **Emergency Stock Reset**.
4. You can also control the daemon via `action.sh`:
   ```sh
   sh /data/adb/modules/k70p_runtime/action.sh set-mode auto
   sh /data/adb/modules/k70p_runtime/action.sh add-game com.miHoYo.GenshinImpact
   sh /data/adb/modules/k70p_runtime/action.sh reset-stock
   ```

---

## Safety Architecture

- **Baseline Snapshots & `try/finally` Restoration:** Every Konabess step, Optuna trial, and soak run restores `stock_baseline.json` (and GPU `min_pwrlevel`/`max_pwrlevel`) inside `try/finally`, including on `SafetyAbortError` and `KeyboardInterrupt`.
- **Kernel `dmesg` GPU Fault Gate:** Anchors `/dev/kmsg` markers and scans delta `dmesg` for `kgsl.*fault`, `page fault`, `gpu hang`, `snapshot`, `recovery`, `fence timeout`, `adreno.*err`, and `gmu.*err`.
- **Hard Thermal & Sensor-Loss Aborts:** `SafetyGuard` aborts immediately if `T_batt >= 47.0 C`, `T_skin >= 48.0 C`, `T_soc >= 95.0 C`, `batt_pct < 10%`, or 10 consecutive `NA` readings occur.
- **No Destructive System Hacks:** Never runs `chmod 444`, `mount --bind`, or kills `mi_thermald`; thermal daemon overrides are measured quantitatively via `daemon_override_pct` and penalized in Optuna.

---

## Offline Verification Suite

```bash
pytest -q
node tests/test_webui_bridge.js
```
