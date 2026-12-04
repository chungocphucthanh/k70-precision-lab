"""Persistent 2 Hz ADB telemetry streamer, CSV parser, and summary metrics."""

from __future__ import annotations

import logging
import statistics
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Callable, ClassVar, Literal, TextIO

from pydantic import BaseModel, Field

from lab import AdbConnectionError, SensorReadError
from lab.adb_bridge import AdbBridge

if TYPE_CHECKING:
    from lab.discovery import DeviceCapabilities

logger = logging.getLogger(__name__)


class TelemetrySample(BaseModel):
    """Single 2 Hz sample parsed from the 21/24-column telemetry CSV stream."""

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
    gpu_busy_pct: float | None = None
    gpu_bus_khz: int | None = None
    batt_voltage_mv: float | None = None


class TelemetryTarget(BaseModel):
    """Intended CPU/GPU frequency caps used to measure thermal-daemon override."""

    p0_max_khz: int | None = None
    p2_max_khz: int | None = None
    p5_max_khz: int | None = None
    p7_max_khz: int | None = None
    gpu_max_lvl: int | None = None
    gpu_min_lvl: int | None = None
    gpu_freq_direction: Literal["descending_pwrlevel", "ascending_pwrlevel"] = (
        "descending_pwrlevel"
    )


class TelemetrySummary(BaseModel):
    """Aggregated telemetry statistics over a run."""

    sample_count: int
    valid_power_samples: int
    na_count: int
    duration_s: float
    t_batt_start_c: float
    t_batt_peak_c: float
    t_batt_end_c: float = 0.0
    t_skin_peak_c: float
    t_soc_peak_c: float
    dt_batt_dt_c_per_min: float
    avg_power_w: float
    power_mean_w: float = 0.0
    power_median_w: float = 0.0
    power_std_w: float = 0.0
    gpu_busy_mean_pct: float | None = None
    gpu_bus_mean_mhz: float | None = None
    batt_pct_end: int | None = None
    batt_voltage_mean_mv: float | None = None
    cpu_mean_mhz: dict[str, float] = Field(default_factory=dict)
    actual_gpu_mean_mhz: float | None = None
    actual_gpu_min_mhz: int | None = None
    daemon_override_pct: float


_NULLABLE_COLUMNS = (
    "batt_status",
    "batt_pct",
    "power_mw",
    "t_batt_c",
    "t_skin_c",
    "t_soc_c",
    "p0_cur_khz",
    "p0_max_khz",
    "p2_cur_khz",
    "p2_max_khz",
    "p5_cur_khz",
    "p5_max_khz",
    "p7_cur_khz",
    "p7_max_khz",
    "gpu_mhz",
    "gpu_therm_lvl",
    "gpu_max_lvl",
    "gpu_min_lvl",
    "psi_mem_some10",
    "psi_mem_full10",
    "gpu_busy_pct",
    "gpu_bus_khz",
    "batt_voltage_mv",
)


def _clean_cell(raw: str) -> str | None:
    s = raw.strip()
    if s == "" or s.upper() == "NA":
        return None
    return s


def _opt_int(raw: str) -> int | None:
    val = _clean_cell(raw)
    if val is None:
        return None
    return int(float(val))


def _opt_float(raw: str) -> float | None:
    val = _clean_cell(raw)
    if val is None:
        return None
    return float(val)


def _ols_slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    x_mean = sum(xs) / n
    y_mean = sum(ys) / n
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    den = sum((x - x_mean) ** 2 for x in xs)
    if den <= 0.0:
        return 0.0
    return num / den


