import asyncio
import importlib.resources
import json
import re
from datetime import date
from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest
from pytest_mock import MockerFixture

from tracarbon.hardwares.cloud_providers import AWS
from tracarbon.hardwares.cloud_providers import GCP
from tracarbon.hardwares.cloud_providers import Azure
from tracarbon.hardwares.cloud_providers import CloudProviders
from tracarbon.locations import CarbonIntensityMetadata
from tracarbon.locations import CarbonIntensitySource
from tracarbon.locations import Country
from tracarbon.locations.location import EmissionFactorType


@pytest.mark.parametrize("source", [CarbonIntensitySource.CO2SignalAPI, CarbonIntensitySource.ElectricityMapsAPI])
def test_carbon_intensity_cache_expires_across_event_loops(mocker, source):
    clock = mocker.patch("time.monotonic", return_value=1000.0)
    request = mocker.patch.object(Country, "request", return_value={"carbonIntensity": 100.0})
    country = Country(
        name="cache-expiry",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=source,
        co2g_kwh=100.0,
        carbon_intensity_metadata=CarbonIntensityMetadata(
            source=source,
            co2g_kwh=100.0,
            zone="cache-expiry",
            emission_factor_type=(
                EmissionFactorType.LIFECYCLE if source == CarbonIntensitySource.ElectricityMapsAPI else None
            ),
        ),
    )

    assert asyncio.run(country.get_latest_co2g_kwh()) == 100.0
    request.return_value = {"carbonIntensity": 200.0, "datetime": "2025-01-15T12:00:00.000Z"}
    clock.return_value = 4599.0
    assert asyncio.run(country.get_latest_co2g_kwh()) == 100.0
    assert request.await_count == 1

    clock.return_value = 4600.0
    assert asyncio.run(country.get_latest_co2g_kwh()) == 200.0
    assert request.await_count == 2
    assert country.carbon_intensity_metadata.co2g_kwh == 200.0
    successful_metadata = country.carbon_intensity_metadata

    clock.return_value = 8200.0
    request.side_effect = RuntimeError("api failed")
    assert asyncio.run(country.get_latest_co2g_kwh()) == 200.0
    assert request.await_count == 3
    assert country.carbon_intensity_metadata == successful_metadata.model_copy(update={"fallback_used": True})
    clock.return_value = 8259.0
    assert asyncio.run(country.get_latest_co2g_kwh()) == 200.0
    assert request.await_count == 3

    clock.return_value = 8260.0
    request.side_effect = None
    request.return_value = {"carbonIntensity": 300.0}
    assert asyncio.run(country.get_latest_co2g_kwh()) == 300.0
    assert request.await_count == 4
    assert not country.carbon_intensity_metadata.fallback_used


@pytest.mark.parametrize("changed_field", ["name", "co2signal_api_key"])
def test_carbon_intensity_cache_respects_configuration_changes(mocker: MockerFixture, changed_field: str) -> None:
    request = mocker.patch.object(
        Country, "request", side_effect=[{"carbonIntensity": 100.0}, RuntimeError("api failed"), {"carbonIntensity": 0}]
    )
    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2g_kwh_source=CarbonIntensitySource.CO2SignalAPI,
    )
    assert asyncio.run(country.get_latest_co2g_kwh()) == 100.0
    assert asyncio.run(country.get_latest_co2g_kwh()) == 100.0
    assert request.await_count == 1

    setattr(country, changed_field, "changed")
    with pytest.raises(RuntimeError, match="api failed"):
        asyncio.run(country.get_latest_co2g_kwh())

    assert asyncio.run(country.get_latest_co2g_kwh()) == 0.0
    assert request.await_count == 3


