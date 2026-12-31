import ctypes
import math
from types import SimpleNamespace

import pytest

from tracarbon import TracarbonException
from tracarbon import UsageType
from tracarbon.exceptions import HardwareNoGPUDetectedException
from tracarbon.hardwares import WindowsEnergyConsumption
from tracarbon.hardwares import WindowsPowerInfo
from tracarbon.hardwares import windows_power
from tracarbon.hardwares.gpu import NvidiaGPU


def _mock_sources(mocker, *, energy=None, battery=None, nvidia=None):
    """Mock every power source the Windows sensor reads."""
    mocker.patch.object(WindowsPowerInfo, "get_energy_meter_joules", return_value=energy)
    battery_mock = mocker.patch.object(WindowsPowerInfo, "get_battery_discharge_watts", return_value=battery)
    no_gpu = HardwareNoGPUDetectedException("no GPU")
    mocker.patch.object(
        NvidiaGPU, "get_gpu_power_usage", return_value=nvidia, side_effect=None if nvidia is not None else no_gpu
    )
    return battery_mock


def _sensor(counters, at=100.0):
    sensor = WindowsEnergyConsumption()
    sensor._energy_joules, sensor._energy_read_at = counters, at
    return sensor


def _fake_powrprof(rate_milliwatts=-25_000, battery_present=1, status=0, ac_on_line=0):
    """Stand in for powrprof.dll, writing the battery state the OS would report."""
    library = SimpleNamespace()

    def call_nt_power_information(level, input_buffer, input_length, output_buffer, output_length):
        state = ctypes.cast(output_buffer, ctypes.POINTER(windows_power._SystemBatteryState)).contents
        state.battery_present, state.ac_on_line = battery_present, ac_on_line
        state.rate = rate_milliwatts & 0xFFFFFFFF
        return status

    library.CallNtPowerInformation = call_nt_power_information
    return library


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        (
            [
                ("RAPL_Package0_PKG", 1_000_000_000_000.0),
                ("RAPL_Package0_PP0", 200_000_000_000.0),
                ("RAPL_Package0_PP1", 250_000_000_000.0),
                ("RAPL_Package0_DRAM", 100_000_000_000.0),
                ("RAPL_Package1_PKG", 500_000_000_000.0),
                ("_Total", 9_000_000_000_000.0),
            ],
            {
                UsageType.CPU: pytest.approx(5400.0),
                UsageType.GPU: pytest.approx(900.0),
                UsageType.MEMORY: pytest.approx(360.0),
            },
        ),
        ([("RAPL_Package0_PKG", 0.0), ("RAPL_Package0_PP1", -5.0), ("RAPL_Package0_DRAM", math.nan)], None),
        (None, None),
    ],
    ids=["domains", "unmetered", "no-counter-set"],
)
def test_energy_meter_converts_picowatt_hours_and_classifies_rapl_domains(mocker, readings, expected):
    mocker.patch.object(WindowsPowerInfo, "_read_counter", return_value=readings)

    assert WindowsPowerInfo.get_energy_meter_joules() == expected


@pytest.mark.parametrize(
    ("rate_milliwatts", "battery_present", "status", "ac_on_line", "expected"),
    [
        (-25_000, 1, 0, 0, 25.0),
        (3_349, 1, 0, 0, None),
        (-2_000_000, 1, 0, 0, None),
        (-25_000, 0, 0, 0, None),
        (-25_000, 1, 5, 0, None),
        (-25_000, 1, 0, 1, None),
    ],
    ids=["discharging", "charging", "implausible", "no-battery", "api-failure", "external-power"],
)
def test_battery_state_api_reads_the_signed_discharge_rate_as_watts(
    mocker, rate_milliwatts, battery_present, status, ac_on_line, expected
):
    library = _fake_powrprof(rate_milliwatts, battery_present, status, ac_on_line)
    mocker.patch.object(windows_power, "_load_library", return_value=library)

    assert WindowsPowerInfo.get_battery_discharge_watts() == expected


async def test_windows_measures_processor_components_and_host_from_the_energy_meter(mocker):
    _mock_sources(
        mocker,
        energy={UsageType.CPU: 1060.0, UsageType.GPU: 210.0, UsageType.MEMORY: 506.0},
        nvidia=100.0,
    )
    mocker.patch("tracarbon.hardwares.sensors.time.monotonic", return_value=102.0)
    sensor = _sensor({UsageType.CPU: 1000.0, UsageType.GPU: 200.0, UsageType.MEMORY: 500.0})

    energy = await sensor.get_energy_usage()

    assert energy.cpu_energy_usage == pytest.approx(30.0)
    assert energy.memory_energy_usage == pytest.approx(3.0)
    assert energy.gpu_energy_usage == pytest.approx(105.0)
    # Package plus memory is the host, and the discrete GPU is added on top.
    assert energy.host_energy_usage == pytest.approx(133.0)
    # NVIDIA is sampled as a rate, so only CPU and memory have measured intervals.
    assert energy.interval_joules == {
        UsageType.CPU: pytest.approx(60.0),
        UsageType.MEMORY: pytest.approx(6.0),
    }


async def test_windows_prefers_processor_power_over_battery_for_host_power(mocker):
    battery = _mock_sources(
        mocker,
        energy={UsageType.CPU: 1060.0, UsageType.GPU: 210.0, UsageType.MEMORY: 506.0},
        battery=55.0,
        nvidia=25.0,
    )
    mocker.patch("tracarbon.hardwares.sensors.time.monotonic", return_value=102.0)
    sensor = _sensor({UsageType.CPU: 1000.0, UsageType.GPU: 200.0, UsageType.MEMORY: 500.0})

    energy = await sensor.get_energy_usage()

    # Package, memory and the discrete GPU add up; the battery is not consulted and not added.
    assert energy.host_energy_usage == pytest.approx(58.0)
    assert energy.gpu_energy_usage == pytest.approx(30.0)
    battery.assert_not_called()


async def test_windows_falls_back_to_battery_discharge_for_host_power(mocker):
    _mock_sources(mocker, battery=42.0)

    energy = await WindowsEnergyConsumption().get_energy_usage()

    assert energy.host_energy_usage == 42.0
    assert (energy.cpu_energy_usage, energy.memory_energy_usage, energy.gpu_energy_usage) == (None, None, None)
    assert energy.interval_joules == {}


async def test_windows_raises_when_no_power_source_is_available(mocker):
    _mock_sources(mocker)

    with pytest.raises(TracarbonException, match="No Windows power source"):
        await WindowsEnergyConsumption().get_energy_usage()


async def test_windows_first_reading_opens_a_short_counter_window(mocker):
    mocker.patch.object(
        WindowsPowerInfo,
        "get_energy_meter_joules",
        side_effect=[{UsageType.CPU: 100.0}, {UsageType.CPU: 160.0}],
    )
    joules, watts = await WindowsEnergyConsumption()._read_processor_energy()

    assert joules == {UsageType.CPU: pytest.approx(60.0)}
    assert watts[UsageType.CPU] > 0
