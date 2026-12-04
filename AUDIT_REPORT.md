# K70P Precision Tuning Lab & Lean APatch Runtime — Red-Team Audit Report

**Audit Target:** `d:\project\k70p-precision-lab`  
**Target Hardware & OS:** Redmi K70 Pro (`23117RK66C`) · SM8650 · HyperOS 3.0 · Android 16 (SDK 36) · Linux 6.1 GKI · APatch (`k70p_runtime`)  
**Auditor Role:** Independent Red-Team Auditor (Android Kernel & Reliability Engineer)  
**Final Verdict:** **PASS** (0 Critical, 0 High, 0 Medium open issues)

---

## 1. Executive Summary

An end-to-end red-team security, reliability, and specification audit was conducted against `ARCHITECTURE.md` across all host Python modules (`lab/`), on-device APatch shell/WebUI runtime files (`module/k70p_runtime/`), packaging/CLI entrypoints, and all 5 automated test suites (`tests/`).

During the initial audit pass, **5 High**, **2 Medium**, and **1 Low** issues were identified and routed to the owning builders (`@builder-core`, `@builder-opt`, `@builder-module`) for remediation without cross-editing files. All findings were resolved by the owning builders and independently re-verified after the final edits.

---

## 2. Findings & Remediation Verification

| ID | Severity | Owner | Component & Location | Root Cause | Fix & Post-Fix Verification | Status |
|---|---|---|---|---|---|---|
| **AUD-01** | **HIGH** | `@builder-core` & `@builder-opt` | `lab/perfetto_runner.py` (`extract_frame_series`), `lab/validator.py` (`validate_candidate`, L431–460) | `SoakValidator.validate_candidate()` synthesized constant flat frame durations (`1000.0 / metrics.avg_fps`), forcing `avg_fps_early == avg_fps_late` and `throttle_drop_pct == 0.0%` on every real soak run. | Added `PerfettoRunner.extract_frame_series(trace_path, config)` reusing `_query_frames()` and `_filter_and_dedup_frames()` to extract real post-warmup `(timestamps_s, frame_times_ms)`; updated `SoakValidator.validate_candidate()` to use it when `trace_path.exists()`. Verified by `test_perfetto_extract_frame_series` and `test_soak_validate_candidate_extracts_real_throttle_drop_and_html_escapes` (detects >8% FPS drop). | **FIXED & VERIFIED** |
| **AUD-02** | **HIGH** | `@builder-core` & `@builder-opt` | `lab/safety.py` (`SafetyGuard.reset_state`), `lab/konabess_audit.py` (L334–543), `lab/optimizer.py` (L301–391), `lab/validator.py` (L410–495) | None of `KonabessAuditor.run_audit`, `MultiObjectiveOptimizer.evaluate_trial`, or `SoakValidator.validate_candidate` started `SafetyGuard.start_watchdog()` during blocking `PerfettoRunner.run_and_analyze()` calls (up to 900s in soak), delaying thermal/heartbeat aborts until Perfetto exited. `SafetyGuard` also lacked `reset_state()` for multi-step reuse, and `konabess_audit.py` called `get_dmesg_tail()` unguarded inside `except` handlers. | Added `SafetyGuard.reset_state()` and refreshed `_last_heartbeat_mono`/`_last_seen_ts_ms` in `start_watchdog()`. Wired `reset_state()`, `start_watchdog(stream=telemetry, on_abort=cleanup_processes)`, `stop_watchdog()` in `finally`, and `raise_if_aborted()` across `konabess_audit.py`, `optimizer.py`, and `validator.py`. Guarded `get_dmesg_tail()` in `konabess_audit.py` and ensured `emergency_restore()` runs on `except Exception`. Verified by `test_safety_reset_state_across_sequential_watchdogs` and `test_konabess_watchdog_abort_and_dmesg_drop_resilience`. | **FIXED & VERIFIED** |
| **AUD-03** | **HIGH** | `@builder-opt` | `lab/cli.py` (L503–637: `preflight`, `discover`, `optimize`, `compile-profiles`) | Hidden Typer alias commands invoked `@app.command` functions directly, passing `typer.Option(...)` `OptionInfo` objects for omitted parameters and crashing with `TypeError: "'bool' object is not callable"`. | Extracted plain-Python helper functions (`_run_doctor`, `_run_express`, `_run_compile`) shared by primary commands and aliases. Verified `compile-profiles` via `CliRunner` (`exit_code == 0`, `exception is None`). | **FIXED & VERIFIED** |
| **AUD-04** | **MEDIUM** | `@builder-module` | `module/k70p_runtime/bin/runtime_guard.sh` (`parse_profiles`, `load_profiles`, `apply_profile_prefix`) | `load_profiles()` spawned ~400+ `tr` subshells via `$(sanitize_ident ...)` on every reload, did not clear stale `CFG_GAMEOVR_*` vars on reload, and ignored `games.<pkg>.uclamp_top_min`. | Moved key sanitization into `parse_profiles()` `awk` (`san()`), added subshell-free `sanitize_pkg_ident`, tracked and `unset` `LOADED_CFG_VARS` on reload, and applied `CFG_GAMEOVR_${pg}_uclamp_top_min` safely. Verified in `sh` + `awk` (`--reset-stock` + `action.sh reset-stock` completed cleanly in ~3s). | **FIXED & VERIFIED** |
| **AUD-05** | **MEDIUM** | `@builder-module` | `module/k70p_runtime/action.sh` (`reset-stock`, L317–324) | `reset-stock` called `runtime_guard.sh --reset-stock` before `update_active_mode "stock"`, leaving a brief race window with a running daemon. | Reordered `reset-stock` to call `update_active_mode "stock"` and `signal_reload` before `sh "$GUARD_SCRIPT" --reset-stock`. Verified in `sh` end-to-end. | **FIXED & VERIFIED** |
| **AUD-06** | **LOW** | `@builder-opt` | `lab/profile_compiler.py` (L637–641) | Offline fallback HTML report table interpolated `r['candidate']` and `r['passed']` without HTML escaping. | Wrapped values in `html.escape()` (`import html as html_lib`). Verified by `test_soak_validate_candidate_extracts_real_throttle_drop_and_html_escapes`. | **FIXED & VERIFIED** |

