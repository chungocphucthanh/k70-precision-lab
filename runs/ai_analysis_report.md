# K70P Precision Tuning Lab — AI Analysis Report

- **Exported At:** `2026-11-27T14:28:27Z`
- **Schema Version:** `1.0.0`

## 1. Hardware & Sensor Calibration

- **Device:** `23117RK66C` (`SM8650` · Android SDK `36` · Kernel `6.1.138-android14-11-g0c3d559bcd85-ab14529422`)
- **ADB Serial:** `192.168.100.6:5555`
- **Power Calibration:** `sign=1`, `idle=4.215 W`
- **Thermal Zones:** batt=`battery` (`/sys/class/thermal/thermal_zone74/temp`), skin=`xo-therm` (`/sys/class/thermal/thermal_zone55/temp`), soc=`cpu-0-0-0` (`/sys/class/thermal/thermal_zone19/temp`)
- **GPU Paths:** busy=`/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage`, bus_freq=`NA`, direction=`descending_pwrlevel`

### CPU Clusters
| Policy | CPUs | Available Frequencies (MHz) |
|---|---|---|
| `policy0` | `[0, 1]` | 364, 460, 556, 672, 787, 902, 1017, 1132, 1248, 1344, 1459, 1574, 1689, 1804, 1920, 2035, 2150, 2265 |
| `policy2` | `[2, 3, 4]` | 499, 614, 729, 844, 960, 1075, 1190, 1286, 1401, 1497, 1612, 1708, 1824, 1920, 2035, 2131, 2188, 2246, 2323, 2380, 2438, 2515, 2572, 2630, 2707, 2764, 2841, 2899, 2956, 3014, 3072, 3148 |
| `policy5` | `[5, 6]` | 499, 614, 729, 844, 960, 1075, 1190, 1286, 1401, 1497, 1612, 1708, 1824, 1920, 2035, 2131, 2188, 2246, 2323, 2380, 2438, 2515, 2572, 2630, 2707, 2764, 2841, 2899, 2956 |
| `policy7` | `[7]` | 480, 576, 672, 787, 902, 1017, 1132, 1248, 1363, 1478, 1593, 1708, 1824, 1939, 2035, 2112, 2169, 2246, 2304, 2380, 2438, 2496, 2553, 2630, 2688, 2745, 2803, 2880, 2937, 2995, 3052 |

### GPU Powerlevels
| PwrLevel | Freq (MHz) | Freq (Hz) |
|---:|---:|---:|
| 0 | 903 | 903000000 |
| 1 | 834 | 834000000 |
| 2 | 770 | 770000000 |
| 3 | 720 | 720000000 |
| 4 | 680 | 680000000 |
| 5 | 629 | 629000000 |
| 6 | 578 | 578000000 |
| 7 | 500 | 500000000 |
| 8 | 422 | 422000000 |
| 9 | 366 | 366000000 |
| 10 | 310 | 310000000 |
| 11 | 272 | 272000000 |

## 2. Konabess GPU V/F Audit

- **Audited At:** `2026-11-27T14:28:27Z` · **dmesg Marker:** `K70P_AUDIT_START_1795789126`

