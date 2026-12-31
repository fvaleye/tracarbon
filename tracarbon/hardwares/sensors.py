import asyncio
import bisect
import contextlib
import csv
import importlib.resources
import math
import os
import signal
import struct
import time
from abc import ABC
from abc import abstractmethod
from enum import Enum
from typing import Any

from loguru import logger
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import PrivateAttr

from tracarbon.exceptions import AWSSensorException
from tracarbon.exceptions import AzureSensorException
from tracarbon.exceptions import GCPSensorException
from tracarbon.exceptions import HardwareNoGPUDetectedException
from tracarbon.exceptions import TracarbonException
from tracarbon.hardwares.amd_rapl import AMDRAPL
from tracarbon.hardwares.cloud_providers import AWS
from tracarbon.hardwares.cloud_providers import GCP
from tracarbon.hardwares.cloud_providers import Azure
from tracarbon.hardwares.cloud_providers import CloudProviders
from tracarbon.hardwares.energy import EnergyUsage
from tracarbon.hardwares.energy import UsageType
from tracarbon.hardwares.gpu import AMDGPU
from tracarbon.hardwares.gpu import KILLED_PROBE_WAIT_SECONDS
from tracarbon.hardwares.gpu import PROBE_TIMEOUT_SECONDS
from tracarbon.hardwares.gpu import AppleSiliconPowerMetrics
from tracarbon.hardwares.gpu import GPUInfo
from tracarbon.hardwares.gpu import NvidiaGPU
from tracarbon.hardwares.hardware import HardwareInfo
from tracarbon.hardwares.ioreport import IOReportEnergy
from tracarbon.hardwares.rapl import RAPL
from tracarbon.hardwares.windows_power import WindowsPowerInfo

_MAX_PLAUSIBLE_MAC_POWER_IN_WATTS = 1_000
_WINDOWS_FIRST_INTERVAL_SECONDS = 0.1

__all__ = [
    "Sensor",
    "EnergyConsumption",
    "MacEnergyConsumption",
    "LinuxEnergyConsumption",
    "WindowsEnergyConsumption",
    "AWSEC2EnergyConsumption",
    "CloudEnergyConsumption",
    "GCPEnergyConsumption",
    "AzureEnergyConsumption",
    "RAPL",
    "AMDRAPL",
    "EnergyUsage",
    "HardwareInfo",
    "GPUInfo",
    "AppleSiliconPowerMetrics",
]


class _SensorBackend(Enum):
    IOREPORT = "IOReport"
    POWERMETRICS = "powermetrics"
    IOREG = "ioreg"
    IOREG_SYSTEM = "ioreg SystemPower"
    IOREG_ADAPTER = "ioreg AdapterPower"
    IOREG_SYSTEM_LOAD = "ioreg SystemLoad"
    INTEL_RAPL = "intel_rapl"
    AMD_RAPL = "amd_rapl"
    GPU = "gpu"


class Sensor(ABC, BaseModel):
    """
    The Sensor contract.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @abstractmethod
    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage in watt.

        :return: the generated energy usage.
        """
        pass