async def test_france_location_should_return_latest_known(mocker: MockerFixture) -> None:
    co2_expected = 51.1
    response = {
        "countryCode": "FR",
        "data": {
            "carbonIntensity": co2_expected,
            "datetime": "2017-02-09T08:30:00.000Z",
            "fossilFuelPercentage": 12.028887656434616,
        },
        "status": "ok",
        "units": {"carbonIntensity": "gCO2eq/kWh"},
    }
    mocker.patch.object(Country, "request", return_value=response)
    co2signal_api_key = "API_KEY"

    country = Country(
        name="fr",
        co2signal_api_key=co2signal_api_key,
        co2g_kwh_source=CarbonIntensitySource.CO2SignalAPI,
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.name == "fr"
    assert country.co2g_kwh == co2_expected
    assert country.co2g_kwh_source == CarbonIntensitySource.CO2SignalAPI
    assert country.carbon_intensity_metadata.zone == "FR"


async def test_france_location_with_recent_api_versions_should_return_latest_known(
    mocker,
):
    co2_expected = 83
    response = {
        "zone": "FR",
        "carbonIntensity": co2_expected,
        "datetime": "2023-03-20T17:00:00.000Z",
        "updatedAt": "2023-03-20T16:51:02.892Z",
        "createdAt": "2023-03-17T17:54:01.319Z",
        "emissionFactorType": "lifecycle",
        "isEstimated": True,
        "estimationMethod": "TIME_SLICER_AVERAGE",
    }
    mocker.patch.object(Country, "request", return_value=response)
    co2signal_api_key = "API_KEY"

    country = Country(
        name="fr",
        co2signal_api_key=co2signal_api_key,
        co2g_kwh_source=CarbonIntensitySource.CO2SignalAPI,
        co2g_kwh=co2_expected,
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.name == "fr"
    assert country.co2g_kwh == co2_expected
    assert country.co2g_kwh_source == CarbonIntensitySource.CO2SignalAPI


async def test_france_location_should_return_taux_co2():
    co2_expected = 51.1
    co2signal_api_key = ""
    country = Country(co2signal_api_key=co2signal_api_key, name="fr", co2g_kwh=51.1)

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.name == "fr"
    assert country.co2g_kwh == co2_expected
    assert country.co2g_kwh_source == CarbonIntensitySource.FILE


async def test_electricity_maps_api_v4_lifecycle(mocker):
    co2_expected = 67.0
    response = {
        "zone": "FR",
        "carbonIntensity": co2_expected,
        "datetime": "2025-01-15T12:00:00.000Z",
        "updatedAt": "2025-01-15T11:51:02.892Z",
        "createdAt": "2025-01-15T11:54:01.319Z",
        "emissionFactorType": "lifecycle",
        "isEstimated": False,
        "estimationMethod": None,
    }
    request = mocker.patch.object(Country, "request", return_value=response)

    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
        emission_factor_type=EmissionFactorType.LIFECYCLE,
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI
    assert country.emission_factor_type == EmissionFactorType.LIFECYCLE
    assert country.carbon_intensity_metadata == CarbonIntensityMetadata(
        source=CarbonIntensitySource.ElectricityMapsAPI,
        co2g_kwh=co2_expected,
        zone="FR",
        datetime="2025-01-15T12:00:00.000Z",
        updated_at="2025-01-15T11:51:02.892Z",
        emission_factor_type=EmissionFactorType.LIFECYCLE,
        is_estimated=False,
        estimation_method=None,
        fallback_used=False,
    )
    parsed_url = urlparse(request.call_args.kwargs["url"])
    assert parsed_url.path == "/v4/carbon-intensity/latest"
    assert parse_qs(parsed_url.query) == {
        "emissionFactorType": ["lifecycle"],
        "zone": ["FR"],
    }


async def test_electricity_maps_api_v4_direct(mocker):
    co2_expected = 42.0
    response = {
        "zone": "FR",
        "carbonIntensity": co2_expected,
        "datetime": "2025-01-15T12:00:00.000Z",
        "updatedAt": "2025-01-15T11:51:02.892Z",
        "createdAt": "2025-01-15T11:54:01.319Z",
        "emissionFactorType": "direct",
        "isEstimated": False,
        "estimationMethod": None,
    }
    request = mocker.patch.object(Country, "request", return_value=response)

    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
        emission_factor_type=EmissionFactorType.DIRECT,
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.emission_factor_type == EmissionFactorType.DIRECT
    assert parse_qs(urlparse(request.call_args.kwargs["url"]).query)["emissionFactorType"] == ["direct"]


async def test_carbon_intensity_metadata_marks_api_fallback(mocker):
    co2_expected = 74.0
    mocker.patch.object(Country, "request", side_effect=RuntimeError("api failed"))
    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh=co2_expected,
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
        emission_factor_type=EmissionFactorType.LIFECYCLE,
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.carbon_intensity_metadata == CarbonIntensityMetadata(
        source=CarbonIntensitySource.ElectricityMapsAPI,
        co2g_kwh=co2_expected,
        zone="FR",
        emission_factor_type=EmissionFactorType.LIFECYCLE,
        fallback_used=True,
    )


@pytest.mark.parametrize(
    "response",
    [
        {"carbonIntensity": 999.0, "emissionFactorType": "invalid"},
        {"carbonIntensity": 999.0, "emissionFactorType": "direct"},
        {"carbonIntensity": 999.0, "zone": "DE"},
        {"carbonIntensity": "NaN"},
        {"carbonIntensity": "Infinity"},
        {"carbonIntensity": False},
    ],
    ids=["invalid-metadata", "wrong-factor", "wrong-zone", "nan", "infinity", "boolean"],
)
async def test_invalid_refresh_keeps_the_last_reading(mocker: MockerFixture, response: dict[str, object]) -> None:
    clock = mocker.patch("time.monotonic", return_value=1000.0)
    last_reading = {"carbonIntensity": 74.0, "zone": "FR", "datetime": "2025-01-15T12:00:00.000Z"}
    mocker.patch.object(Country, "request", side_effect=[last_reading, response])
    country = Country(
        name="fr",
        co2signal_api_key="API_KEY",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
    )
    previous = await country.get_latest_co2g_kwh()
    metadata = country.carbon_intensity_metadata
    clock.return_value += 3600

    result = await country.get_latest_co2g_kwh()

    assert result == previous
    assert country.carbon_intensity_metadata == metadata.model_copy(update={"fallback_used": True})


async def test_restored_reading_cannot_be_reused_for_another_country(mocker: MockerFixture) -> None:
    mocker.patch.object(Country, "request", side_effect=[{"carbonIntensity": 42}, RuntimeError("api failed")])
    country = Country(name="FR", co2signal_api_key="API_KEY", co2g_kwh_source=CarbonIntensitySource.CO2SignalAPI)
    await country.get_latest_co2g_kwh()
    restored = Country.model_validate(country.model_dump())
    restored.name = "DE"

    with pytest.raises(RuntimeError, match="api failed"):
        await restored.get_latest_co2g_kwh()


def test_nonfinite_carbon_intensity_cannot_seed_a_fallback() -> None:
    with pytest.raises(ValueError):
        Country(name="FR", co2g_kwh=float("nan"))


async def test_failed_refresh_does_not_log_the_response_body(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "private-response-data"
    mocker.patch.object(Country, "request", return_value={"requestId": marker, "data": {}})
    country = Country(
        name="fr", co2signal_api_key="API_KEY", co2g_kwh_source=CarbonIntensitySource.CO2SignalAPI, co2g_kwh=74.0
    )

    await country.get_latest_co2g_kwh()

    assert marker not in caplog.text


@pytest.mark.parametrize(
    "response",
    [{"carbonIntensity": 999.0, "emissionFactorType": "invalid"}, {"data": None}],
    ids=["invalid-metadata", "missing-payload"],
)
async def test_invalid_first_reading_cannot_be_used_as_a_fallback(
    mocker: MockerFixture, response: dict[str, object]
) -> None:
    mocker.patch.object(Country, "request", return_value=response)
    country = Country(name="FR", co2signal_api_key="API_KEY", co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI)

    with pytest.raises(ValueError):
        await country.get_latest_co2g_kwh()

    assert country.co2g_kwh is None


async def test_carbon_intensity_api_failure_without_fallback_raises(mocker):
    mocker.patch.object(Country, "request", side_effect=RuntimeError("api failed"))
    country = Country(
        name="FR",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
    )

    with pytest.raises(RuntimeError, match="api failed"):
        await country.get_latest_co2g_kwh()


async def test_electricity_maps_api_v4_data_center(mocker):
    co2_expected = 35.0
    request = mocker.patch.object(Country, "request", return_value={"carbonIntensity": co2_expected, "zone": "IE"})

    country = Country(
        name="AWS(eu-west-1)",
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
        emission_factor_type=EmissionFactorType.LIFECYCLE,
        data_center_provider="aws",
        data_center_region="eu-west-1",
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.carbon_intensity_metadata.zone == "IE"
    assert parse_qs(urlparse(request.call_args.kwargs["url"]).query) == {
        "dataCenterProvider": ["aws"],
        "dataCenterRegion": ["eu-west-1"],
        "emissionFactorType": ["lifecycle"],
    }


def test_get_location_detects_electricity_maps_api():
    country = Country.get_location(
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        country_code_alpha_iso_2="FR",
        emission_factor_type="lifecycle",
    )

    assert country.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI
    assert country.emission_factor_type == EmissionFactorType.LIFECYCLE


def test_get_location_without_api_key_uses_bundled_file(mocker, caplog):
    mocker.patch.object(CloudProviders, "auto_detect", return_value=None)

    country = Country.get_location(
        co2signal_api_key="",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        country_code_alpha_iso_2="FR",
    )

    assert country.name == "fr"
    assert country.co2g_kwh == 41.44
    assert country.co2g_kwh_source == CarbonIntensitySource.FILE
    assert "lifecycle emission factors" not in caplog.text


@pytest.mark.parametrize(
    "country_code_alpha_iso_2",
    "at be bg cy cz de dk ee es fi fr gb gr hr hu ie it lt lu lv mt nl pl pt ro se si sk".split()
    + ["us", "in", "br", "jp", "ch", "no"],
)
def test_get_location_without_api_key_resolves_countries_worldwide(mocker, country_code_alpha_iso_2):
    mocker.patch.object(CloudProviders, "auto_detect", return_value=None)

    country = Country.get_location(country_code_alpha_iso_2=country_code_alpha_iso_2)

    assert country.name == country_code_alpha_iso_2
    assert country.co2g_kwh_source == CarbonIntensitySource.FILE
    assert country.co2g_kwh is not None and country.co2g_kwh > 0


def test_get_location_without_api_key_warns_that_direct_emission_factors_are_unavailable(mocker, caplog):
    mocker.patch.object(CloudProviders, "auto_detect", return_value=None)

    country = Country.get_location(country_code_alpha_iso_2="fr", emission_factor_type="direct")

    assert "The bundled carbon intensity only has lifecycle emission factors" in caplog.text
    assert country.carbon_intensity_metadata.emission_factor_type == EmissionFactorType.LIFECYCLE


async def test_bundled_country_keeps_its_carbon_intensity_metadata_when_refreshed():
    country = Country.from_file("fr")

    await country.get_latest_co2g_kwh()

    assert country.carbon_intensity_metadata == CarbonIntensityMetadata(
        source=CarbonIntensitySource.FILE,
        co2g_kwh=41.44,
        zone="fr",
        datetime="2025",
        updated_at="2026-06-30",
        emission_factor_type=EmissionFactorType.LIFECYCLE,
    )


@pytest.mark.parametrize(
    ("cloud_provider", "data_center_provider", "country_name"),
    [
        (AWS(region_name="eu-west-1", instance_type="m5.large"), "aws", "AWS(eu-west-1)"),
        (GCP(region_name="europe-west1", instance_type="n2-standard-4"), "gcp", "GCP(europe-west1)"),
        (Azure(region_name="eastus", instance_type="Standard_D2s_v3"), "azure", "Azure(eastus)"),
    ],
)
def test_get_location_uses_electricity_maps_data_center_for_cloud(
    mocker,
    cloud_provider,
    data_center_provider,
    country_name,
):
    mocker.patch.object(
        CloudProviders,
        "auto_detect",
        return_value=cloud_provider,
    )

    country = Country.get_location(
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.electricitymaps.com/v4/carbon-intensity/latest",
        emission_factor_type="lifecycle",
    )

    assert country.name == country_name
    assert country.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI
    assert country.data_center_provider == data_center_provider
    assert country.data_center_region == cloud_provider.region_name


def test_get_location_detects_co2signal_api():
    country = Country.get_location(
        co2signal_api_key="API_KEY",
        co2signal_url="https://api.co2signal.com/v1/latest?countryCode=",
        country_code_alpha_iso_2="FR",
    )

    assert country.co2g_kwh_source == CarbonIntensitySource.CO2SignalAPI


def test_bundled_carbon_intensity_lists_200_plus_attributed_countries_with_plausible_values():
    bundled_file = importlib.resources.files("tracarbon.locations.data").joinpath("co2-emission-intensity.json")
    carbon_intensity = json.loads(bundled_file.read_text(encoding="utf-8"))
    countries = carbon_intensity["countries"]
    names = [country["name"] for country in countries]

    assert all(carbon_intensity[key] for key in ("source", "license", "modifications", "url", "updated_at"))
    assert len(set(names)) == len(names) >= 200
    assert all(re.fullmatch("[a-z]{2}", name) for name in names)
    assert all(0 < country["co2g_kwh"] <= 1500 for country in countries)
    assert all(1990 <= country["year"] <= date.today().year for country in countries)
