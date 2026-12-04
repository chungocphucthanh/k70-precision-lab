"""Perfetto trace configuration, recording, lazy TraceProcessor querying, and frame metrics."""

from __future__ import annotations

import base64
import math
import os
import statistics
import time
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from lab import AdbConnectionError
from lab.adb_bridge import AdbBridge

_DEFAULT_CPU_TO_POLICY: dict[int, str] = {
    0: "policy0",
    1: "policy0",
    2: "policy2",
    3: "policy2",
    4: "policy2",
    5: "policy5",
    6: "policy5",
    7: "policy7",
}


class PerfettoConfig(BaseModel):
    """Configuration for Perfetto recording and post-warmup trace analysis."""

    duration_ms: int = 30000
    warmup_s: float = 5.0
    target_package: str | None = None
    target_gpu_mhz: int | None = None
    buffer_size_kb: int = 65536
    ftrace_events: list[str] = Field(
        default_factory=lambda: [
            "power/cpu_frequency",
            "power/gpu_frequency",
            "kgsl/kgsl_pwrlevel",
            "thermal/thermal_temperature",
        ]
    )


class PerfettoMetrics(BaseModel):
    """Frame timeline and frequency residency metrics extracted from a Perfetto trace."""

    frame_count: int
    avg_fps: float
    low_1pct_fps: float
    low_0_1pct_fps: float
    p99_frame_ms: float
    jank_ratio_pct: float
    frametime_cv: float
    cpu_freq_dist_mhz: dict[str, dict[int, float]] = Field(default_factory=dict)
    gpu_freq_dist_mhz: dict[int, float] = Field(default_factory=dict)
    actual_gpu_mean_mhz: float | None = None
    actual_gpu_min_mhz: int | None = None
    freq_adherence_pct: float | None = None
    data_quality_flags: list[str] = Field(default_factory=list)
    throttle_onset_s: float | None = None
    invalid_reason: str | None = None


@dataclass
class _FrameRecord:
    ts_ns: int
    actual_dur_ns: int
    jank_type: str | None
    on_time_finish: int | None


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _escape_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _zero_frame_metrics(reason: str = "NO_FRAMES_CAPTURED") -> PerfettoMetrics:
    return PerfettoMetrics(
        frame_count=0,
        avg_fps=0.0,
        low_1pct_fps=0.0,
        low_0_1pct_fps=0.0,
        p99_frame_ms=0.0,
        jank_ratio_pct=0.0,
        frametime_cv=0.0,
        invalid_reason=reason,
    )


