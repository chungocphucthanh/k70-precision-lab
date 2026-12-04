"""Device preflight checks and brightness locking before lab tuning runs."""

from __future__ import annotations

import importlib.util
import re
import shlex
from typing import ClassVar

from pydantic import BaseModel, Field

from lab import AdbConnectionError, PreflightError, SensorReadError
from lab.adb_bridge import AdbBridge

_STATUS_PATH = "/sys/class/power_supply/battery/status"
_CAPACITY_PATH = "/sys/class/power_supply/battery/capacity"
_BATT_TEMP_PATH = "/sys/class/power_supply/battery/temp"


class PreflightReport(BaseModel):
    """Structured outcome of pre-run device readiness checks."""

    ok: bool
    checks: dict[str, bool]
    device_serial: str
    root_uid: int
    perfetto_available: bool
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    conflicting_modules: list[str] = Field(default_factory=list)
    battery_status: str | None = None
    battery_pct: int | None = None
    battery_temp_c: float | None = None


class PreflightChecker:
    """Validates root access, conflicting modules, battery state, and display readiness."""

    CONFLICTING_MODULES: ClassVar[tuple[str, ...]] = (
        "uperf",
        "scene_swap_controller",
        "scene_systemless",
        "Tweaks",
        "k70p_autotuner",
    )

    def __init__(self, adb: AdbBridge) -> None:
        self.adb = adb
        self._saved_brightness: dict[str, str] | None = None

    def scan_enabled_modules(self) -> list[str]:
        """Return enabled Magisk/APatch module names under ``/data/adb/modules`` and ``/data/adb/ap/modules``."""
        cmd = (
            "for d in /data/adb/modules/* /data/adb/ap/modules/*; do "
            '[ -d "$d" ] || continue; '
            'if [ ! -f "$d/disable" ] && [ ! -f "$d/remove" ]; then '
            'basename "$d"; '
            "fi; "
            "done"
        )
        res = self.adb.shell(cmd, su=True, check=False)
        if res.returncode != 0:
            raise AdbConnectionError(
                f"Failed to scan modules directory: {res.stderr.strip() or res.stdout.strip()}"
            )
        seen: set[str] = set()
        enabled: list[str] = []
        for line in res.stdout.splitlines():
            name = line.strip()
            if name and name not in seen:
                seen.add(name)
                enabled.append(name)
        return enabled

    def _read_battery_temp_c(self) -> float:
        """Read battery temperature in Celsius from thermal_zone or power_supply."""
        zones_cmd = (
            "for z in /sys/class/thermal/thermal_zone*; do "
            '[ -f "$z/type" ] && [ -f "$z/temp" ] || continue; '
            't=$(cat "$z/type" 2>/dev/null); '
            'if [ "$t" = "battery" ]; then cat "$z/temp" 2>/dev/null; break; fi; '
            "done"
        )
        z_res = self.adb.shell(zones_cmd, su=True, check=False)
        raw_str = z_res.stdout.strip().splitlines()[0].strip() if z_res.stdout.strip() else ""
        if raw_str:
            raw = float(raw_str)
            return raw * 0.001 if abs(raw) > 200 else raw

        raw_ps = self.adb.read_sysfs(_BATT_TEMP_PATH, su=True)
        raw = float(raw_ps)
        if abs(raw) >= 1000:
            return raw * 0.001
        if abs(raw) >= 100:
            return raw * 0.1
        return raw

    def _is_screen_on(self) -> bool:
        """Return True if the device display/wakefulness is currently ON/Awake."""
        res = self.adb.shell("dumpsys power", su=False, check=False)
        text = res.stdout
        if re.search(r"mWakefulness=Awake|Display Power:\s*state=ON", text):
            return True
        if re.search(r"mWakefulness=(Asleep|Dozing)|Display Power:\s*state=OFF", text):
            return False
        disp_res = self.adb.shell("dumpsys display", su=False, check=False)
        if re.search(r"mScreenState=ON|state=ON", disp_res.stdout):
            return True
        return False

    def lock_brightness(self, brightness: int = 120) -> dict[str, str]:
        """Save current Android system brightness settings and lock to manual brightness."""
        mode_res = self.adb.shell("settings get system screen_brightness_mode", su=True, check=False)
        val_res = self.adb.shell("settings get system screen_brightness", su=True, check=False)
        saved = {
            "screen_brightness_mode": mode_res.stdout.strip(),
            "screen_brightness": val_res.stdout.strip(),
        }
        self._saved_brightness = saved
        self.adb.shell("settings put system screen_brightness_mode 0", su=True, check=True)
        self.adb.shell(
            f"settings put system screen_brightness {int(brightness)}",
            su=True,
            check=True,
        )
        return saved

    def restore_brightness(self, saved: dict[str, str] | None = None) -> None:
        """Restore previously saved Android system brightness settings."""
        target = saved if saved is not None else self._saved_brightness
        if not target:
            return
        for key in ("screen_brightness", "screen_brightness_mode"):
            val = target.get(key)
            if val is not None and val != "" and val.lower() != "null":
                self.adb.shell(
                    f"settings put system {key} {shlex.quote(str(val))}",
                    su=True,
                    check=False,
                )

    def run_all(
        self,
        require_screen_on: bool = True,
        max_start_batt_temp_c: float = 40.0,
        min_batt_pct: int = 40,
        allow_conflicting_modules: bool = False,
        raise_on_error: bool = False,
    ) -> PreflightReport:
        """Execute all preflight checks and return a structured ``PreflightReport``."""
        checks: dict[str, bool] = {}
        warnings: list[str] = []
        errors: list[str] = []
        conflicting: list[str] = []
        device_serial = self.adb.serial or "unknown"
        root_uid = -1
        batt_status: str | None = None
        batt_pct: int | None = None
        batt_temp_c: float | None = None

        perfetto_available = importlib.util.find_spec("perfetto") is not None
        if not perfetto_available:
            warnings.append(
                "Host 'perfetto' Python package is not installed; trace analysis requires it."
            )

        # 1. ADB serial & root check
        try:
            device_serial = self.adb.get_serial()
            root_uid = self.adb.verify_root()
            checks["adb_root"] = True
        except AdbConnectionError as exc:
            checks["adb_root"] = False
            errors.append(str(exc))

        # 2. Conflicting Magisk/APatch modules
        if checks.get("adb_root"):
            try:
                enabled_modules = self.scan_enabled_modules()
                conflict_set = set(self.CONFLICTING_MODULES)
                conflicting = [m for m in enabled_modules if m in conflict_set]
                if conflicting:
                    msg = (
                        "Conflicting thermal/perf modules enabled: "
                        + ", ".join(conflicting)
                    )
                    if allow_conflicting_modules:
                        checks["no_conflicting_modules"] = True
                        warnings.append(f"{msg} (bypassed)")
                    else:
                        checks["no_conflicting_modules"] = False
                        errors.append(msg)
                else:
                    checks["no_conflicting_modules"] = True
            except AdbConnectionError as exc:
                checks["no_conflicting_modules"] = False
                errors.append(str(exc))

        # 3. Battery discharging check (must NOT be Charging/Full/USB power)
        if checks.get("adb_root"):
            try:
                batt_status = self.adb.read_sysfs(_STATUS_PATH, su=True)
                if batt_status == "Discharging":
                    checks["battery_discharging"] = True
                else:
                    checks["battery_discharging"] = False
                    errors.append(
                        f"Battery status is {batt_status!r}; must be 'Discharging' "
                        "(unplug USB and connect via Wi-Fi ADB)."
                    )
            except (SensorReadError, AdbConnectionError) as exc:
                checks["battery_discharging"] = False
                errors.append(str(exc))

            # 4. Battery capacity > 40%
            try:
                pct_raw = self.adb.read_sysfs(_CAPACITY_PATH, su=True)
                batt_pct = int(pct_raw)
                if batt_pct > min_batt_pct:
                    checks["battery_capacity"] = True
                else:
                    checks["battery_capacity"] = False
                    errors.append(
                        f"Battery capacity is {batt_pct}% (must be > {min_batt_pct}%)."
                    )
            except (ValueError, SensorReadError, AdbConnectionError) as exc:
                checks["battery_capacity"] = False
                errors.append(f"Invalid battery capacity reading: {exc}")

            # 5. Battery starting temperature
            try:
                batt_temp_c = round(self._read_battery_temp_c(), 2)
                if batt_temp_c <= 0.0 or batt_temp_c >= 80.0:
                    checks["battery_temp"] = False
                    errors.append(f"Invalid battery temperature reading: {batt_temp_c}°C")
                elif batt_temp_c <= max_start_batt_temp_c:
                    checks["battery_temp"] = True
                else:
                    checks["battery_temp"] = False
                    errors.append(
                        f"Battery temperature {batt_temp_c:.1f}°C exceeds "
                        f"max start temp {max_start_batt_temp_c:.1f}°C."
                    )
            except (ValueError, SensorReadError, AdbConnectionError) as exc:
                checks["battery_temp"] = False
                errors.append(f"Failed to read battery temperature: {exc}")

            # 6. Screen on check
            if require_screen_on:
                screen_on = self._is_screen_on()
                checks["screen_on"] = screen_on
                if not screen_on:
                    errors.append("Device screen is OFF; wake screen before running tests.")

        ok = len(errors) == 0 and all(checks.values()) and bool(checks)
        report = PreflightReport(
            ok=ok,
            checks=checks,
            device_serial=device_serial,
            root_uid=root_uid,
            perfetto_available=perfetto_available,
            warnings=warnings,
            errors=errors,
            conflicting_modules=conflicting,
            battery_status=batt_status,
            battery_pct=batt_pct,
            battery_temp_c=batt_temp_c,
        )
        if raise_on_error and not report.ok:
            raise PreflightError("; ".join(report.errors))
        return report


__all__ = ["PreflightReport", "PreflightChecker"]
