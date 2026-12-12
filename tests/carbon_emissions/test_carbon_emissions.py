import datetime
from unittest import mock

import pytest

from tracarbon import CarbonEmission
from tracarbon import CarbonUsage
from tracarbon import CarbonUsageUnit
from tracarbon import EnergyUsage
from tracarbon import LinuxEnergyConsumption
from tracarbon import MacEnergyConsumption
from tracarbon import UsageType
from tracarbon.emissions import carbon_emissions
from tracarbon.locations import CarbonIntensityMetadata
from tracarbon.locations import CarbonIntensitySource
from tracarbon.locations import Country


def test_carbon_unit_conversion_preserves_unavailable_host():
    carbon = CarbonUsage(host_carbon_usage=None, gpu_carbon_usage=2.0)
    carbon.convert_unit(CarbonUsageUnit.CO2_MG)
    assert carbon.host_carbon_usage is None
    assert carbon.gpu_carbon_usage == 2000.0
    carbon.convert_unit(CarbonUsageUnit.CO2_G)
    assert carbon.host_carbon_usage is None
    assert carbon.gpu_carbon_usage == 2.0


def one_minute_ago() -> datetime.datetime:
    return datetime.datetime.now() - datetime.timedelta(seconds=60)


@pytest.mark.darwin
async def test_carbon_emission_should_run_to_convert_watt_hours_to_co2g_on_mac(mocker):
    co2g_per_kwh = 20.0
    carbon_usage_expected = 0.02
    energy_usage = 60.0
    energy_usage = EnergyUsage(
        host_energy_usage=energy_usage,
        cpu_energy_usage=energy_usage,
        memory_energy_usage=energy_usage,
        gpu_energy_usage=energy_usage,
    )
    name_alpha_iso_2 = "fr"
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=co2g_per_kwh)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=energy_usage)
    carbon_emission = CarbonEmission(
        location=Country(name=name_alpha_iso_2, co2g_kwh=co2g_per_kwh),
        previous_energy_consumption_time=one_minute_ago(),
    )

    co2g = await carbon_emission.get_co2_usage()

    assert round(co2g.host_carbon_usage, 3) == carbon_usage_expected
    assert round(co2g.cpu_carbon_usage, 3) == carbon_usage_expected
    assert round(co2g.memory_carbon_usage, 3) == carbon_usage_expected
    assert round(co2g.gpu_carbon_usage, 3) == carbon_usage_expected


@pytest.mark.darwin
async def test_carbon_emission_should_report_nothing_on_the_first_measurement(mocker):
    co2g_per_kwh = 20.0
    energy_usage = EnergyUsage(host_energy_usage=60.0, cpu_energy_usage=60.0)
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=co2g_per_kwh)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=energy_usage)
    carbon_emission = CarbonEmission(location=Country(name="fr", co2g_kwh=co2g_per_kwh))

    co2g = await carbon_emission.get_co2_usage()

    assert co2g.host_carbon_usage is None
    assert co2g.cpu_carbon_usage is None


@pytest.mark.linux
async def test_carbon_emission_should_run_to_convert_watt_hours_to_co2g_on_linux(
    mocker,
):
    co2g_per_kwh = 20.0
    carbon_usage_expected = 0.02
    name_alpha_iso_2 = "fr"
    energy_usage = EnergyUsage(host_energy_usage=60.0)
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=co2g_per_kwh)
    mocker.patch.object(LinuxEnergyConsumption, "get_energy_usage", return_value=energy_usage)
    carbon_emission = CarbonEmission(
        location=Country(name=name_alpha_iso_2, co2g_kwh=co2g_per_kwh),
        previous_energy_consumption_time=one_minute_ago(),
    )

    co2g = await carbon_emission.get_co2_usage()

    assert round(co2g.host_carbon_usage, 3) == carbon_usage_expected


