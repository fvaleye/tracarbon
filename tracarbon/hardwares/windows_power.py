"""Read power from the interfaces Windows already provides for it.

The Energy Meter counters publish processor RAPL domains, and a battery powering the machine
reports the rate at which it draws from it. Each is optional; readers return None when the
counter set or API is unavailable.
"""

import ctypes
import math
import os
from typing import Any

from loguru import logger

from tracarbon.hardwares.energy import UsageType

__all__ = [
    "WindowsPowerInfo",
]

_ENERGY_METER_ENERGY = r"\Energy Meter(*)\Energy"
_PDH_FMT_DOUBLE = 0x00000200
_PDH_MORE_DATA = 0x800007D2
_PDH_VALID_STATUSES = (0, 1)  # PDH_CSTATUS_VALID_DATA and PDH_CSTATUS_NEW_DATA
# Energy Meter "Energy" is cumulative picowatt-hours: 1 pWh = 3600 s * 1e-12 W = 3.6e-9 J.
# The battery state Rate is a signed milliwatt value: positive charging, negative discharging.
_JOULES_PER_PICOWATT_HOUR = 3.6e-9
_MILLIWATTS_PER_WATT = 1000.0
_MAX_PLAUSIBLE_POWER_WATTS = 1000.0
_SYSTEM_BATTERY_STATE = 5  # power information level for CallNtPowerInformation
# Windows names RAPL domains RAPL_Package0_PKG, ..._PP0, ..._PP1 and ..._DRAM. As with Linux,
# package is CPU, uncore (PP1) the integrated GPU and DRAM the memory (ADR 0002). Cores lie
# inside the package, and _Total and PSys repeat other domains, so they are left out.
_RAPL_COMPONENTS = {"PKG": UsageType.CPU, "PP1": UsageType.GPU, "DRAM": UsageType.MEMORY}


class _PdhCounterValue(ctypes.Structure):
    # PDH_FMT_COUNTERVALUE: the status DWORD, then the union holding the formatted double.
    _fields_ = [("status", ctypes.c_uint32), ("double", ctypes.c_double)]


class _PdhCounterItem(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("value", _PdhCounterValue)]


class _SystemBatteryState(ctypes.Structure):
    _fields_ = [
        ("ac_on_line", ctypes.c_ubyte),
        ("battery_present", ctypes.c_ubyte),
        ("charging", ctypes.c_ubyte),
        ("discharging", ctypes.c_ubyte),
        ("spare", ctypes.c_ubyte * 3),
        ("max_capacity", ctypes.c_uint32),
        ("remaining_capacity", ctypes.c_uint32),
        ("rate", ctypes.c_uint32),
        ("estimated_time", ctypes.c_uint32),
        ("default_alert1", ctypes.c_uint32),
        ("default_alert2", ctypes.c_uint32),
    ]


def _load_library(name: str) -> Any | None:
    """Load a Windows library, or return None on another system or when it is missing."""
    win_dll = getattr(ctypes, "WinDLL", None)
    if os.name != "nt" or win_dll is None:
        return None
    try:
        return win_dll(name)
    except OSError as exception:
        logger.debug(f"The Windows library {name} could not be loaded: {exception}")
        return None


def _processor_joules(readings: list[tuple[str, float]]) -> dict[UsageType, float]:
    """Convert cumulative Energy Meter picowatt-hours into joules by measured component."""
    joules: dict[UsageType, float] = {}
    for instance, picowatt_hours in readings:
        component = _RAPL_COMPONENTS.get(instance.upper().rsplit("_", 1)[-1])
        if component is None or not math.isfinite(picowatt_hours) or picowatt_hours <= 0:
            continue
        joules[component] = joules.get(component, 0.0) + picowatt_hours * _JOULES_PER_PICOWATT_HOUR
    return joules


def _battery_discharge_watts(rate_milliwatts: int) -> float | None:
    """Convert a signed battery rate in milliwatts into the machine's watts while discharging."""
    # A positive rate means charging and a negative rate means discharging. Only the latter is
    # power the machine draws; the API cannot say how much it draws while charging.
    if rate_milliwatts >= 0:
        return None
    watts = -rate_milliwatts / _MILLIWATTS_PER_WATT
    return watts if 0 < watts <= _MAX_PLAUSIBLE_POWER_WATTS else None


class WindowsPowerInfo:
    @staticmethod
    def _read_counter(path: str) -> list[tuple[str, float]] | None:
        """Read every valid instance of one PDH counter, or return None when it is unavailable."""
        pdh = _load_library("pdh")
        if pdh is None:
            return None
        try:
            pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_void_p,
            ]
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            query = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                return None
            try:
                counter = ctypes.c_void_p()
                if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) != 0:
                    return None
                if pdh.PdhCollectQueryData(query) != 0:
                    return None
                size = ctypes.c_uint32()
                count = ctypes.c_uint32()
                status = pdh.PdhGetFormattedCounterArrayW(
                    counter, _PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None
                )
                if (status & 0xFFFFFFFF) != _PDH_MORE_DATA or size.value == 0:
                    return None
                buffer = ctypes.create_string_buffer(size.value)
                status = pdh.PdhGetFormattedCounterArrayW(
                    counter, _PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buffer
                )
                if status != 0:
                    return None
                items = ctypes.cast(buffer, ctypes.POINTER(_PdhCounterItem))
                return [
                    (items[index].name, items[index].value.double)
                    for index in range(count.value)
                    if items[index].value.status in _PDH_VALID_STATUSES and math.isfinite(items[index].value.double)
                ]
            finally:
                pdh.PdhCloseQuery(query)
        except (OSError, AttributeError, ValueError) as exception:
            logger.debug(f"The Windows performance counter {path} could not be read: {exception}")
            return None

    @classmethod
    def get_energy_meter_joules(cls) -> dict[UsageType, float] | None:
        """Return cumulative processor energy in joules by measured RAPL component, or None if unavailable."""
        readings = cls._read_counter(_ENERGY_METER_ENERGY)
        if not readings:
            return None
        return _processor_joules(readings) or None

    @staticmethod
    def get_battery_discharge_watts() -> float | None:
        """Return the watts a battery powering the machine discharges at, or None when it is not."""
        powrprof = _load_library("powrprof")
        if powrprof is None:
            return None
        try:
            powrprof.CallNtPowerInformation.argtypes = [
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            powrprof.CallNtPowerInformation.restype = ctypes.c_int32
            state = _SystemBatteryState()
            status = powrprof.CallNtPowerInformation(
                _SYSTEM_BATTERY_STATE, None, 0, ctypes.pointer(state), ctypes.sizeof(state)
            )
        except (OSError, AttributeError, ValueError) as exception:
            logger.debug(f"The Windows battery state could not be read: {exception}")
            return None
        if status != 0 or not state.battery_present:
            return None
        # On external power a negative rate can be only the battery's share of the draw, not the
        # whole machine's. It is a host reading only while the battery powers the machine.
        if state.ac_on_line:
            return None
        return _battery_discharge_watts(ctypes.c_int32(state.rate).value)
