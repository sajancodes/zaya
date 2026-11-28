"""
System Monitor — background metric checks with voice alert support.
Zero subprocess calls on all platforms — uses ctypes/pynvml/psutil/wmi only.
"""
import ctypes
import platform
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning, message=r".*pynvml.*deprecated.*")

import psutil

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

DEFAULT_THRESHOLDS = {
    "cpu":  90.0,
    "ram":  90.0,
    "temp": 85.0,
    "gpu":  95.0,
}

_COOLDOWN   = 300
_CPU_STREAK = 3

# ── NVML DLL cache (Windows: nvml.dll, Linux: libnvidia-ml.so.1) ─────────────
_nvml_lib: object = None
_nvml_ok:  object = None   # None=untested  True=works  False=failed (retry later)
_NVML_RETRY_MIN = 60.0
_NVML_RETRY_MAX = 600.0
_nvml_backoff  = _NVML_RETRY_MIN
_nvml_retry_at = 0.0


def _nvml_fail() -> None:
    """Mark NVML unavailable temporarily; a driver may appear later."""
    global _nvml_lib, _nvml_ok, _nvml_backoff, _nvml_retry_at
    _nvml_lib = None
    _nvml_ok = False
    _nvml_retry_at = time.monotonic() + _nvml_backoff
    _nvml_backoff = min(_NVML_RETRY_MAX, _nvml_backoff * 2)


def _nvml_succeed() -> None:
    global _nvml_ok, _nvml_backoff
    _nvml_ok = True
    _nvml_backoff = _NVML_RETRY_MIN


def _nvml_gpu() -> float:
    """GPU utilisation via NVML — zero subprocess on all platforms."""
    global _nvml_lib, _nvml_ok
    # A driver/library can be absent at startup and installed (or become
    # initialisable) later. Retry with exponential backoff instead of latching
    # a one-way "unavailable" flag for the life of the process.
    if _nvml_ok is False and time.monotonic() < _nvml_retry_at:
        return -1.0
    try:
        class _Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        if _nvml_lib is None:
            if _OS == "Windows":
                candidates = ("nvml", r"C:\Windows\System32\nvml.dll")
                _load = ctypes.WinDLL
            else:
                candidates = (
                    "libnvidia-ml.so.1",
                    "libnvidia-ml.so",
                    "libnvidia-ml.dylib",
                )
                _load = ctypes.CDLL
            for name in candidates:
                try:
                    lib = _load(name)
                    lib.nvmlInit_v2()
                    _nvml_lib = lib
                    break
                except Exception:
                    continue

        if _nvml_lib is None:
            _nvml_fail()
            return -1.0

        dev = ctypes.c_void_p()
        _nvml_lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
        u = _Util()
        _nvml_lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(u))
        _nvml_succeed()
        return float(u.gpu)
    except Exception:
        _nvml_fail()
        return -1.0


_pynvml_inited = False
_wmi_client = None

def _get_gpu_usage() -> float:
    global _pynvml_inited
    try:
        import pynvml  # type: ignore
        if not _pynvml_inited:
            pynvml.nvmlInit()
            _pynvml_inited = True
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        return float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)
    except Exception:
        pass

    return _nvml_gpu()


def _get_cpu_temp() -> float:
    # psutil — works on Linux; occasionally Windows with proper drivers
    try:
        temps = psutil.sensors_temperatures()
        for name in ["coretemp", "k10temp", "cpu_thermal", "acpitz",
                     "cpu-thermal", "zenpower", "it8688"]:
            if name in temps and temps[name]:
                return temps[name][0].current
        for entries in temps.values():
            if entries:
                return entries[0].current
    except Exception:
        pass

    # Windows: wmi module (pure Python COM, zero subprocess)
    if _OS == "Windows":
        global _wmi_client
        try:
            import wmi  # type: ignore
            if _wmi_client is None:
                _wmi_client = wmi.WMI(namespace="root/wmi")
            tz = _wmi_client.MSAcpi_ThermalZoneTemperature()
            if tz:
                return (tz[0].CurrentTemperature / 10.0) - 273.15
        except Exception:
            _wmi_client = None

    return -1.0