@pytest.mark.darwin
async def test_carbon_emission_measures_a_window_a_clock_correction_cannot_reverse(mocker):
    co2g_per_kwh = 74.0
    a_minute_of_sixty_watts_in_co2g = 0.074
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=co2g_per_kwh)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=EnergyUsage(host_energy_usage=60.0))
    clock = mock.Mock()
    clock.monotonic.side_effect = [0.0, 60.0]
    mocker.patch.object(carbon_emissions, "time", clock)
    carbon_emission = CarbonEmission(location=Country(name="fr", co2g_kwh=co2g_per_kwh))
    await carbon_emission.get_co2_usage()

    class SteppedBackwards(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.now() - datetime.timedelta(minutes=1)

    with mock.patch.object(carbon_emissions, "datetime", SteppedBackwards):
        co2g = await carbon_emission.get_co2_usage()

    assert round(co2g.host_carbon_usage, 3) == a_minute_of_sixty_watts_in_co2g


@pytest.mark.darwin
async def test_carbon_emission_measures_the_window_between_the_readings(mocker):
    co2g_per_kwh = 74.0
    elapsed_seconds = 0.0
    lookup_durations = iter((5.0, 0.0))
    co2g_of_the_window_between_the_readings = 0.074

    async def a_slow_carbon_intensity_lookup() -> float:
        nonlocal elapsed_seconds
        elapsed_seconds += next(lookup_durations)
        return co2g_per_kwh

    mocker.patch.object(Country, "get_latest_co2g_kwh", side_effect=a_slow_carbon_intensity_lookup)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=EnergyUsage(host_energy_usage=60.0))
    clock = mock.Mock()
    clock.monotonic.side_effect = lambda: elapsed_seconds
    mocker.patch.object(carbon_emissions, "time", clock)
    carbon_emission = CarbonEmission(location=Country(name="fr", co2g_kwh=co2g_per_kwh))
    await carbon_emission.get_co2_usage()
    elapsed_seconds = 60.0

    co2g = await carbon_emission.get_co2_usage()

    assert round(co2g.host_carbon_usage, 3) == co2g_of_the_window_between_the_readings


def test_carbon_usage_with_type_and_conversion():
    host_carbon_usage = 12.4
    cpu_carbon_usage = 8.4
    memory_carbon_usage = 3
    gpu_carbon_usage = 1

    carbon_usage = CarbonUsage(
        host_carbon_usage=host_carbon_usage,
        cpu_carbon_usage=cpu_carbon_usage,
        memory_carbon_usage=memory_carbon_usage,
        gpu_carbon_usage=gpu_carbon_usage,
    )

    assert carbon_usage.get_carbon_usage_on_type(UsageType.HOST) == host_carbon_usage
    assert carbon_usage.get_carbon_usage_on_type(UsageType.CPU) == cpu_carbon_usage
    assert carbon_usage.get_carbon_usage_on_type(UsageType.MEMORY) == memory_carbon_usage
    assert carbon_usage.get_carbon_usage_on_type(UsageType.GPU) == gpu_carbon_usage
    assert carbon_usage.unit == CarbonUsageUnit.CO2_G

    carbon_usage.convert_unit(CarbonUsageUnit.CO2_MG)

    assert carbon_usage.get_carbon_usage_on_type(UsageType.HOST) == host_carbon_usage * 1000
    assert carbon_usage.get_carbon_usage_on_type(UsageType.CPU) == cpu_carbon_usage * 1000
    assert carbon_usage.get_carbon_usage_on_type(UsageType.MEMORY) == memory_carbon_usage * 1000
    assert carbon_usage.get_carbon_usage_on_type(UsageType.GPU) == gpu_carbon_usage * 1000
    assert carbon_usage.unit == CarbonUsageUnit.CO2_MG


@pytest.mark.parametrize("watts, carbon_intensity", [(0.0, 400.0), (100.0, 0.0)])
async def test_carbon_emission_preserves_zero_without_filling_missing_components(mocker, watts, carbon_intensity):
    mocker.patch.object(
        MacEnergyConsumption,
        "get_energy_usage",
        return_value=EnergyUsage(host_energy_usage=watts, cpu_energy_usage=watts, gpu_energy_usage=watts),
    )
    clock = mock.Mock()
    clock.monotonic.side_effect = [0.0, 60.0]
    mocker.patch.object(carbon_emissions, "time", clock)
    carbon_emission = CarbonEmission(
        location=Country(name="fr", co2g_kwh=carbon_intensity), energy_consumption=MacEnergyConsumption()
    )
    await carbon_emission.get_co2_usage()

    carbon_usage = await carbon_emission.get_co2_usage()

    assert carbon_usage.host_carbon_usage == 0.0
    assert carbon_usage.cpu_carbon_usage == 0.0
    assert carbon_usage.gpu_carbon_usage == 0.0
    assert carbon_usage.memory_carbon_usage is None