class TelemetryStream:
    """Single-process persistent 2 Hz telemetry collector over ``adb shell su -c``."""

    CSV_HEADER: ClassVar[list[str]] = [
        "ts_ms",
        "batt_status",
        "batt_pct",
        "power_mw",
        "t_batt_c",
        "t_skin_c",
        "t_soc_c",
        "p0_cur_khz",
        "p0_max_khz",
        "p2_cur_khz",
        "p2_max_khz",
        "p5_cur_khz",
        "p5_max_khz",
        "p7_cur_khz",
        "p7_max_khz",
        "gpu_mhz",
        "gpu_therm_lvl",
        "gpu_max_lvl",
        "gpu_min_lvl",
        "psi_mem_some10",
        "psi_mem_full10",
        "gpu_busy_pct",
        "gpu_bus_khz",
        "batt_voltage_mv",
    ]

    def __init__(
        self,
        adb: AdbBridge,
        caps: DeviceCapabilities,
        interval_ms: int = 500,
        csv_path: Path | None = None,
        startup_timeout_s: float = 5.0,
        on_sample: Callable[[TelemetrySample], None] | None = None,
    ) -> None:
        self.adb = adb
        self.caps = caps
        self.interval_ms = interval_ms
        self.csv_path = csv_path
        self.startup_timeout_s = startup_timeout_s
        self.on_sample = on_sample

        self._proc: subprocess.Popen[str] | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._first_sample_event = threading.Event()
        self._eof_event = threading.Event()
        self._lock = threading.Lock()
        self._samples: list[TelemetrySample] = []
        self._stderr_lines: deque[str] = deque(maxlen=200)
        self._csv_file: TextIO | None = None

    def get_stderr_tail(self) -> list[str]:
        """Return captured stderr lines from the remote stream."""
        with self._lock:
            return list(self._stderr_lines)

    def build_remote_loop_command(self) -> str:
        """Build an Android ``mksh``/POSIX-safe persistent 2 Hz CSV loop command."""
        p0 = self.caps.cpu_policies.get("policy0")
        p2 = self.caps.cpu_policies.get("policy2")
        p5 = self.caps.cpu_policies.get("policy5")
        p7 = self.caps.cpu_policies.get("policy7")

        p0_cur = p0.scaling_cur_freq_path if p0 else "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq"
        p0_max = p0.scaling_max_freq_path if p0 else "/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq"
        p2_cur = p2.scaling_cur_freq_path if p2 else "/sys/devices/system/cpu/cpufreq/policy2/scaling_cur_freq"
        p2_max = p2.scaling_max_freq_path if p2 else "/sys/devices/system/cpu/cpufreq/policy2/scaling_max_freq"
        p5_cur = p5.scaling_cur_freq_path if p5 else "/sys/devices/system/cpu/cpufreq/policy5/scaling_cur_freq"
        p5_max = p5.scaling_max_freq_path if p5 else "/sys/devices/system/cpu/cpufreq/policy5/scaling_max_freq"
        p7_cur = p7.scaling_cur_freq_path if p7 else "/sys/devices/system/cpu/cpufreq/policy7/scaling_cur_freq"
        p7_max = p7.scaling_max_freq_path if p7 else "/sys/devices/system/cpu/cpufreq/policy7/scaling_max_freq"

        pw = self.caps.power_calibration
        tz = self.caps.thermal_zones
        gpu = self.caps.gpu
        busy_path = gpu.busy_path or ""
        bus_freq_path = gpu.bus_freq_path or ""
        interval_s = f"{max(0.05, self.interval_ms / 1000.0):.3f}".rstrip("0").rstrip(".")
        header_line = ",".join(self.CSV_HEADER)

        busy_cmd = f'  gb=$(r_one "{busy_path}")' if busy_path else "  gb=NA"
        bus_cmd = f'  gbus=$(r_one "{bus_freq_path}")' if bus_freq_path else "  gbus=NA"

        lines = [
            "r_one() {",
            '  if [ -r "$1" ]; then',
            '    IFS= read -r _v < "$1" 2>/dev/null || _v=""',
            '    case "$_v" in',
            '      "") printf "NA" ;;',
            '      *) printf "%s" "$_v" ;;',
            "    esac",
            "  else",
            '    printf "NA"',
            "  fi",
            "}",
            f"printf '%s\\n' '{header_line}'",
            "while true; do",
            "  ts=$(date +%s%3N 2>/dev/null)",
            '  case "$ts" in',
            '    ""|*[!0-9]*) ts="$(date +%s)000" ;;',
            "  esac",
            f'  bs=$(r_one "{pw.status_path}")',
            f'  bp=$(r_one "{pw.capacity_path}")',
            f'  ri=$(r_one "{pw.current_now_path}")',
            f'  rv=$(r_one "{pw.voltage_now_path}")',
            f'  tb=$(r_one "{tz.battery.zone_path}")',
            f'  tk=$(r_one "{tz.skin.zone_path}")',
            f'  tc=$(r_one "{tz.soc.zone_path}")',
            f'  p0c=$(r_one "{p0_cur}")',
            f'  p0m=$(r_one "{p0_max}")',
            f'  p2c=$(r_one "{p2_cur}")',
            f'  p2m=$(r_one "{p2_max}")',
            f'  p5c=$(r_one "{p5_cur}")',
            f'  p5m=$(r_one "{p5_max}")',
            f'  p7c=$(r_one "{p7_cur}")',
            f'  p7m=$(r_one "{p7_max}")',
            f'  gc=$(r_one "{gpu.gpuclk_path}")',
            f'  gt=$(r_one "{gpu.thermal_pwrlevel_path}")',
            f'  gmax=$(r_one "{gpu.max_pwrlevel_path}")',
            f'  gmin=$(r_one "{gpu.min_pwrlevel_path}")',
            busy_cmd,
            bus_cmd,
            "  psi_s=NA",
            "  psi_f=NA",
            "  if [ -r /proc/pressure/memory ]; then",
            "    while IFS= read -r pl; do",
            '      case "$pl" in',
            "        some*)",
            "          for tok in $pl; do",
            '            case "$tok" in',
            "              avg10=*) psi_s=${tok#avg10=} ;;",
            "            esac",
            "          done",
            "          ;;",
            "        full*)",
            "          for tok in $pl; do",
            '            case "$tok" in',
            "              avg10=*) psi_f=${tok#avg10=} ;;",
            "            esac",
            "          done",
            "          ;;",
            "      esac",
            "    done < /proc/pressure/memory",
            "  fi",
            '  awk -v ts="$ts" -v bs="$bs" -v bp="$bp" -v ri="$ri" -v rv="$rv" '
            f'-v cs="{pw.current_sign}" -v isc="{pw.current_unit_scale}" -v vsc="{pw.voltage_unit_scale}" '
            f'-v tb="$tb" -v tbs="{tz.battery.scale_to_c}" '
            f'-v tk="$tk" -v tks="{tz.skin.scale_to_c}" '
            f'-v tc="$tc" -v tcs="{tz.soc.scale_to_c}" '
            '-v p0c="$p0c" -v p0m="$p0m" -v p2c="$p2c" -v p2m="$p2m" '
            '-v p5c="$p5c" -v p5m="$p5m" -v p7c="$p7c" -v p7m="$p7m" '
            '-v gc="$gc" -v gt="$gt" -v gmax="$gmax" -v gmin="$gmin" '
            '-v gb="$gb" -v gbus="$gbus" '
            '-v psis="$psi_s" -v psif="$psi_f" '
            '\'BEGIN { '
            'num="^-?[0-9]+(\\\\.[0-9]+)?$"; '
            'pw=(ri~num && rv~num) ? sprintf("%.2f", (cs*ri*isc)*(rv*vsc)) : "NA"; '
            'vmv=(rv~num) ? sprintf("%.1f", (rv+0)*vsc*1000.0) : "NA"; '
            'tb_c=(tb~num) ? sprintf("%.2f", (tb+0)*tbs) : "NA"; '
            'tk_c=(tk~num) ? sprintf("%.2f", (tk+0)*tks) : "NA"; '
            'tc_c=(tc~num) ? sprintf("%.2f", (tc+0)*tcs) : "NA"; '
            'gm=(gc~num) ? sprintf("%d", int(gc / 1000000)) : "NA"; '
            'gsub(/%/, "", gb); gsub(/^[ \\t]+|[ \\t]+$/, "", gb); '
            'gn=split(gb, gba, /[ \\t]+/); '
            'gb_p="NA"; '
            'if (gn==2 && gba[1]~num && gba[2]~num && (gba[2]+0)>0) { '
            '  gb_v=100.0*(gba[1]+0)/(gba[2]+0); if (gb_v<0) gb_v=0; if (gb_v>100) gb_v=100; gb_p=sprintf("%.1f", gb_v); '
            '} else if (gn>=1 && gba[1]~num) { '
            '  gb_v=gba[1]+0; if (gb_v<0) gb_v=0; if (gb_v>100) gb_v=100; gb_p=sprintf("%.1f", gb_v); '
            '} '
            'gbus_k="NA"; '
            'if (gbus~num && (gbus+0)>0) { '
            '  bv=gbus+0; '
            '  if (bv>10000000) gbus_k=sprintf("%d", int(bv/1000)); '
            '  else if (bv>=10000) gbus_k=sprintf("%d", int(bv)); '
            '  else gbus_k=sprintf("%d", int(bv*1000)); '
            '} '
            'printf "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s\\n", '
            'ts, (bs=="" ? "NA" : bs), (bp~num ? sprintf("%d", bp+0) : "NA"), pw, '
            'tb_c, tk_c, tc_c, '
            '(p0c~num ? sprintf("%d", p0c+0) : "NA"), (p0m~num ? sprintf("%d", p0m+0) : "NA"), '
            '(p2c~num ? sprintf("%d", p2c+0) : "NA"), (p2m~num ? sprintf("%d", p2m+0) : "NA"), '
            '(p5c~num ? sprintf("%d", p5c+0) : "NA"), (p5m~num ? sprintf("%d", p5m+0) : "NA"), '
            '(p7c~num ? sprintf("%d", p7c+0) : "NA"), (p7m~num ? sprintf("%d", p7m+0) : "NA"), '
            'gm, (gt~num ? sprintf("%d", gt+0) : "NA"), '
            '(gmax~num ? sprintf("%d", gmax+0) : "NA"), (gmin~num ? sprintf("%d", gmin+0) : "NA"), '
            '(psis~num ? sprintf("%.3f", psis+0) : "NA"), (psif~num ? sprintf("%.3f", psif+0) : "NA"), '
            'gb_p, gbus_k, vmv '
            "}'",
            f"  sleep {interval_s}",
            "done",
        ]
        return "\n".join(lines)

    def _read_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            for raw_line in iter(proc.stderr.readline, ""):
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                logger.warning("Telemetry stderr: %s", line)
                with self._lock:
                    self._stderr_lines.append(line)
                if self._stop_event.is_set():
                    break
        except Exception as exc:  # pragma: no cover - defensive reader
            logger.debug("Telemetry stderr reader exited: %s", exc)

    def _read_stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            self._eof_event.set()
            return
        try:
            for raw_line in iter(proc.stdout.readline, ""):
                if self._stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("ts_ms,"):
                    continue
                try:
                    sample = self.parse_csv_row(line)
                except ValueError as exc:
                    logger.warning("Skipping malformed telemetry line %r: %s", line, exc)
                    continue

                with self._lock:
                    self._samples.append(sample)
                    if self._csv_file is not None:
                        self._csv_file.write(line + "\n")
                        self._csv_file.flush()

                self._first_sample_event.set()
                if self.on_sample is not None:
                    try:
                        self.on_sample(sample)
                    except Exception as exc:
                        logger.debug("on_sample callback error: %s", exc)
        finally:
            self._eof_event.set()

    def start(self) -> None:
        """Start the persistent remote stream and verify first CSV sample within startup timeout."""
        if self._proc is not None:
            raise RuntimeError("TelemetryStream already started")

        self._stop_event.clear()
        self._first_sample_event.clear()
        self._eof_event.clear()
        with self._lock:
            self._samples.clear()
            self._stderr_lines.clear()

        if self.csv_path is not None:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            self._csv_file = self.csv_path.open("w", encoding="utf-8", newline="\n")
            self._csv_file.write(",".join(self.CSV_HEADER) + "\n")
            self._csv_file.flush()

        cmd = self.build_remote_loop_command()
        proc = self.adb.popen_su_stream(cmd)
        self._proc = proc

        self._stderr_thread = threading.Thread(
            target=self._read_stderr_loop,
            args=(proc,),
            name="telemetry-stderr",
            daemon=True,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout_loop,
            args=(proc,),
            name="telemetry-stdout",
            daemon=True,
        )
        self._stderr_thread.start()
        self._stdout_thread.start()

        deadline = time.monotonic() + self.startup_timeout_s
        while time.monotonic() < deadline:
            if self._first_sample_event.is_set():
                return
            if proc.poll() is not None or self._eof_event.is_set():
                # Give stderr reader a brief moment to flush remaining lines
                time.sleep(0.05)
                stderr_msg = "\n".join(self.get_stderr_tail())
                rc = proc.poll()
                self._cleanup_after_failure()
                raise AdbConnectionError(
                    f"Telemetry stream exited early during startup (rc={rc}); "
                    f"stderr={stderr_msg!r}"
                )
            time.sleep(0.02)

        stderr_msg = "\n".join(self.get_stderr_tail())
        self._cleanup_after_failure()
        raise SensorReadError(
            f"Telemetry stream timed out after {self.startup_timeout_s:.1f}s "
            f"waiting for first valid CSV sample; stderr={stderr_msg!r}"
        )

    def _cleanup_after_failure(self) -> None:
        self._stop_event.set()
        if self._proc is not None:
            self.adb.close_stream(self._proc)
            self._proc = None
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.5)
            self._stderr_thread = None
        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=0.5)
            self._stdout_thread = None
        if self._csv_file is not None:
            self._csv_file.close()
            self._csv_file = None

    def stop(self) -> list[TelemetrySample]:
        """Stop the telemetry stream cleanly and return all collected samples."""
        self._stop_event.set()
        if self._proc is not None:
            self.adb.close_stream(self._proc)
            self._proc = None
        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=1.5)
            self._stdout_thread = None
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
            self._stderr_thread = None
        if self._csv_file is not None:
            self._csv_file.close()
            self._csv_file = None
        return self.get_samples()

    def get_samples(self) -> list[TelemetrySample]:
        """Return a thread-safe snapshot list of collected samples."""
        with self._lock:
            return list(self._samples)

    def get_latest(self) -> TelemetrySample | None:
        """Return the most recent sample, or ``None`` if none collected yet."""
        with self._lock:
            return self._samples[-1] if self._samples else None

    @staticmethod
    def parse_csv_row(line: str) -> TelemetrySample:
        """Parse a 21- or 24-column CSV line, mapping ``NA`` / empty cells to ``None``."""
        parts = line.strip().split(",")
        if len(parts) not in (21, 24):
            raise ValueError(f"Expected 21 or 24 CSV columns, got {len(parts)}: {line!r}")

        ts_clean = _clean_cell(parts[0])
        if ts_clean is None:
            raise ValueError(f"Missing ts_ms in CSV row: {line!r}")
        ts_ms = int(float(ts_clean))

        return TelemetrySample(
            ts_ms=ts_ms,
            batt_status=_clean_cell(parts[1]),
            batt_pct=_opt_int(parts[2]),
            power_mw=_opt_float(parts[3]),
            t_batt_c=_opt_float(parts[4]),
            t_skin_c=_opt_float(parts[5]),
            t_soc_c=_opt_float(parts[6]),
            p0_cur_khz=_opt_int(parts[7]),
            p0_max_khz=_opt_int(parts[8]),
            p2_cur_khz=_opt_int(parts[9]),
            p2_max_khz=_opt_int(parts[10]),
            p5_cur_khz=_opt_int(parts[11]),
            p5_max_khz=_opt_int(parts[12]),
            p7_cur_khz=_opt_int(parts[13]),
            p7_max_khz=_opt_int(parts[14]),
            gpu_mhz=_opt_int(parts[15]),
            gpu_therm_lvl=_opt_int(parts[16]),
            gpu_max_lvl=_opt_int(parts[17]),
            gpu_min_lvl=_opt_int(parts[18]),
            psi_mem_some10=_opt_float(parts[19]),
            psi_mem_full10=_opt_float(parts[20]),
            gpu_busy_pct=_opt_float(parts[21]) if len(parts) >= 24 else None,
            gpu_bus_khz=_opt_int(parts[22]) if len(parts) >= 24 else None,
            batt_voltage_mv=_opt_float(parts[23]) if len(parts) >= 24 else None,
        )

    @staticmethod
    def summarize(
        samples: list[TelemetrySample],
        target: TelemetryTarget | None = None,
        warmup_s: float = 0.0,
    ) -> TelemetrySummary:
        """Compute summary power, thermal slope, hardware averages, and ``daemon_override_pct``."""
        if not samples:
            return TelemetrySummary(
                sample_count=0,
                valid_power_samples=0,
                na_count=0,
                duration_s=0.0,
                t_batt_start_c=0.0,
                t_batt_peak_c=0.0,
                t_batt_end_c=0.0,
                t_skin_peak_c=0.0,
                t_soc_peak_c=0.0,
                dt_batt_dt_c_per_min=0.0,
                avg_power_w=0.0,
                power_mean_w=0.0,
                power_median_w=0.0,
                power_std_w=0.0,
                daemon_override_pct=0.0,
            )

        ordered = sorted(samples, key=lambda s: s.ts_ms)
        if warmup_s > 0.0:
            cutoff_ms = ordered[0].ts_ms + int(warmup_s * 1000)
            measure = [s for s in ordered if s.ts_ms >= cutoff_ms]
            if not measure:
                measure = ordered
        else:
            measure = ordered

        sample_count = len(measure)
        na_count = sum(
            1
            for s in measure
            for col in _NULLABLE_COLUMNS
            if getattr(s, col) is None
        )

        power_w_vals = [s.power_mw / 1000.0 for s in measure if s.power_mw is not None]
        valid_power_samples = len(power_w_vals)
        if valid_power_samples:
            power_mean_w = sum(power_w_vals) / valid_power_samples
            power_median_w = float(statistics.median(power_w_vals))
            power_std_w = (
                float(statistics.pstdev(power_w_vals)) if valid_power_samples >= 2 else 0.0
            )
        else:
            power_mean_w = 0.0
            power_median_w = 0.0
            power_std_w = 0.0

        duration_s = (
            max(0.0, (measure[-1].ts_ms - measure[0].ts_ms) / 1000.0)
            if sample_count >= 2
            else 0.0
        )

        batt_points = [(s.ts_ms, s.t_batt_c) for s in measure if s.t_batt_c is not None]
        if batt_points:
            t_batt_start_c = batt_points[0][1]
            t_batt_end_c = batt_points[-1][1]
            t_batt_peak_c = max(v for _, v in batt_points)
            ts0 = batt_points[0][0]
            xs_min = [(ts - ts0) / 60000.0 for ts, _ in batt_points]
            ys_c = [v for _, v in batt_points]
            dt_batt_dt_c_per_min = _ols_slope(xs_min, ys_c)
        else:
            t_batt_start_c = 0.0
            t_batt_end_c = 0.0
            t_batt_peak_c = 0.0
            dt_batt_dt_c_per_min = 0.0

        skin_vals = [s.t_skin_c for s in measure if s.t_skin_c is not None]
        soc_vals = [s.t_soc_c for s in measure if s.t_soc_c is not None]
        t_skin_peak_c = max(skin_vals) if skin_vals else 0.0
        t_soc_peak_c = max(soc_vals) if soc_vals else 0.0

        busy_vals = [s.gpu_busy_pct for s in measure if s.gpu_busy_pct is not None]
        gpu_busy_mean_pct = (sum(busy_vals) / len(busy_vals)) if busy_vals else None

        bus_vals = [s.gpu_bus_khz / 1000.0 for s in measure if s.gpu_bus_khz is not None]
        gpu_bus_mean_mhz = (sum(bus_vals) / len(bus_vals)) if bus_vals else None

        volt_vals = [s.batt_voltage_mv for s in measure if s.batt_voltage_mv is not None]
        batt_voltage_mean_mv = (sum(volt_vals) / len(volt_vals)) if volt_vals else None

        pct_vals = [s.batt_pct for s in measure if s.batt_pct is not None]
        batt_pct_end = pct_vals[-1] if pct_vals else None

        cpu_mean_mhz: dict[str, float] = {}
        for pol, attr in (
            ("policy0", "p0_cur_khz"),
            ("policy2", "p2_cur_khz"),
            ("policy5", "p5_cur_khz"),
            ("policy7", "p7_cur_khz"),
        ):
            vals = [getattr(s, attr) / 1000.0 for s in measure if getattr(s, attr) is not None]
            if vals:
                cpu_mean_mhz[pol] = round(sum(vals) / len(vals), 2)

        gpu_mhz_vals = [s.gpu_mhz for s in measure if s.gpu_mhz is not None and s.gpu_mhz > 0]
        actual_gpu_mean_mhz = (
            round(sum(gpu_mhz_vals) / len(gpu_mhz_vals), 2) if gpu_mhz_vals else None
        )
        actual_gpu_min_mhz = min(gpu_mhz_vals) if gpu_mhz_vals else None

        daemon_override_pct = _compute_daemon_override_pct(measure, target)

        return TelemetrySummary(
            sample_count=sample_count,
            valid_power_samples=valid_power_samples,
            na_count=na_count,
            duration_s=duration_s,
            t_batt_start_c=t_batt_start_c,
            t_batt_peak_c=t_batt_peak_c,
            t_batt_end_c=t_batt_end_c,
            t_skin_peak_c=t_skin_peak_c,
            t_soc_peak_c=t_soc_peak_c,
            dt_batt_dt_c_per_min=dt_batt_dt_c_per_min,
            avg_power_w=power_mean_w,
            power_mean_w=power_mean_w,
            power_median_w=power_median_w,
            power_std_w=power_std_w,
            gpu_busy_mean_pct=round(gpu_busy_mean_pct, 2) if gpu_busy_mean_pct is not None else None,
            gpu_bus_mean_mhz=round(gpu_bus_mean_mhz, 2) if gpu_bus_mean_mhz is not None else None,
            batt_pct_end=batt_pct_end,
            batt_voltage_mean_mv=(
                round(batt_voltage_mean_mv, 1) if batt_voltage_mean_mv is not None else None
            ),
            cpu_mean_mhz=cpu_mean_mhz,
            actual_gpu_mean_mhz=actual_gpu_mean_mhz,
            actual_gpu_min_mhz=actual_gpu_min_mhz,
            daemon_override_pct=daemon_override_pct,
        )