---

## 3. Mandatory Red-Team Audit Checklist Results

### 3.1 Android `mksh` & Shell Safety
Inspected all `.sh` files under `module/k70p_runtime/` (`customize.sh`, `service.sh`, `action.sh`, `uninstall.sh`, `bin/runtime_guard.sh`), JS shell command builders in `module/k70p_runtime/webroot/app.js`, and remote shell strings in `lab/adb_bridge.py`, `lab/preflight.py`, `lab/discovery.py`, `lab/telemetry_stream.py`, `lab/safety.py`, and `lab/profile_compiler.py`:
- **0 unescaped pipe globs** (`${...%%|*}`, `${...%|*}`, `${...#*|}`, `${...##*|}`): PASS
- **0 heredocs** (`<<`, `<<-`, `<<<`): PASS
- **0 Bashisms** (`[[`, `((`, arrays, `{a,b}`, `function `, `source `, `echo -e`, `set -o pipefail`, `&>`): PASS
- **0 CRLF (`\r`) bytes** in any `.sh` file or `module.prop`: PASS
- **0 forbidden thermal hacks** (`chmod 444`, `mount --bind`, stopping/disabling `mi_thermald`): PASS
- **`runtime_guard.sh` `awk` JSON Parser & `action.sh` Functional Check (executed under POSIX `sh` + `awk`):**
  - Against repo `module/k70p_runtime/data/profiles.json`: exited `0`, emitted **196** records (`META|`: 1, `GAME|`: 3, `PATH|`: 34, `BASE|`: 19, `DAILY|`: 20, `STAGE|`: 84, `MODEVAL|`: 18, `MODEFB|`: 12, `GAMEOVR|`: 5).
  - Against `ProfileCompiler`-compiled `profiles.json`: exited `0`, emitted **209** records (`META|`: 1, `GAME|`: 3, `PATH|`: 34, `BASE|`: 19, `DAILY|`: 20, `STAGE|`: 84, `MODEVAL|`: 18, `MODEFB|`: 12, `GAMEOVR|`: 18).
  - `eval_auto_stage`, `eval_tec_stage`, and `eval_cool_stage` hysteresis transitions verified in `sh`: all transitions (`41.0/39.8`, `43.2/42.0`, `45.2/43.5`, TEC `46.5/44.0` & `92.0/84.0`, Cool `41.5/40.0`) returned exact expected stage names.
  - `action.sh` `set-mode tec_cooler`, `add-game com.test.mygame`, `remove-game com.HoYoverse.Nap`, and `reset-stock` all exited `0` with atomic `.tmp.$$` + `mv -f` writes and valid resulting JSON.

### 3.2 APatch WebUI Bridge (`module/k70p_runtime/webroot/app.js` & `index.html`)
- Exact 3-argument `ksuBridge.exec(cmd, JSON.stringify(opts), cbName)` call verified: PASS
- Guaranteed `delete globalScope[cbName]` on success, non-zero `errno`, synchronous throw, AND timeout: PASS
- 0 `.join('; ')`, 0 `do;`, 0 `then;`, always uses `sh "$d/..."` and immediate `exit 0` on first matching directory: PASS
- `k70p_runtime` module ID parity 100% across `module.prop`, `customize.sh`, `webroot/app.js`, `data/profiles.json`, `lab/profile_compiler.py`, and `lab/cli.py`: PASS