class PerfettoRunner:
    """Renders Perfetto configs, records traces over ADB, and computes frame/freq metrics."""

    def __init__(
        self,
        adb: AdbBridge | None = None,
        trace_processor_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.adb = adb
        self._trace_processor_factory = trace_processor_factory

    def _open_trace_processor(self, trace_path: str) -> Any:
        if self._trace_processor_factory is not None:
            return self._trace_processor_factory(trace_path)
        from perfetto.trace_processor import TraceProcessor  # lazy import

        return TraceProcessor(trace=trace_path)

    def render_pbtxt(self, config: PerfettoConfig) -> str:
        """Render the Perfetto textproto configuration."""
        events_block = "\n".join(
            f'      ftrace_events: "{ev}"' for ev in config.ftrace_events
        )
        return (
            "buffers: {\n"
            f"  size_kb: {int(config.buffer_size_kb)}\n"
            "  fill_policy: RING_BUFFER\n"
            "}\n"
            "data_sources: {\n"
            "  config {\n"
            '    name: "android.surfaceflinger.frametimeline"\n'
            "  }\n"
            "}\n"
            "data_sources: {\n"
            "  config {\n"
            '    name: "linux.ftrace"\n'
            "    ftrace_config {\n"
            f"{events_block}\n"
            "      buffer_size_kb: 16384\n"
            "      drain_period_ms: 250\n"
            "    }\n"
            "  }\n"
            "}\n"
            f"duration_ms: {int(config.duration_ms)}\n"
            "write_into_file: true\n"
            "file_write_period_ms: 2500\n"
        )

    def record_trace(self, config: PerfettoConfig, local_trace_path: Path) -> Path:
        """Record a Perfetto trace on the connected device and pull it locally."""
        if self.adb is None:
            raise AdbConnectionError("PerfettoRunner requires an AdbBridge to record traces.")

        local_trace_path.parent.mkdir(parents=True, exist_ok=True)
        local_cfg_path = local_trace_path.with_suffix(".pbtxt")
        pbtxt_text = self.render_pbtxt(config)
        local_cfg_path.write_text(pbtxt_text, encoding="utf-8", newline="\n")
        pbtxt_b64 = base64.b64encode(pbtxt_text.encode("utf-8")).decode("ascii")

        trace_tag = f"k70p_trace_{int(time.time() * 1000)}_{os.getpid()}"
        remote_trace = f"/data/misc/perfetto-traces/{trace_tag}.pftrace"
        timeout_s = max(30.0, config.duration_ms / 1000.0 + 30.0)
        try:
            self.adb.shell(
                f"mkdir -p /data/misc/perfetto-traces && "
                f"printf '%s' {pbtxt_b64} | base64 -d | "
                f"/system/bin/perfetto --txt -c - -o {remote_trace} && "
                f"chmod 644 {remote_trace}",
                su=True,
                timeout_s=timeout_s,
                check=True,
            )
            try:
                self.adb.pull(remote_trace, local_trace_path, timeout_s=60.0)
            except AdbConnectionError:
                self.adb.pull_via_su(remote_trace, local_trace_path, timeout_s=60.0)
        finally:
            self.adb.shell(
                f"rm -f {remote_trace}",
                su=True,
                check=False,
            )

        return local_trace_path

    def _query_frames(
        self,
        tp: Any,
        config: PerfettoConfig,
    ) -> tuple[int, int, int, list[_FrameRecord]] | None:
        bounds_rows = list(tp.query("SELECT start_ts, end_ts FROM trace_bounds;"))
        if not bounds_rows:
            return None

        start_ts_raw = _row_get(bounds_rows[0], "start_ts")
        end_ts_raw = _row_get(bounds_rows[0], "end_ts")
        if start_ts_raw is None or end_ts_raw is None:
            return None

        start_ts = int(start_ts_raw)
        end_ts = int(end_ts_raw)
        warmup_cutoff_ts = start_ts + int(config.warmup_s * 1_000_000_000)

        pkg_filter = (
            "1 = 1"
            if config.target_package is None
            else f"p.name = {_escape_sql_literal(config.target_package)}"
        )
        frame_sql = (
            "SELECT\n"
            "  a.ts AS ts_ns,\n"
            "  a.dur AS actual_dur_ns,\n"
            "  e.dur AS expected_dur_ns,\n"
            "  a.display_frame_token,\n"
            "  a.surface_frame_token,\n"
            "  a.present_type,\n"
            "  a.jank_type,\n"
            "  a.on_time_finish,\n"
            "  p.name AS process_name,\n"
            "  t.name AS thread_name\n"
            "FROM actual_frame_timeline_slice a\n"
            "LEFT JOIN expected_frame_timeline_slice e\n"
            "  ON a.surface_frame_token = e.surface_frame_token\n"
            "  AND a.upid = e.upid\n"
            "LEFT JOIN process p\n"
            "  ON a.upid = p.upid\n"
            "LEFT JOIN thread t\n"
            "  ON p.upid = t.upid AND t.is_main_thread = 1\n"
            f"WHERE a.ts >= {warmup_cutoff_ts}\n"
            f"  AND ({pkg_filter})\n"
            "ORDER BY a.ts ASC;"
        )
        raw_frame_rows = list(tp.query(frame_sql))
        frames = self._filter_and_dedup_frames(
            raw_frame_rows,
            warmup_cutoff_ts=warmup_cutoff_ts,
            target_package=config.target_package,
        )
        return start_ts, end_ts, warmup_cutoff_ts, frames

    def extract_frame_series(
        self,
        trace_path: Path,
        config: PerfettoConfig,
    ) -> tuple[list[float], list[float]]:
        """Extract post-warmup ``(timestamps_s, frame_times_ms)`` series from a trace."""
        if not trace_path.exists() or trace_path.stat().st_size == 0:
            return [], []

        tp = self._open_trace_processor(str(trace_path))
        try:
            queried = self._query_frames(tp, config)
        finally:
            tp.close()

        if queried is None:
            return [], []
        start_ts, _end_ts, _warmup_cutoff_ts, frames = queried
        if not frames:
            return [], []

        present_pts = [f.ts_ns + f.actual_dur_ns for f in frames]
        if len(frames) >= 2:
            timestamps_s = [
                (present_pts[i] - start_ts) / 1_000_000_000.0
                for i in range(1, len(frames))
            ]
            frame_times_ms = [
                max(1.0, (present_pts[i] - present_pts[i - 1]) / 1_000_000.0)
                for i in range(1, len(frames))
            ]
        else:
            timestamps_s = [(present_pts[0] - start_ts) / 1_000_000_000.0]
            frame_times_ms = [max(1.0, frames[0].actual_dur_ns / 1_000_000.0)]
        return timestamps_s, frame_times_ms

    def analyze_trace(self, trace_path: Path, config: PerfettoConfig) -> PerfettoMetrics:
        """Analyze a ``.pftrace`` file using PerfettoSQL queries with warmup and zero-frame guards."""
        if not trace_path.exists() or trace_path.stat().st_size == 0:
            return _zero_frame_metrics("NO_FRAMES_CAPTURED")

        tp = self._open_trace_processor(str(trace_path))
        try:
            queried = self._query_frames(tp, config)
            if queried is None:
                return _zero_frame_metrics("NO_FRAMES_CAPTURED")
            _start_ts, end_ts, warmup_cutoff_ts, frames = queried
            if not frames:
                return _zero_frame_metrics("NO_FRAMES_CAPTURED")

            cpu_sql = (
                "SELECT\n"
                "  c.ts AS ts_ns,\n"
                "  c.value AS freq_khz,\n"
                "  ct.cpu AS cpu_id\n"
                "FROM counter c\n"
                "JOIN cpu_counter_track ct ON c.track_id = ct.id\n"
                "WHERE ct.name = 'cpufreq'\n"
                f"  AND c.ts >= {warmup_cutoff_ts}\n"
                "ORDER BY ct.cpu ASC, c.ts ASC;"
            )
            gpu_sql = (
                "SELECT\n"
                "  c.ts AS ts_ns,\n"
                "  c.value AS raw_value,\n"
                "  t.name AS track_name\n"
                "FROM counter c\n"
                "JOIN counter_track t ON c.track_id = t.id\n"
                "WHERE t.name IN ('gpufreq', 'kgsl_pwrlevel')\n"
                f"  AND c.ts >= {warmup_cutoff_ts}\n"
                "ORDER BY t.name ASC, c.ts ASC;"
            )
            cpu_rows = list(tp.query(cpu_sql))
            gpu_rows = list(tp.query(gpu_sql))
        finally:
            tp.close()

        return self._compute_metrics(
            frames=frames,
            cpu_rows=cpu_rows,
            gpu_rows=gpu_rows,
            warmup_cutoff_ts=warmup_cutoff_ts,
            end_ts=end_ts,
            target_gpu_mhz=config.target_gpu_mhz,
        )

    def _filter_and_dedup_frames(
        self,
        rows: list[Any],
        warmup_cutoff_ts: int,
        target_package: str | None,
    ) -> list[_FrameRecord]:
        deduped: dict[tuple[str, Any], _FrameRecord] = {}
        fallback_idx = 0

        for row in rows:
            ts_ns = int(_row_get(row, "ts_ns"))
            if ts_ns < warmup_cutoff_ts:
                continue

            proc_name = _row_get(row, "process_name")
            if target_package is not None and proc_name is not None and proc_name != target_package:
                continue

            present_type = _row_get(row, "present_type")
            if present_type is not None and str(present_type).strip().lower() in {
                "dropped frame",
                "dropped",
            }:
                continue

            dur_raw = _row_get(row, "actual_dur_ns")
            if dur_raw is None:
                continue
            actual_dur_ns = int(dur_raw)
            if actual_dur_ns <= 0:
                continue

            token = _row_get(row, "display_frame_token")
            jank_type = _row_get(row, "jank_type")
            on_time = _row_get(row, "on_time_finish")
            on_time_int = int(on_time) if on_time is not None else None

            if token is None:
                key: tuple[str, Any] = (str(proc_name or ""), f"__idx_{fallback_idx}")
                fallback_idx += 1
            else:
                key = (str(proc_name or ""), token)

            existing = deduped.get(key)
            if existing is None:
                deduped[key] = _FrameRecord(
                    ts_ns=ts_ns,
                    actual_dur_ns=actual_dur_ns,
                    jank_type=jank_type,
                    on_time_finish=on_time_int,
                )
            else:
                existing.ts_ns = min(existing.ts_ns, ts_ns)
                existing.actual_dur_ns = max(existing.actual_dur_ns, actual_dur_ns)
                if jank_type not in (None, "", "None"):
                    existing.jank_type = jank_type
                if on_time_int == 0:
                    existing.on_time_finish = 0

        frames = list(deduped.values())
        frames.sort(key=lambda f: f.ts_ns + f.actual_dur_ns)
        return frames

    def _compute_metrics(
        self,
        frames: list[_FrameRecord],
        cpu_rows: list[Any],
        gpu_rows: list[Any],
        warmup_cutoff_ts: int,
        end_ts: int,
        target_gpu_mhz: int | None = None,
    ) -> PerfettoMetrics:
        n_frames = len(frames)
        present_pts = [f.ts_ns + f.actual_dur_ns for f in frames]
        if n_frames >= 2:
            deltas = [
                max(1.0, (present_pts[i] - present_pts[i - 1]) / 1_000_000.0)
                for i in range(1, n_frames)
            ]
        else:
            deltas = [max(1.0, frames[0].actual_dur_ns / 1_000_000.0)]

        mean_delta = sum(deltas) / len(deltas)
        avg_fps = 1000.0 / mean_delta

        deltas_desc = sorted(deltas, reverse=True)
        k_1pct = max(1, math.ceil(0.01 * len(deltas)))
        low_1pct_fps = 1000.0 / (sum(deltas_desc[:k_1pct]) / k_1pct)

        k_0_1pct = max(1, math.ceil(0.001 * len(deltas)))
        low_0_1pct_fps = 1000.0 / (sum(deltas_desc[:k_0_1pct]) / k_0_1pct)

        deltas_asc = sorted(deltas)
        p99_idx = min(
            len(deltas_asc) - 1,
            max(0, math.ceil(0.99 * len(deltas_asc)) - 1),
        )
        p99_frame_ms = deltas_asc[p99_idx]

        jank_count = sum(
            1
            for f in frames
            if (f.jank_type not in (None, "", "None")) or f.on_time_finish == 0
        )
        jank_ratio_pct = 100.0 * jank_count / n_frames
        frametime_cv = (
            statistics.pstdev(deltas) / mean_delta
            if len(deltas) >= 2 and mean_delta > 0.0
            else 0.0
        )

        cpu_freq_dist_mhz, cpu7_events = self._compute_cpu_freq_dist(
            cpu_rows, warmup_cutoff_ts=warmup_cutoff_ts, end_ts=end_ts
        )
        gpu_freq_dist_mhz, gpu_events = self._compute_gpu_freq_dist(
            gpu_rows, warmup_cutoff_ts=warmup_cutoff_ts, end_ts=end_ts
        )

        throttle_series = cpu7_events if cpu7_events else gpu_events
        throttle_onset_s = self._detect_throttle_onset_s(
            throttle_series, warmup_cutoff_ts=warmup_cutoff_ts, end_ts=end_ts
        )

        actual_gpu_mean_mhz: float | None = None
        actual_gpu_min_mhz: int | None = None
        freq_adherence_pct: float | None = None
        if gpu_freq_dist_mhz:
            active_freqs = [mhz for mhz in gpu_freq_dist_mhz if mhz > 0]
            if active_freqs:
                actual_gpu_mean_mhz = round(
                    sum(mhz * frac for mhz, frac in gpu_freq_dist_mhz.items()),
                    2,
                )
                actual_gpu_min_mhz = min(active_freqs)
                if target_gpu_mhz is not None and target_gpu_mhz > 0:
                    low_bound = 0.95 * target_gpu_mhz
                    high_bound = 1.05 * target_gpu_mhz
                    adherence = sum(
                        frac
                        for mhz, frac in gpu_freq_dist_mhz.items()
                        if low_bound <= mhz <= high_bound
                    )
                    freq_adherence_pct = round(100.0 * adherence, 2)

        flags = evaluate_data_quality_flags(freq_adherence_pct=freq_adherence_pct)

        return PerfettoMetrics(
            frame_count=n_frames,
            avg_fps=avg_fps,
            low_1pct_fps=low_1pct_fps,
            low_0_1pct_fps=low_0_1pct_fps,
            p99_frame_ms=p99_frame_ms,
            jank_ratio_pct=jank_ratio_pct,
            frametime_cv=frametime_cv,
            cpu_freq_dist_mhz=cpu_freq_dist_mhz,
            gpu_freq_dist_mhz=gpu_freq_dist_mhz,
            actual_gpu_mean_mhz=actual_gpu_mean_mhz,
            actual_gpu_min_mhz=actual_gpu_min_mhz,
            freq_adherence_pct=freq_adherence_pct,
            data_quality_flags=flags,
            throttle_onset_s=throttle_onset_s,
            invalid_reason=None,
        )

    def _compute_cpu_freq_dist(
        self,
        cpu_rows: list[Any],
        warmup_cutoff_ts: int,
        end_ts: int,
    ) -> tuple[dict[str, dict[int, float]], list[tuple[int, float]]]:
        by_cpu: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for row in cpu_rows:
            ts_ns = int(_row_get(row, "ts_ns"))
            if ts_ns < warmup_cutoff_ts:
                continue
            cpu_id = int(_row_get(row, "cpu_id"))
            freq_khz = int(float(_row_get(row, "freq_khz")))
            by_cpu[cpu_id].append((ts_ns, freq_khz))

        policy_durations: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        for cpu_id, events in by_cpu.items():
            events.sort(key=lambda x: x[0])
            policy = _DEFAULT_CPU_TO_POLICY.get(cpu_id, f"cpu{cpu_id}")
            for i, (ts_ns, freq_khz) in enumerate(events):
                next_ts = events[i + 1][0] if i + 1 < len(events) else end_ts
                dt = max(0, min(end_ts, next_ts) - ts_ns)
                if dt > 0:
                    policy_durations[policy][freq_khz // 1000] += dt

        dist: dict[str, dict[int, float]] = {}
        for policy, buckets in sorted(policy_durations.items()):
            total = sum(buckets.values())
            if total > 0:
                dist[policy] = {
                    mhz: dur / total for mhz, dur in sorted(buckets.items())
                }

        cpu7_events = [
            (ts, float(freq_khz // 1000))
            for ts, freq_khz in sorted(by_cpu.get(7, []), key=lambda x: x[0])
        ]
        return dist, cpu7_events

    def _compute_gpu_freq_dist(
        self,
        gpu_rows: list[Any],
        warmup_cutoff_ts: int,
        end_ts: int,
    ) -> tuple[dict[int, float], list[tuple[int, float]]]:
        events: list[tuple[int, int]] = []
        for row in gpu_rows:
            track = str(_row_get(row, "track_name") or "")
            if track != "gpufreq":
                continue
            ts_ns = int(_row_get(row, "ts_ns"))
            if ts_ns < warmup_cutoff_ts:
                continue
            raw_val = float(_row_get(row, "raw_value"))
            freq_mhz = int(raw_val // 1_000_000) if raw_val > 10_000 else int(raw_val)
            events.append((ts_ns, freq_mhz))

        events.sort(key=lambda x: x[0])
        durations: dict[int, int] = defaultdict(int)
        for i, (ts_ns, mhz) in enumerate(events):
            next_ts = events[i + 1][0] if i + 1 < len(events) else end_ts
            dt = max(0, min(end_ts, next_ts) - ts_ns)
            if dt > 0:
                durations[mhz] += dt

        total = sum(durations.values())
        dist = (
            {mhz: dur / total for mhz, dur in sorted(durations.items())}
            if total > 0
            else {}
        )
        gpu_series = [(ts, float(mhz)) for ts, mhz in events]
        return dist, gpu_series

    def _detect_throttle_onset_s(
        self,
        events: list[tuple[int, float]],
        warmup_cutoff_ts: int,
        end_ts: int,
    ) -> float | None:
        if not events or end_ts <= warmup_cutoff_ts:
            return None

        total_secs = int((end_ts - warmup_cutoff_ts) // 1_000_000_000)
        if total_secs < 10:
            return None

        buckets_raw: dict[int, list[float]] = defaultdict(list)
        for ts_ns, val in events:
            idx = int((ts_ns - warmup_cutoff_ts) // 1_000_000_000)
            if 0 <= idx < total_secs:
                buckets_raw[idx].append(val)

        if not buckets_raw:
            return None

        # Zero-order hold across 1-second buckets
        series: list[float] = []
        last_val = events[0][1]
        for sec in range(total_secs):
            vals = buckets_raw.get(sec)
            if vals:
                last_val = sum(vals) / len(vals)
            series.append(last_val)

        f_init = sum(series[:5]) / 5.0
        if f_init <= 0.0:
            return None

        threshold = 0.85 * f_init
        rolling_means: list[tuple[int, float]] = []
        for sec in range(4, len(series)):
            rmean = sum(series[sec - 4 : sec + 1]) / 5.0
            rolling_means.append((sec, rmean))

        consec = 0
        onset_sec: int | None = None
        for sec, rmean in rolling_means:
            if rmean <= threshold:
                if consec == 0:
                    onset_sec = sec
                consec += 1
                if consec >= 5 and onset_sec is not None:
                    return float(onset_sec)
            else:
                consec = 0
                onset_sec = None

        return None

    def run_and_analyze(
        self,
        config: PerfettoConfig,
        local_trace_path: Path,
    ) -> PerfettoMetrics:
        """Record a Perfetto trace on-device and analyze it immediately."""
        trace_path = self.record_trace(config, local_trace_path)
        return self.analyze_trace(trace_path, config)


def compute_gpu_adherence_from_samples(
    samples: list[Any],
    target_gpu_mhz: int | None,
    warmup_s: float = 0.0,
) -> tuple[float | None, int | None, float | None]:
    """Compute ``(actual_mean_mhz, actual_min_mhz, freq_adherence_pct)`` from 2 Hz samples."""
    if not samples:
        return None, None, None
    ordered = sorted(samples, key=lambda s: int(getattr(s, "ts_ms", 0)))
    if warmup_s > 0.0:
        cutoff_ms = int(getattr(ordered[0], "ts_ms", 0)) + int(warmup_s * 1000)
        measure = [s for s in ordered if int(getattr(s, "ts_ms", 0)) >= cutoff_ms]
        if not measure:
            measure = ordered
    else:
        measure = ordered

    freqs = [
        int(m)
        for s in measure
        if (m := getattr(s, "gpu_mhz", None)) is not None and int(m) > 0
    ]
    if not freqs:
        return None, None, None
    mean_mhz = round(sum(freqs) / len(freqs), 2)
    min_mhz = min(freqs)
    adherence: float | None = None
    if target_gpu_mhz is not None and target_gpu_mhz > 0:
        low_b = 0.95 * target_gpu_mhz
        high_b = 1.05 * target_gpu_mhz
        within = sum(1 for f in freqs if low_b <= f <= high_b)
        adherence = round(100.0 * within / len(freqs), 2)
    return mean_mhz, min_mhz, adherence


def evaluate_data_quality_flags(
    *,
    gpu_busy_mean_pct: float | None = None,
    freq_adherence_pct: float | None = None,
    daemon_override_pct: float = 0.0,
    power_std_w: float | None = None,
) -> list[str]:
    """Return automated quality flags for underutilization, throttling, and power noise."""
    flags: list[str] = []
    if gpu_busy_mean_pct is not None and gpu_busy_mean_pct < 85.0:
        flags.append("GPU_UNDERUTILIZED")
    if (freq_adherence_pct is not None and freq_adherence_pct < 92.0) or daemon_override_pct > 5.0:
        flags.append("THERMAL_THROTTLED")
    if power_std_w is not None and power_std_w > 1.2:
        flags.append("HIGH_POWER_NOISE")
    return flags


__all__ = [
    "PerfettoConfig",
    "PerfettoMetrics",
    "PerfettoRunner",
    "compute_gpu_adherence_from_samples",
    "evaluate_data_quality_flags",
]