def get_system_status() -> dict:
    """Snapshot of current system metrics for the system_status tool."""
    cpu  = psutil.cpu_percent(interval=0.2)
    ram  = psutil.virtual_memory()
    temp = _get_cpu_temp()
    gpu  = _get_gpu_usage()

    boot_time   = psutil.boot_time()
    uptime_secs = time.time() - boot_time
    uptime_h    = int(uptime_secs // 3600)
    uptime_m    = int((uptime_secs % 3600) // 60)

    batt_info = None
    try:
        batt = psutil.sensors_battery()
        if batt is not None:
            batt_info = {
                "percent": int(batt.percent),
                "power_plugged": bool(batt.power_plugged),
                "secs_left": int(batt.secsleft) if batt.secsleft > 0 else None,
            }
    except Exception:
        pass

    return {
        "cpu_percent":      round(cpu, 1),
        "ram_percent":      round(ram.percent, 1),
        "ram_used_gb":      round(ram.used   / 1024 ** 3, 1),
        "ram_total_gb":     round(ram.total  / 1024 ** 3, 1),
        "cpu_temp_c":       round(temp, 1) if temp > 0 else None,
        "gpu_percent":      round(gpu,  1) if gpu  >= 0 else None,
        "uptime":           f"{uptime_h}h {uptime_m}m",
        "process_count":    len(psutil.pids()),
        "battery":          batt_info,
        "battery_percent":  batt_info["percent"] if batt_info else None,
        "battery_plugged":  batt_info["power_plugged"] if batt_info else None,
    }


class SystemMonitor:
    """
    Stateful monitor — cooldown state persists across session reconnections.
    Call check() periodically; returns a [SYSTEM_ALERT] string or None.
    """

    def __init__(self, thresholds: dict | None = None):
        self.thresholds   = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
        self._last_alert: dict[str, float] = {}
        self._cpu_streak  = 0

    def _can_alert(self, key: str) -> bool:
        return (time.monotonic() - self._last_alert.get(key, 0)) > _COOLDOWN

    def _record(self, key: str):
        self._last_alert[key] = time.monotonic()

    def check(self) -> str | None:
        try:
            cpu  = psutil.cpu_percent(interval=None)
            ram  = psutil.virtual_memory().percent
            temp = _get_cpu_temp()
            gpu  = _get_gpu_usage()
        except Exception:
            return None

        alerts: list[str] = []

        if cpu >= self.thresholds["cpu"]:
            self._cpu_streak += 1
            if self._cpu_streak >= _CPU_STREAK and self._can_alert("cpu"):
                top_proc_msg = ""
                try:
                    from core.diagnostics import diagnose_bottleneck
                    diag = diagnose_bottleneck(top_n=1)
                    if diag.status == "success" and diag.data.get("top_cpu_processes"):
                        top_p = diag.data["top_cpu_processes"][0]
                        top_proc_msg = f" Offending process: {top_p['label']} ({top_p['cpu_percent']}% CPU)."
                except Exception:
                    pass
                alerts.append(
                    f"[SYSTEM_ALERT] CPU usage has been critically high ({cpu:.0f}%) "
                    f"for several seconds.{top_proc_msg} Warn the user in their language and suggest "
                    "closing heavy applications."
                )
                self._record("cpu")
                self._cpu_streak = 0
        else:
            self._cpu_streak = 0

        if ram >= self.thresholds["ram"] and self._can_alert("ram"):
            top_ram_msg = ""
            try:
                from core.diagnostics import diagnose_bottleneck
                diag = diagnose_bottleneck(top_n=1)
                if diag.status == "success" and diag.data.get("top_memory_processes"):
                    top_m = diag.data["top_memory_processes"][0]
                    top_ram_msg = f" Offending process: {top_m['label']} ({top_m['memory_percent']}% RAM)."
            except Exception:
                pass
            alerts.append(
                f"[SYSTEM_ALERT] RAM is at {ram:.0f}% — nearly exhausted.{top_ram_msg} "
                "Warn the user in their language and suggest freeing memory."
            )
            self._record("ram")

        if temp > 0 and temp >= self.thresholds["temp"] and self._can_alert("temp"):
            alerts.append(
                f"[SYSTEM_ALERT] CPU temperature is {temp:.0f}°C — above the safe limit. "
                "Warn the user in their language and advise reducing system load "
                "or checking cooling."
            )
            self._record("temp")

        if gpu >= 0 and gpu >= self.thresholds["gpu"] and self._can_alert("gpu"):
            alerts.append(
                f"[SYSTEM_ALERT] GPU load is at {gpu:.0f}%. "
                "Briefly inform the user in their language."
            )
            self._record("gpu")

        return " ".join(alerts) if alerts else None