def _compute_daemon_override_pct(
    samples: list[TelemetrySample],
    target: TelemetryTarget | None,
) -> float:
    if target is None:
        return 0.0

    n_valid = 0
    n_overridden = 0

    for s in samples:
        has_any_field = any(
            (
                target.p0_max_khz is not None and s.p0_max_khz is not None,
                target.p2_max_khz is not None and s.p2_max_khz is not None,
                target.p5_max_khz is not None and s.p5_max_khz is not None,
                target.p7_max_khz is not None and s.p7_max_khz is not None,
                target.gpu_max_lvl is not None
                and (s.gpu_max_lvl is not None or s.gpu_therm_lvl is not None),
                target.gpu_min_lvl is not None and s.gpu_min_lvl is not None,
            )
        )
        if not has_any_field:
            continue

        n_valid += 1
        overridden = False

        if target.p0_max_khz is not None and s.p0_max_khz is not None and s.p0_max_khz != target.p0_max_khz:
            overridden = True
        if target.p2_max_khz is not None and s.p2_max_khz is not None and s.p2_max_khz != target.p2_max_khz:
            overridden = True
        if target.p5_max_khz is not None and s.p5_max_khz is not None and s.p5_max_khz != target.p5_max_khz:
            overridden = True
        if target.p7_max_khz is not None and s.p7_max_khz is not None and s.p7_max_khz != target.p7_max_khz:
            overridden = True

        if target.gpu_max_lvl is not None:
            if s.gpu_max_lvl is not None and s.gpu_max_lvl != target.gpu_max_lvl:
                overridden = True
            if s.gpu_therm_lvl is not None:
                if (
                    target.gpu_freq_direction == "descending_pwrlevel"
                    and s.gpu_therm_lvl > target.gpu_max_lvl
                ) or (
                    target.gpu_freq_direction == "ascending_pwrlevel"
                    and s.gpu_therm_lvl < target.gpu_max_lvl
                ):
                    overridden = True

        if target.gpu_min_lvl is not None and s.gpu_min_lvl is not None and s.gpu_min_lvl != target.gpu_min_lvl:
            overridden = True

        if overridden:
            n_overridden += 1

    if n_valid == 0:
        return 0.0
    return 100.0 * (n_overridden / n_valid)


__all__ = [
    "TelemetrySample",
    "TelemetryTarget",
    "TelemetrySummary",
    "TelemetryStream",
]