| Pwr | Target MHz | Actual MHz | Adh% | GPU Busy% | Bus MHz | Avg FPS | 1% Low | 0.1% Low | P99 ms | CV | Power Med±Std W | FPS/W | T_batt Start→Peak | dT/dt | T_soc Peak | CPU Avg MHz | Volt mV | Status & Flags |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|
| 7 | 500 | 500 | 100.0% | 99.0% | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 7.17±0.57 | 0.00 | 36.0→36.1 | +0.240 | 83.7 | `p0:1960/p2:2934/p5:2630/p7:1124` | 4104 | INVALID (NO_FRAMES_CAPTURED) |
| 6 | 578 | 578 | 100.0% | 99.0% | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 8.16±0.26 | 0.00 | 36.5→37.5 | +2.977 | 86.8 | `p0:2233/p2:3115/p5:2939/p7:2865` | 4088 | INVALID (NO_FRAMES_CAPTURED) |
| 4 | 680 | 680 | 100.0% | 99.0% | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 9.22±0.40 | 0.00 | 37.0→37.2 | +0.774 | 89.2 | `p0:1826/p2:2833/p5:2731/p7:1347` | 4059 | INVALID (NO_FRAMES_CAPTURED) |
| 2 | 770 | NA | NA | NA | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 0.00±0.00 | 0.00 | 0.0→0.0 | +0.000 | 0.0 | `NA` | NA | INVALID (ADB command failed (shell su -c 'mkdir -p /data/misc/perfetto-traces && printf '"'"'%s'"'"' YnVmZmVyczogewogIHNpemVfa2I6IDY1NTM2CiAgZmlsbF9wb2xpY3k6IFJJTkdfQlVGRkVSCn0KZGF0YV9zb3VyY2VzOiB7CiAgY29uZmlnIHsKICAgIG5hbWU6ICJhbmRyb2lkLnN1cmZhY2VmbGluZ2VyLmZyYW1ldGltZWxpbmUiCiAgfQp9CmRhdGFfc291cmNlczogewogIGNvbmZpZyB7CiAgICBuYW1lOiAibGludXguZnRyYWNlIgogICAgZnRyYWNlX2NvbmZpZyB7CiAgICAgIGZ0cmFjZV9ldmVudHM6ICJwb3dlci9jcHVfZnJlcXVlbmN5IgogICAgICBmdHJhY2VfZXZlbnRzOiAicG93ZXIvZ3B1X2ZyZXF1ZW5jeSIKICAgICAgZnRyYWNlX2V2ZW50czogImtnc2wva2dzbF9wd3JsZXZlbCIKICAgICAgZnRyYWNlX2V2ZW50czogInRoZXJtYWwvdGhlcm1hbF90ZW1wZXJhdHVyZSIKICAgICAgYnVmZmVyX3NpemVfa2I6IDE2Mzg0CiAgICAgIGRyYWluX3BlcmlvZF9tczogMjUwCiAgICB9CiAgfQp9CmR1cmF0aW9uX21zOiAzNTAwMAp3cml0ZV9pbnRvX2ZpbGU6IHRydWUKZmlsZV93cml0ZV9wZXJpb2RfbXM6IDI1MDAK | base64 -d | /system/bin/perfetto --txt -c - -o /data/misc/perfetto-traces/k70p_trace_1795789420919_9908.pftrace && chmod 644 /data/misc/perfetto-traces/k70p_trace_1795789420919_9908.pftrace'): Warning: No PTY. CTRL+C won't gracefully stop the trace. If you are running perfetto via adb shell, use the -tt arg (adb shell -t perfetto ...) or consider using the helper script tools/record_android_trace from the Perfetto repository.

[034.412]    perfetto_cmd.cc:1149 Connected to the Perfetto traced service, TTL: 35s) |
| 1 | 834 | NA | NA | NA | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 0.00±0.00 | 0.00 | 0.0→0.0 | +0.000 | 0.0 | `NA` | NA | INVALID (ADB command failed (shell su -c 'mkdir -p /data/misc/perfetto-traces && printf '"'"'%s'"'"' YnVmZmVyczogewogIHNpemVfa2I6IDY1NTM2CiAgZmlsbF9wb2xpY3k6IFJJTkdfQlVGRkVSCn0KZGF0YV9zb3VyY2VzOiB7CiAgY29uZmlnIHsKICAgIG5hbWU6ICJhbmRyb2lkLnN1cmZhY2VmbGluZ2VyLmZyYW1ldGltZWxpbmUiCiAgfQp9CmRhdGFfc291cmNlczogewogIGNvbmZpZyB7CiAgICBuYW1lOiAibGludXguZnRyYWNlIgogICAgZnRyYWNlX2NvbmZpZyB7CiAgICAgIGZ0cmFjZV9ldmVudHM6ICJwb3dlci9jcHVfZnJlcXVlbmN5IgogICAgICBmdHJhY2VfZXZlbnRzOiAicG93ZXIvZ3B1X2ZyZXF1ZW5jeSIKICAgICAgZnRyYWNlX2V2ZW50czogImtnc2wva2dzbF9wd3JsZXZlbCIKICAgICAgZnRyYWNlX2V2ZW50czogInRoZXJtYWwvdGhlcm1hbF90ZW1wZXJhdHVyZSIKICAgICAgYnVmZmVyX3NpemVfa2I6IDE2Mzg0CiAgICAgIGRyYWluX3BlcmlvZF9tczogMjUwCiAgICB9CiAgfQp9CmR1cmF0aW9uX21zOiAzNTAwMAp3cml0ZV9pbnRvX2ZpbGU6IHRydWUKZmlsZV93cml0ZV9wZXJpb2RfbXM6IDI1MDAK | base64 -d | /system/bin/perfetto --txt -c - -o /data/misc/perfetto-traces/k70p_trace_1795789431484_9908.pftrace && chmod 644 /data/misc/perfetto-traces/k70p_trace_1795789431484_9908.pftrace'): Warning: No PTY. CTRL+C won't gracefully stop the trace. If you are running perfetto via adb shell, use the -tt arg (adb shell -t perfetto ...) or consider using the helper script tools/record_android_trace from the Perfetto repository.

[045.029]    perfetto_cmd.cc:1149 Connected to the Perfetto traced service, TTL: 35s) |
| 0 | 903 | NA | NA | NA | NA | 0.00 | 0.00 | 0.00 | 0.00 | 0.000 | 0.00±0.00 | 0.00 | 0.0→0.0 | +0.000 | 0.0 | `NA` | NA | INVALID (ADB command failed (shell su -c 'mkdir -p /data/misc/perfetto-traces && printf '"'"'%s'"'"' YnVmZmVyczogewogIHNpemVfa2I6IDY1NTM2CiAgZmlsbF9wb2xpY3k6IFJJTkdfQlVGRkVSCn0KZGF0YV9zb3VyY2VzOiB7CiAgY29uZmlnIHsKICAgIG5hbWU6ICJhbmRyb2lkLnN1cmZhY2VmbGluZ2VyLmZyYW1ldGltZWxpbmUiCiAgfQp9CmRhdGFfc291cmNlczogewogIGNvbmZpZyB7CiAgICBuYW1lOiAibGludXguZnRyYWNlIgogICAgZnRyYWNlX2NvbmZpZyB7CiAgICAgIGZ0cmFjZV9ldmVudHM6ICJwb3dlci9jcHVfZnJlcXVlbmN5IgogICAgICBmdHJhY2VfZXZlbnRzOiAicG93ZXIvZ3B1X2ZyZXF1ZW5jeSIKICAgICAgZnRyYWNlX2V2ZW50czogImtnc2wva2dzbF9wd3JsZXZlbCIKICAgICAgZnRyYWNlX2V2ZW50czogInRoZXJtYWwvdGhlcm1hbF90ZW1wZXJhdHVyZSIKICAgICAgYnVmZmVyX3NpemVfa2I6IDE2Mzg0CiAgICAgIGRyYWluX3BlcmlvZF9tczogMjUwCiAgICB9CiAgfQp9CmR1cmF0aW9uX21zOiAzNTAwMAp3cml0ZV9pbnRvX2ZpbGU6IHRydWUKZmlsZV93cml0ZV9wZXJpb2RfbXM6IDI1MDAK | base64 -d | /system/bin/perfetto --txt -c - -o /data/misc/perfetto-traces/k70p_trace_1795789691070_9908.pftrace && chmod 644 /data/misc/perfetto-traces/k70p_trace_1795789691070_9908.pftrace'): Warning: No PTY. CTRL+C won't gracefully stop the trace. If you are running perfetto via adb shell, use the -tt arg (adb shell -t perfetto ...) or consider using the helper script tools/record_android_trace from the Perfetto repository.

[304.570]    perfetto_cmd.cc:1149 Connected to the Perfetto traced service, TTL: 35s) |

### dmesg Faults & Warnings
- None detected (`dmesg` clean across all swept levels).

### Preliminary V/F Knee & bus_min Analysis
- No stable V/F knee identified.
- No `bus_min` power anomalies detected.

## 3. Stock Baseline

- **Avg FPS:** `0.00` | **1% Low:** `0.00` | **0.1% Low:** `0.00` | **P99:** `0.00 ms` | **CV:** `0.000`
- **Power:** `2.09±0.00 W` | **T_batt:** `35.6→35.7°C` | **dT/dt:** `-0.269°C/min` | **Override:** `0.0%`