### 3.3 Measurement Accuracy, Safety & Packaging
- **`perfetto_runner.py`:** Verified `trace_bounds` + `actual_frame_timeline_slice` + `cpu_counter_track` + `counter_track` SQL queries, `frame_count == 0 -> NO_FRAMES_CAPTURED`, zero division-by-zero on empty `.pftrace` or missing package, warmup cutoff filtering, deduplication by `(process_name, display_frame_token)`, `throttle_onset_s` detection, and `extract_frame_series()` for soak validation.
- **`cooldown_gate.py`:** Verified rejection of `-999`, `0`, `<= 0`, `>= 80`, `NaN`, `inf` (`SensorReadError`) and immediate `SafetyAbortError` if `battery/status != "Discharging"`.
- **`safety.py` & `konabess_audit.py`:** Verified `try/finally` + signal/context rollback + real-time `start_watchdog()` across `konabess_audit.py`, `optimizer.py`, and `validator.py`, restoring `min_pwrlevel`, `max_pwrlevel`, CPU freqs, WALT, uclamp, `dfps_enable`, and Android `settings` from `stock_baseline.json` on crash/`Ctrl+C`/Wi-Fi drop/GPU fault (`kgsl.*fault|page fault|gpu hang|snapshot|recovery|fence timeout|adreno.*err|gmu.*err`).
- **`telemetry_stream.py`:** Verified single persistent `popen_su_stream` loop, concurrent `_stderr_thread` capture (not swallowed), 5s startup healthcheck, `NA` sentinel handling, and exact `daemon_override_pct` formula.
- **`lab pack-module` ZIP Verification:** Executed `python -m lab.cli pack-module --output <temp_zip>` and inspected via Python `zipfile`:
  - `module.prop` located at ZIP root (no `k70p_runtime/` wrapper directory).
  - All 10 module files present (`action.sh`, `bin/runtime_guard.sh`, `customize.sh`, `data/profiles.json`, `module.prop`, `service.sh`, `uninstall.sh`, `webroot/app.js`, `webroot/index.html`, `webroot/style.css`).
  - Zero `\r` bytes in all `.sh` entries; POSIX `0o755` permissions set on all 5 `.sh` entries.

### 3.4 Definition of Done Directory Tree (All 33 Files Verified)
All 33 required files exist:
- Root (5): `pyproject.toml`, `requirements.txt`, `ARCHITECTURE.md`, `AUDIT_REPORT.md`, `README.md`
- `lab/` (13): `__init__.py`, `cli.py`, `adb_bridge.py`, `preflight.py`, `discovery.py`, `telemetry_stream.py`, `perfetto_runner.py`, `cooldown_gate.py`, `safety.py`, `konabess_audit.py`, `optimizer.py`, `validator.py`, `profile_compiler.py`
- `module/k70p_runtime/` (10): `module.prop`, `customize.sh`, `service.sh`, `action.sh`, `uninstall.sh`, `bin/runtime_guard.sh`, `data/profiles.json`, `webroot/index.html`, `webroot/app.js`, `webroot/style.css`
- `tests/` (5): `test_shell_mksh_safety.py`, `test_webui_bridge.js`, `test_perfetto_and_stream.py`, `test_konabess_audit.py`, `test_optimizer_and_compiler.py`

---

## 4. Verification Gate Outputs (Post-Final-Edit)

1. **`pytest -v`:**
   - **55 passed in 8.85s** (`0 failed`, `0 skipped` across all 5 Python test files: `test_konabess_audit.py`, `test_optimizer_and_compiler.py`, `test_perfetto_and_stream.py`, `test_shell_mksh_safety.py`).
2. **`node tests/test_webui_bridge.js`:**
   - **Summary: 9/9 tests passed** (exit code `0`).
3. **`python -m lab.cli --help`:**
   - Exited `0`; all 9 primary subcommands listed (`doctor`, `konabess-audit`, `baseline`, `express`, `soak`, `compile`, `deploy`, `rollback`, `pack-module`), plus verified hidden alias `compile-profiles` (`exit_code == 0`).
4. **`python -m lab.cli pack-module --output <temp_zip>`:**
   - Exited `0`; 10 entries, `module.prop` at ZIP root, all 5 `.sh` entries LF-only with `0o755`.

---

**Sign-off:** `PASS` — 0 Critical and 0 High issues remain. Ready for deployment and on-device testing.
