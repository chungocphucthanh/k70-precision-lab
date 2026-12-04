"""K70P Precision Tuning Lab core package."""

from __future__ import annotations

__version__ = "1.0.0"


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


__all__ = [
    "__version__",
    "K70PLabError",
    "AdbConnectionError",
    "PreflightError",
    "SensorReadError",
    "SafetyAbortError",
    "GpuFaultError",
]