@pytest.mark.parametrize("grams, milligrams", [(0.0, 0.0), (None, None), (1.5, 1500.0)])
def test_carbon_unit_conversion_preserves_zero_and_missing_components(grams, milligrams):
    carbon_usage = CarbonUsage(cpu_carbon_usage=grams, memory_carbon_usage=grams, gpu_carbon_usage=grams)

    for unit, expected in ((CarbonUsageUnit.CO2_MG, milligrams), (CarbonUsageUnit.CO2_G, grams)):
        carbon_usage.convert_unit(unit)

        assert (carbon_usage.cpu_carbon_usage, carbon_usage.memory_carbon_usage, carbon_usage.gpu_carbon_usage) == (
            expected,
            expected,
            expected,
        )


@pytest.mark.darwin
async def test_carbon_usage_includes_carbon_intensity_metadata(mocker):
    co2g_per_kwh = 20.0
    country = Country(name="fr", co2g_kwh=co2g_per_kwh)
    mocker.patch.object(
        MacEnergyConsumption,
        "get_energy_usage",
        return_value=EnergyUsage(host_energy_usage=60.0),
    )
    carbon_emission = CarbonEmission(location=country)

    carbon_usage = await carbon_emission.get_co2_usage()

    assert carbon_usage.carbon_intensity_metadata == CarbonIntensityMetadata(
        source=CarbonIntensitySource.FILE,
        co2g_kwh=co2g_per_kwh,
        zone="fr",
    )


async def test_invalid_refresh_keeps_the_intensity_used_for_emissions_and_its_metadata_together(mocker):
    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
    )
    clock = mocker.patch("tracarbon.locations.country.time")
    clock.monotonic.return_value = 0
    mocker.patch.object(
        Country,
        "request",
        side_effect=[{"carbonIntensity": 51.1}, {"carbonIntensity": 555.0, "emissionFactorType": "invalid"}],
    )
    mocker.patch.object(
        CarbonEmission,
        "get_energy_usage",
        return_value=EnergyUsage(host_energy_usage=1.0, interval_joules={UsageType.HOST: 3600.0}),
    )
    emission = CarbonEmission(location=country)
    await country.get_latest_co2g_kwh()
    clock.monotonic.return_value = 3600

    usage = await emission.get_co2_usage()

    assert usage.carbon_intensity_metadata.fallback_used
    assert usage.carbon_intensity_metadata.co2g_kwh == 51.1
    assert usage.host_carbon_usage == pytest.approx(0.0511)


async def test_carbon_emission_leaves_out_the_window_of_a_failed_reading(mocker):
    readings = [EnergyUsage(host_energy_usage=60.0), OSError("sensor unavailable")] + [
        EnergyUsage(host_energy_usage=60.0)
    ] * 2
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", side_effect=readings)
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=74.0)
    clock = mocker.patch.object(carbon_emissions, "time")
    carbon_emission = CarbonEmission(
        location=Country(name="fr", co2g_kwh=74.0), energy_consumption=MacEnergyConsumption()
    )
    clock.monotonic.return_value = 0.0
    await carbon_emission.get_co2_usage()
    with pytest.raises(OSError, match="sensor unavailable"):
        await carbon_emission.get_co2_usage()

    clock.monotonic.return_value = 120.0
    reopened = await carbon_emission.get_co2_usage()
    clock.monotonic.return_value = 180.0
    one_minute = await carbon_emission.get_co2_usage()

    assert reopened.host_carbon_usage is None
    assert one_minute.host_carbon_usage == pytest.approx(0.074)


async def test_missing_component_reopens_only_its_own_carbon_window(mocker):
    mocker.patch.object(
        MacEnergyConsumption,
        "get_energy_usage",
        side_effect=[EnergyUsage(host_energy_usage=60, gpu_energy_usage=gpu) for gpu in (10, None, 10, 10)],
    )
    mocker.patch.object(Country, "get_latest_co2g_kwh", return_value=100)
    clock = mocker.patch.object(carbon_emissions, "time")
    sensor = CarbonEmission(location=Country(name="fr", co2g_kwh=100), energy_consumption=MacEnergyConsumption())

    reports = []
    for measured_at in (0, 60, 120, 180):
        clock.monotonic.return_value = measured_at
        reports.append(await sensor.get_co2_usage())

    assert [report.gpu_carbon_usage for report in reports[:3]] == [None, None, None]
    assert reports[3].gpu_carbon_usage == pytest.approx(10 / 60 / 1000 * 100)
    assert sum(report.host_carbon_usage or 0 for report in reports) == pytest.approx(0.3)