class EnergyConsumption(Sensor):
    """
    A sensor to calculate the energy consumption.

    A counter reading covers the time since the sensor's previous reading. The generators of one exporter can share a
    sensor, because each collection reads it once; give any other reader its own sensor.
    """

    init: bool = False

    @staticmethod
    def from_platform(
        platform: str = HardwareInfo.get_platform(),
    ) -> "EnergyConsumption":
        """
        Get the energy consumption from the local platform or cloud provider.

        :return: the Energy Consumption
        """
        # Cloud Providers
        cloud_provider = CloudProviders.auto_detect()
        if cloud_provider:
            if isinstance(cloud_provider, AWS):
                return AWSEC2EnergyConsumption(instance_type=cloud_provider.instance_type)
            if isinstance(cloud_provider, GCP):
                return GCPEnergyConsumption(instance_type=cloud_provider.instance_type)
            if isinstance(cloud_provider, Azure):
                return AzureEnergyConsumption(instance_type=cloud_provider.instance_type)

        # Platform
        if platform == "Darwin":
            return MacEnergyConsumption()
        if platform == "Linux":
            return LinuxEnergyConsumption()
        if platform == "Windows":
            return WindowsEnergyConsumption()
        raise TracarbonException(f"This {platform} hardware is not yet implemented.")

    def reset(self) -> None:
        """Start the next reading's interval at that reading, leaving out the time before it."""

    @abstractmethod
    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage.

        :return: the generated energy usage.
        """
        pass


class MacEnergyConsumption(EnergyConsumption):
    """
    Energy Consumption of a Mac in watts.

    Reads the IOReport energy counters on Apple Silicon, which give the energy of an interval
    rather than a power reading held over it, need no elevated privileges and cover the GPU, plus
    CPU, memory and ANE when available.

    Falls back to powermetrics, which measures the same components but has to be run as root, and
    then to the system power ioreg reports. That last one is the power of the whole machine rather
    than of the chip, and the battery only refreshes it every few tens of seconds, so it does not
    follow what the machine computes and is a last resort.
    """

    shell_command: str = """ioreg -rw0 -a -c AppleSmartBattery | plutil -extract '0.BatteryData.SystemPower' raw -"""
    adapter_shell_command: str = (
        """ioreg -rw0 -a -c AppleSmartBattery | plutil -extract '0.BatteryData.AdapterPower' raw -"""
    )
    system_load_shell_command: str = (
        """ioreg -rw0 -a -c AppleSmartBattery | plutil -extract '0.PowerTelemetryData.SystemLoad' raw -"""
    )
    _active_sensor: _SensorBackend | None = None
    _ioreport: IOReportEnergy | None = None

    def reset(self) -> None:
        if self._ioreport is not None:
            self._ioreport.close()
            self._ioreport = None

    @staticmethod
    def _ioreg_power_in_watts(result: bytes) -> float | None:
        try:
            reported_power = result.decode().strip()
            if any(marker in reported_power for marker in (".", "e", "E")):
                watts = float(reported_power)
            else:
                # Integers are either milliwatts or the raw bits of a float in watts.
                raw_power = int(reported_power)
                if raw_power <= _MAX_PLAUSIBLE_MAC_POWER_IN_WATTS * 1000:
                    watts = raw_power / 1000
                else:
                    watts = struct.unpack("!f", struct.pack("!I", raw_power))[0]
        except (UnicodeDecodeError, ValueError, OverflowError, struct.error):
            return None
        return watts if 0 <= watts <= _MAX_PLAUSIBLE_MAC_POWER_IN_WATTS else None

    async def _read_energy_counters(self) -> EnergyUsage | None:
        """
        Read the energy Apple Silicon counted since the previous measurement.

        :return: the energy usage, or None on hardware that counts no energy
        """
        if self._ioreport is None:
            if not IOReportEnergy.is_available():
                return None
            try:
                self._ioreport = IOReportEnergy()
            except Exception as exception:
                logger.debug(f"The energy counters could not be subscribed to: {exception}")
                self._ioreport = None
                return None
        try:
            energy_usage = await self._ioreport.get_energy_report()
        except Exception as exception:
            # Reading them goes through a private framework, so the fallbacks below are what
            # anything unexpected coming back out of it should reach.
            logger.debug(f"The energy counters could not be read: {exception}")
            return None
        if energy_usage.host_energy_usage is not None and self._active_sensor is not _SensorBackend.IOREPORT:
            logger.info("Using the IOReport energy counters for energy measurement (CPU + GPU + memory + ANE)")
            self._active_sensor = _SensorBackend.IOREPORT
        return energy_usage

    @staticmethod
    async def _read_power(shell_command: str) -> float | None:
        """
        Read a power value in watts from ioreg.

        :param shell_command: the command reading one key of the battery data
        :return: the power in watts, or None if the hardware reports no such key
        :raises asyncio.TimeoutError: if ioreg does not answer within PROBE_TIMEOUT_SECONDS
        """
        creation = asyncio.create_task(
            asyncio.create_subprocess_shell(
                shell_command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        try:
            proc = await asyncio.shield(creation)
            result, _ = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc = await creation
            # ioreg and plutil are children of the shell, so stop the whole pipeline.
            with contextlib.suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=KILLED_PROBE_WAIT_SECONDS)
            except asyncio.TimeoutError:
                logger.debug("ioreg did not exit once killed.")
            raise
        return MacEnergyConsumption._ioreg_power_in_watts(result)

    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage.

        Tries the IOReport energy counters first, then powermetrics for the same components, then
        the system power ioreg reports for the whole machine.

        :return: the generated energy usage.
        """
        energy_usage = await self._read_energy_counters()
        if energy_usage is not None and energy_usage.host_energy_usage is not None:
            return energy_usage

        gpu_power = energy_usage.gpu_energy_usage if energy_usage is not None else None
        interval_joules = energy_usage.interval_joules if energy_usage is not None else {}
        try:
            cpu_power, powermetrics_gpu_power, ane_power = AppleSiliconPowerMetrics.get_power_breakdown()
            if cpu_power is not None:
                if self._active_sensor is not _SensorBackend.POWERMETRICS:
                    logger.info("Using powermetrics for energy measurement (CPU + GPU + ANE)")
                    self._active_sensor = _SensorBackend.POWERMETRICS
                host_power = sum(p for p in (cpu_power, powermetrics_gpu_power, ane_power) if p is not None)
                return EnergyUsage(
                    host_energy_usage=host_power,
                    cpu_energy_usage=cpu_power,
                    gpu_energy_usage=powermetrics_gpu_power,
                )
            if gpu_power is None:
                gpu_power = powermetrics_gpu_power
        except Exception:
            logger.debug("powermetrics not available, falling back to ioreg")

        return EnergyUsage(
            host_energy_usage=await self._read_system_power(),
            gpu_energy_usage=gpu_power if gpu_power is not None else GPUInfo.get_gpu_power_usage_or_none(),
            interval_joules=interval_joules,
        )

    async def _read_system_power(self) -> float | None:
        """
        Read the power of the whole machine from the first ioreg key that reports it.

        :return: the power in watts, or None if ioreg reports none
        """
        power: float | None = None
        sensor = _SensorBackend.IOREG
        failure_level = "DEBUG" if self._active_sensor is sensor else "WARNING"
        try:
            for candidate, shell_command in (
                (_SensorBackend.IOREG_SYSTEM, self.shell_command),
                (_SensorBackend.IOREG_ADAPTER, self.adapter_shell_command),
                (_SensorBackend.IOREG_SYSTEM_LOAD, self.system_load_shell_command),
            ):
                power = await self._read_power(shell_command)
                if power is not None:
                    sensor = candidate
                    break
            else:
                logger.log(failure_level, "ioreg returned no power reading, so the host power is unknown.")
        except asyncio.TimeoutError:
            logger.log(
                failure_level, f"ioreg did not answer within {PROBE_TIMEOUT_SECONDS} seconds. Host power is unknown."
            )
        if self._active_sensor is not sensor:
            logger.info(f"Using {sensor.value} for energy measurement")
            self._active_sensor = sensor
        return power


class LinuxEnergyConsumption(EnergyConsumption):
    """
    Energy Consumption of a Linux device.

    Supports both Intel and AMD processors via RAPL:
    - Intel: Uses powercap interface at /sys/class/powercap/intel-rapl
    - AMD (kernel 5.11+): Also uses powercap interface (same path as Intel)
    - AMD (older/alternative): Uses HWMON interface via amd_energy driver

    """

    rapl: RAPL = RAPL()
    amd_rapl: AMDRAPL = AMDRAPL()
    _active_sensor: _SensorBackend | None = None
    _gpu_read_at: dict[type, float] = PrivateAttr(default_factory=dict)

    def reset(self) -> None:
        self.rapl.rapl_results = {}
        self.amd_rapl.rapl_results = {}
        self._gpu_read_at.clear()

    async def _read_energy_counters(self) -> EnergyUsage:
        if self.rapl.is_rapl_compatible():
            if self._active_sensor is not _SensorBackend.INTEL_RAPL:
                logger.info("Using Intel RAPL (powercap) for energy measurement")
                self._active_sensor = _SensorBackend.INTEL_RAPL
            return await self.rapl.get_energy_report()
        if await self.amd_rapl.is_amd_rapl_compatible():
            if self._active_sensor is not _SensorBackend.AMD_RAPL:
                logger.info("Using AMD RAPL (HWMON) for energy measurement")
                self._active_sensor = _SensorBackend.AMD_RAPL
            return await self.amd_rapl.get_energy_report()
        if self._active_sensor is not _SensorBackend.GPU:
            logger.warning(
                "No readable RAPL interface found, so the host power is unknown and only the GPU is read. "
                f"Intel RAPL requires a readable {self.rapl.path}/*/energy_uj, which only root "
                "can read by default. AMD RAPL requires kernel 5.11+ or amd_energy driver."
            )
            self._active_sensor = _SensorBackend.GPU
        return EnergyUsage(host_energy_usage=None)

    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage.

        Tries sensors in order of preference:
        1. Intel RAPL (powercap), for Intel and AMD on kernel 5.11+
        2. AMD RAPL (HWMON), the fallback for AMD with the amd_energy driver

        NVIDIA power is added to the RAPL host and GPU readings. AMD power remains
        a component fallback because its CLI aggregate can include an APU's CPU.
        Without a readable RAPL counter the host is unknown and only the GPU is read.

        :return: the generated energy usage.
        """
        previous_gpu_read_at = self._gpu_read_at
        self._gpu_read_at = {}
        energy_usage = await self._read_energy_counters()
        for gpu_type in (NvidiaGPU, AMDGPU):
            try:
                gpu_power = gpu_type.get_gpu_power_usage()
            except HardwareNoGPUDetectedException as exception:
                logger.debug(f"{gpu_type.__name__} not available: {exception}")
                continue
            except Exception as exception:
                logger.opt(exception=exception).warning(f"{gpu_type.__name__} probe failed")
                continue
            if not math.isfinite(gpu_power) or gpu_power < 0.0:
                logger.warning(f"Ignoring invalid {gpu_type.__name__} power reading: {gpu_power}")
                continue
            measured_at = time.monotonic()
            gpu_joules = gpu_power * (measured_at - previous_gpu_read_at.get(gpu_type, measured_at))
            self._gpu_read_at[gpu_type] = measured_at
            if gpu_type is NvidiaGPU:
                if energy_usage.host_energy_usage is not None:
                    energy_usage.host_energy_usage += gpu_power
                if UsageType.HOST in energy_usage.interval_joules:
                    energy_usage.interval_joules[UsageType.HOST] += gpu_joules
                energy_usage.gpu_energy_usage = (energy_usage.gpu_energy_usage or 0.0) + gpu_power
                energy_usage.interval_joules[UsageType.GPU] = (
                    energy_usage.interval_joules.get(UsageType.GPU, 0.0) + gpu_joules
                )
            else:
                energy_usage.gpu_energy_usage = gpu_power
                energy_usage.interval_joules[UsageType.GPU] = gpu_joules
            break
        if self._active_sensor is _SensorBackend.GPU and energy_usage.gpu_energy_usage is None:
            raise TracarbonException(
                "No supported RAPL interface found, nor any GPU. "
                f"Intel RAPL requires {self.rapl.path}. "
                "AMD RAPL requires kernel 5.11+ or amd_energy driver."
            )
        return energy_usage


class WindowsEnergyConsumption(EnergyConsumption):
    """
    Energy Consumption of a Windows device.

    Processor power comes from the RAPL domains Windows publishes through the Energy Meter
    counters: package as CPU, uncore (the integrated GPU) as GPU and DRAM as memory. Host is the
    CPU package plus memory, as on Linux, and an NVIDIA GPU is added to the GPU and the host.
    Without Energy Meter counters, the discharge rate of a battery powering the machine is the
    host reading.
    """

    _energy_joules: dict[UsageType, float] | None = None
    _energy_read_at: float | None = None

    def reset(self) -> None:
        self._energy_joules = None
        self._energy_read_at = None

    async def _read_processor_energy(self) -> tuple[dict[UsageType, float], dict[UsageType, float]]:
        """Return the joules and average watts each processor component used since the previous reading."""
        counters = WindowsPowerInfo.get_energy_meter_joules()
        if not counters:
            self._energy_joules = None
            self._energy_read_at = None
            return {}, {}
        if self._energy_joules is None or self._energy_read_at is None:
            # The first reading opens the window. Read again shortly after so this collection still
            # reports an average instead of no measurement at all.
            self._energy_joules, self._energy_read_at = counters, time.monotonic()
            await asyncio.sleep(_WINDOWS_FIRST_INTERVAL_SECONDS)
            counters = WindowsPowerInfo.get_energy_meter_joules()
            if not counters:
                self._energy_joules = None
                self._energy_read_at = None
                return {}, {}
        read_at = time.monotonic()
        seconds = read_at - self._energy_read_at
        previous = self._energy_joules or {}
        self._energy_joules, self._energy_read_at = counters, read_at
        joules: dict[UsageType, float] = {}
        watts: dict[UsageType, float] = {}
        for usage_type, current in counters.items():
            before = previous.get(usage_type)
            # A component that appears, restarts or does not advance has no measured interval.
            if before is None or current <= before or seconds <= 0:
                continue
            joules[usage_type] = current - before
            watts[usage_type] = joules[usage_type] / seconds
        return joules, watts

    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage.

        :return: the generated energy usage.
        """
        joules, watts = await self._read_processor_energy()
        try:
            nvidia_watts: float | None = NvidiaGPU.get_gpu_power_usage()
        except HardwareNoGPUDetectedException as exception:
            logger.debug(f"NVIDIA GPU not available: {exception}")
            nvidia_watts = None
        except Exception as exception:
            logger.opt(exception=exception).warning("NVIDIA GPU probe failed")
            nvidia_watts = None
        gpu_watts = watts.get(UsageType.GPU)
        gpu_joules = joules.get(UsageType.GPU)
        if nvidia_watts is not None:
            # NVIDIA is sampled as a rate by this collection, so the processor interval no longer
            # describes the whole GPU. Consumers integrate the watts over their own interval instead.
            gpu_watts = (gpu_watts or 0.0) + nvidia_watts
            gpu_joules = None
        host_joules: float | None = None
        if watts.get(UsageType.CPU) is not None or watts.get(UsageType.MEMORY) is not None:
            host_watts: float | None = (watts.get(UsageType.CPU) or 0.0) + (watts.get(UsageType.MEMORY) or 0.0)
            host_watts += nvidia_watts or 0.0
            # A host interval cannot include NVIDIA watts read at collection time, so leave it to
            # consumers to integrate those watts when a discrete GPU is present.
            if nvidia_watts is None:
                host_joules = (joules.get(UsageType.CPU) or 0.0) + (joules.get(UsageType.MEMORY) or 0.0)
        else:
            host_watts = WindowsPowerInfo.get_battery_discharge_watts()
        if host_watts is None and gpu_watts is None:
            raise TracarbonException(
                "No Windows power source is available: the Energy Meter counters and the battery "
                "discharge rate report no usable reading, and no NVIDIA GPU was found."
            )
        interval_joules = {
            usage_type: joules[usage_type] for usage_type in (UsageType.CPU, UsageType.MEMORY) if usage_type in joules
        }
        if gpu_joules is not None:
            interval_joules[UsageType.GPU] = gpu_joules
        if host_joules is not None:
            interval_joules[UsageType.HOST] = host_joules
        energy_usage = EnergyUsage(
            host_energy_usage=host_watts,
            cpu_energy_usage=watts.get(UsageType.CPU),
            memory_energy_usage=watts.get(UsageType.MEMORY),
            gpu_energy_usage=gpu_watts,
            interval_joules=interval_joules,
        )
        logger.debug(f"The usage energy report measured on Windows is {energy_usage}.")
        return energy_usage


class AWSEC2EnergyConsumption(EnergyConsumption):
    """
    The AWS EC2 Energy Consumption.
    """

    cpu_idle: float
    cpu_at_10: float
    cpu_at_50: float
    cpu_at_100: float
    memory_idle: float
    memory_at_10: float
    memory_at_50: float
    memory_at_100: float
    has_gpu: bool
    delta_full_machine: float
    _cpu_times: Any = None

    def __init__(self, instance_type: str, **data: Any) -> None:
        resource_file = importlib.resources.files("tracarbon.hardwares.data").joinpath("aws-instances.csv")
        try:
            with resource_file.open("r", encoding="utf-8") as csvfile:
                reader = csv.reader(csvfile)
                next(reader)  # Skip header
                for row in reader:
                    if row[0] == instance_type:
                        data["cpu_idle"] = float(row[14].replace(",", "."))
                        data["cpu_at_10"] = float(row[15].replace(",", "."))
                        data["cpu_at_50"] = float(row[16].replace(",", "."))
                        data["cpu_at_100"] = float(row[17].replace(",", "."))
                        data["memory_idle"] = float(row[18].replace(",", "."))
                        data["memory_at_10"] = float(row[19].replace(",", "."))
                        data["memory_at_50"] = float(row[20].replace(",", "."))
                        data["memory_at_100"] = float(row[21].replace(",", "."))
                        data["has_gpu"] = float(row[22].replace(",", ".")) > 0
                        data["delta_full_machine"] = float(row[26].replace(",", "."))
                        super().__init__(**data)
                        return
            raise AWSSensorException(f"The AWS instance type [{instance_type}] is missing from the aws instances file.")
        except Exception as exception:
            raise AWSSensorException(exception) from exception

    @staticmethod
    def _watts_at(cpu_usage: float, watts: tuple[float, float, float, float]) -> float:
        """Interpolate watts between the dataset's CPU load levels."""
        cpu_loads = (0.0, 10.0, 50.0, 100.0)
        upper = min(bisect.bisect_left(cpu_loads, cpu_usage, lo=1), len(cpu_loads) - 1)
        share = (cpu_usage - cpu_loads[upper - 1]) / (cpu_loads[upper] - cpu_loads[upper - 1])
        return watts[upper - 1] * (1 - share) + watts[upper] * share

    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage.

        :return: the generated energy usage.
        """
        cpu_usage, self._cpu_times = HardwareInfo.get_cpu_usage_since(since=self._cpu_times)
        cpu_watts = self._watts_at(cpu_usage, (self.cpu_idle, self.cpu_at_10, self.cpu_at_50, self.cpu_at_100))
        logger.debug(f"CPU: {cpu_watts}W")

        memory_watts = self._watts_at(
            cpu_usage, (self.memory_idle, self.memory_at_10, self.memory_at_50, self.memory_at_100)
        )
        logger.debug(f"Memory: {memory_watts}W")

        gpu_watts = 0.0
        if self.has_gpu:
            gpu_watts = GPUInfo.get_gpu_power_usage_or_none()
            logger.debug(f"GPU: {gpu_watts}W")

        total_watts = cpu_watts + memory_watts + (gpu_watts or 0.0) + self.delta_full_machine
        logger.debug(f"Total including the delta of the full machine: {total_watts}W")
        return EnergyUsage(
            host_energy_usage=total_watts,
            cpu_energy_usage=cpu_watts,
            memory_energy_usage=memory_watts,
            gpu_energy_usage=gpu_watts,
        )


class CloudEnergyConsumption(EnergyConsumption):
    """
    Base class for cloud provider energy consumption.
    Uses linear interpolation between min and max watts based on CPU usage.
    """

    min_watts: float
    max_watts: float
    vcpus: float
    memory_gb: float
    _cpu_times: Any = None

    @classmethod
    def _get_csv_filename(cls) -> str:
        """Get the CSV filename for this cloud provider."""
        raise NotImplementedError

    @classmethod
    def _get_provider_name(cls) -> str:
        """Get the provider name for logging."""
        raise NotImplementedError

    @classmethod
    def _get_exception_class(cls) -> type[Exception]:
        """Get the exception class for this cloud provider."""
        raise NotImplementedError

    @staticmethod
    def _normalize_instance_type(instance_type: str) -> str:
        return instance_type.casefold()

    def __init__(self, instance_type: str, **data: Any) -> None:
        resource_file = importlib.resources.files("tracarbon.hardwares.data").joinpath(self._get_csv_filename())
        exception_class = self._get_exception_class()
        provider_name = self._get_provider_name()
        instance_key = self._normalize_instance_type(instance_type)
        try:
            with resource_file.open("r", encoding="utf-8") as csvfile:
                reader = csv.reader(csvfile)
                next(reader)  # Skip header
                for row in reader:
                    if row[0].casefold() == instance_key:
                        data["vcpus"] = float(row[1])
                        data["memory_gb"] = float(row[2])
                        data["min_watts"] = float(row[3])
                        data["max_watts"] = float(row[4])
                        super().__init__(**data)
                        return
            raise exception_class(
                f"The {provider_name} instance type [{instance_type}] "
                f"is missing from the {provider_name.lower()} instances file."
            )
        except exception_class:
            raise
        except Exception as exception:
            raise exception_class(exception) from exception

    async def get_energy_usage(self) -> EnergyUsage:
        """
        Run the sensor and generate energy usage using linear interpolation.

        :return: the generated energy usage.
        """
        provider_name = self._get_provider_name()
        cpu_usage, self._cpu_times = HardwareInfo.get_cpu_usage_since(since=self._cpu_times)
        cpu_usage /= 100.0

        cpu_watts = self.min_watts + (self.max_watts - self.min_watts) * cpu_usage
        logger.debug(f"{provider_name} CPU: {cpu_watts:.2f}W (usage: {cpu_usage * 100:.1f}%)")

        gpu_watts = GPUInfo.get_gpu_power_usage_or_none() or 0.0
        if gpu_watts > 0:
            logger.debug(f"{provider_name} GPU: {gpu_watts:.2f}W")

        total_watts = cpu_watts + gpu_watts
        logger.debug(f"{provider_name} Total: {total_watts:.2f}W")

        return EnergyUsage(
            host_energy_usage=total_watts,
            cpu_energy_usage=cpu_watts,
            gpu_energy_usage=gpu_watts if gpu_watts > 0 else None,
        )


class GCPEnergyConsumption(CloudEnergyConsumption):
    """The GCP Compute Engine Energy Consumption."""

    @classmethod
    def _get_csv_filename(cls) -> str:
        return "gcp-instances.csv"

    @classmethod
    def _get_provider_name(cls) -> str:
        return "GCP"

    @classmethod
    def _get_exception_class(cls) -> type[Exception]:
        return GCPSensorException

    def __init__(self, instance_type: str, **data: Any) -> None:
        super().__init__(instance_type=instance_type, **data)


class AzureEnergyConsumption(CloudEnergyConsumption):
    """The Azure VM Energy Consumption."""

    @classmethod
    def _get_csv_filename(cls) -> str:
        return "azure-instances.csv"

    @classmethod
    def _get_provider_name(cls) -> str:
        return "Azure"

    @classmethod
    def _get_exception_class(cls) -> type[Exception]:
        return AzureSensorException

    @staticmethod
    def _normalize_instance_type(instance_type: str) -> str:
        return instance_type.casefold().removeprefix("standard_").replace("_", " ")

    def __init__(self, instance_type: str, **data: Any) -> None:
        super().__init__(instance_type=instance_type, **data)
