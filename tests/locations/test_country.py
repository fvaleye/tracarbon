import asyncio
import importlib.resources
import json
import re
from datetime import date
from urllib.parse import parse_qs
from urllib.parse import urlparse

import pytest
from pytest_mock import MockerFixture

from tracarbon.exceptions import CountryIsMissing
from tracarbon.hardwares.cloud_providers import AWS
from tracarbon.hardwares.cloud_providers import GCP
from tracarbon.hardwares.cloud_providers import Azure
from tracarbon.hardwares.cloud_providers import CloudProviders
from tracarbon.locations import CarbonIntensityMetadata
from tracarbon.locations import CarbonIntensitySource
from tracarbon.locations import Country
from tracarbon.locations import EmissionFactorType

API_URLS = {
    CarbonIntensitySource.CO2SignalAPI: "https://api.co2signal.com/v1/latest?countryCode=",
    CarbonIntensitySource.ElectricityMapsAPI: "https://api.electricitymaps.com/v4/carbon-intensity/latest",
}
ELECTRICITY_MAPS_V5_URL = "https://api.electricitymaps.com/v5/carbon-intensity/actuals/latest"


def _api_country(source: CarbonIntensitySource, *, name: str = "FR") -> Country:
    return Country(name=name, co2signal_api_key="API_KEY", co2signal_url=API_URLS[source], co2g_kwh_source=source)


@pytest.mark.parametrize("source", API_URLS)
def test_carbon_intensity_cache_expires_across_event_loops(
    mocker: MockerFixture, source: CarbonIntensitySource
) -> None:
    clock = mocker.patch("time.monotonic", return_value=1000.0)
    request = mocker.patch.object(Country, "request", return_value={"carbonIntensity": 100.0})
    country = _api_country(source)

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
    request.side_effect = asyncio.TimeoutError("api failed")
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
async def test_configuration_change_disables_cached_fallback(mocker: MockerFixture, changed_field: str) -> None:
    request = mocker.patch.object(
        Country,
        "request",
        side_effect=[{"carbonIntensity": 100.0}, asyncio.TimeoutError("api failed"), {"carbonIntensity": 0}],
    )
    country = _api_country(CarbonIntensitySource.CO2SignalAPI)
    assert await country.get_latest_co2g_kwh() == 100.0

    setattr(country, changed_field, "changed")
    with pytest.raises(asyncio.TimeoutError, match="api failed"):
        await country.get_latest_co2g_kwh()

    assert await country.get_latest_co2g_kwh() == 0.0
    assert request.await_count == 3


async def test_co2_signal_reads_the_country_and_nested_timestamp(mocker: MockerFixture) -> None:
    country = _api_country(CarbonIntensitySource.CO2SignalAPI, name="fr")
    co2_expected = 51.1
    measured_at = "2017-02-09T08:30:00.000Z"
    response = {"countryCode": "FR", "data": {"carbonIntensity": co2_expected, "datetime": measured_at}}
    mocker.patch.object(Country, "request", return_value=response)

    result = await country.get_latest_co2g_kwh()

    assert result == country.co2g_kwh == co2_expected
    assert country.carbon_intensity_metadata.zone == "FR"
    assert country.carbon_intensity_metadata.datetime == measured_at


async def test_co2_signal_preserves_estimate_details_from_flat_responses(mocker: MockerFixture) -> None:
    country = _api_country(CarbonIntensitySource.CO2SignalAPI, name="fr")
    co2_expected = 83
    estimation_method = "TIME_SLICER_AVERAGE"
    response = {
        "zone": "FR",
        "carbonIntensity": co2_expected,
        "emissionFactorType": "lifecycle",
        "isEstimated": True,
        "estimationMethod": estimation_method,
    }
    mocker.patch.object(Country, "request", return_value=response)

    result = await country.get_latest_co2g_kwh()

    assert result == country.co2g_kwh == co2_expected
    assert country.carbon_intensity_metadata.is_estimated is True
    assert country.carbon_intensity_metadata.estimation_method == estimation_method
    assert country.carbon_intensity_metadata.emission_factor_type == EmissionFactorType.LIFECYCLE


async def test_local_reading_needs_no_api_key() -> None:
    co2_expected = 51.1
    country = Country(name="fr", co2signal_api_key="", co2g_kwh=co2_expected)

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.carbon_intensity_metadata == CarbonIntensityMetadata(zone="fr", co2g_kwh=co2_expected)


async def test_electricity_maps_requests_lifecycle_factors_by_default(mocker: MockerFixture) -> None:
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)
    co2_expected = 67.0
    response = {
        "zone": "FR",
        "carbonIntensity": co2_expected,
        "datetime": "2025-01-15T12:00:00.000Z",
        "updatedAt": "2025-01-15T11:51:02.892Z",
        "emissionFactorType": "lifecycle",
        "isEstimated": False,
        "estimationMethod": None,
    }
    request = mocker.patch.object(Country, "request", return_value=response)

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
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


async def test_electricity_maps_v5_uses_the_explicit_zone_on_cloud_hosts(mocker: MockerFixture) -> None:
    mocker.patch.object(
        CloudProviders, "auto_detect", return_value=AWS(region_name="eu-west-1", instance_type="m5.large")
    )
    zone = "DK-DK2"
    country = Country.get_location(
        co2signal_api_key="API_KEY", co2signal_url=ELECTRICITY_MAPS_V5_URL, country_code_alpha_iso_2=zone
    )
    value = 129.47
    measured_at = "2026-11-30T08:15:00.000Z"
    response = {
        "zone": zone,
        "unit": "gCO₂eq/kWh",
        "emissionFactorType": "lifecycle",
        "data": {"value": value, "datetime": measured_at, "isEstimated": True},
    }
    request = mocker.patch.object(Country, "request", return_value=response)

    result = await country.get_latest_co2g_kwh()

    assert result == country.co2g_kwh == value
    assert country.carbon_intensity_metadata == CarbonIntensityMetadata(
        source=CarbonIntensitySource.ElectricityMapsAPI,
        co2g_kwh=value,
        zone=zone,
        emission_factor_type=EmissionFactorType.LIFECYCLE,
        datetime=measured_at,
        is_estimated=True,
    )
    assert parse_qs(urlparse(request.call_args.kwargs["url"]).query) == {
        "emissionFactorType": ["lifecycle"],
        "zone": [zone],
    }


@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param({"zone": "DE"}, id="wrong-zone"),
        pytest.param({"emissionFactorType": "direct"}, id="wrong-factor"),
        pytest.param({"unit": "MW"}, id="wrong-unit"),
        pytest.param({"zone": None}, id="missing-zone"),
        pytest.param({"emissionFactorType": None}, id="missing-factor"),
        pytest.param({"data": None}, id="missing-data"),
        pytest.param({"zone": "DE", "data": {"value": 92, "data": {"carbonIntensity": 999}}}, id="nested-zone-bypass"),
    ],
)
async def test_invalid_v5_reading_uses_the_fallback(mocker: MockerFixture, invalid: dict[str, object]) -> None:
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)
    country.co2signal_url = ELECTRICITY_MAPS_V5_URL
    country.co2g_kwh = 0
    response = {"zone": "FR", "emissionFactorType": "lifecycle", "unit": "gCO₂eq/kWh", "data": {"value": 999}}
    mocker.patch.object(Country, "request", return_value=response | invalid)

    result = await country.get_latest_co2g_kwh()

    assert result == 0
    assert country.carbon_intensity_metadata.fallback_used


def test_electricity_maps_v5_requires_an_explicit_zone(mocker: MockerFixture) -> None:
    mocker.patch.object(CloudProviders, "auto_detect", return_value=None)
    mocker.patch.object(Country, "get_current_country", return_value="FR")

    with pytest.raises(CountryIsMissing, match="v5"):
        Country.get_location(co2signal_api_key="API_KEY", co2signal_url=ELECTRICITY_MAPS_V5_URL)


async def test_null_metadata_defaults_to_the_requested_zone_and_factor(mocker: MockerFixture) -> None:
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)
    country.emission_factor_type = EmissionFactorType.DIRECT
    co2_expected = 42.0
    response = {"carbonIntensity": co2_expected, "zone": None, "emissionFactorType": None}
    request = mocker.patch.object(Country, "request", return_value=response)

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.carbon_intensity_metadata.zone == "FR"
    assert country.carbon_intensity_metadata.emission_factor_type == EmissionFactorType.DIRECT
    assert parse_qs(urlparse(request.call_args.kwargs["url"]).query)["emissionFactorType"] == ["direct"]


async def test_first_request_failure_marks_the_supplied_reading_as_a_fallback(mocker: MockerFixture) -> None:
    co2_expected = 74.0
    mocker.patch.object(Country, "request", side_effect=asyncio.TimeoutError("api failed"))
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)
    country.co2g_kwh = co2_expected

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
        {"carbonIntensity": 999.0, "emissionFactorType": "direct"},
        {"carbonIntensity": 999.0, "zone": "DE"},
        {"carbonIntensity": "NaN"},
        {"carbonIntensity": "Infinity"},
        {"carbonIntensity": False},
    ],
    ids=["wrong-factor", "wrong-zone", "nan", "infinity", "boolean"],
)
async def test_invalid_refresh_keeps_the_last_reading(mocker: MockerFixture, response: dict[str, object]) -> None:
    clock = mocker.patch("time.monotonic", return_value=1000.0)
    last_reading = {"carbonIntensity": 74.0, "zone": "FR", "datetime": "2025-01-15T12:00:00.000Z"}
    mocker.patch.object(Country, "request", side_effect=[last_reading, response])
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI, name="fr")
    previous = await country.get_latest_co2g_kwh()
    metadata = country.carbon_intensity_metadata
    clock.return_value += 3600

    result = await country.get_latest_co2g_kwh()

    assert result == previous
    assert country.carbon_intensity_metadata == metadata.model_copy(update={"fallback_used": True})


async def test_restored_api_reading_is_not_used_as_a_fallback(mocker: MockerFixture) -> None:
    mocker.patch.object(Country, "request", side_effect=[{"carbonIntensity": 42}, asyncio.TimeoutError("api failed")])
    country = _api_country(CarbonIntensitySource.CO2SignalAPI)
    await country.get_latest_co2g_kwh()
    restored = Country.model_validate(country.model_dump())

    with pytest.raises(asyncio.TimeoutError, match="api failed"):
        await restored.get_latest_co2g_kwh()


def test_country_rejects_a_nonfinite_carbon_intensity() -> None:
    with pytest.raises(ValueError):
        Country(name="FR", co2g_kwh=float("nan"))


async def test_unexpected_error_is_raised_instead_of_falling_back(mocker: MockerFixture) -> None:
    mocker.patch.object(Country, "request", side_effect=RuntimeError("unexpected"))
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)
    country.co2g_kwh = 74.0

    with pytest.raises(RuntimeError, match="unexpected"):
        await country.get_latest_co2g_kwh()


@pytest.mark.parametrize(
    "response",
    [{"carbonIntensity": 999.0, "emissionFactorType": "invalid"}, {"data": None}, {}],
    ids=["invalid-metadata", "missing-payload", "missing-value"],
)
async def test_invalid_first_reading_is_retried_immediately(mocker: MockerFixture, response: dict[str, object]) -> None:
    co2_expected = 42.0
    mocker.patch.object(Country, "request", side_effect=[response, {"carbonIntensity": co2_expected}])
    country = _api_country(CarbonIntensitySource.ElectricityMapsAPI)

    with pytest.raises(ValueError):
        await country.get_latest_co2g_kwh()

    assert country.co2g_kwh is None
    assert await country.get_latest_co2g_kwh() == co2_expected


async def test_data_center_lookup_uses_the_returned_grid_zone(mocker: MockerFixture) -> None:
    co2_expected = 35.0
    grid_zone = "IE"
    request = mocker.patch.object(Country, "request", return_value={"carbonIntensity": co2_expected, "zone": grid_zone})
    country = Country(
        name="AWS(eu-west-1)",
        co2signal_api_key="API_KEY",
        co2signal_url=API_URLS[CarbonIntensitySource.ElectricityMapsAPI],
        co2g_kwh_source=CarbonIntensitySource.ElectricityMapsAPI,
        emission_factor_type=EmissionFactorType.LIFECYCLE,
        data_center_provider="aws",
        data_center_region="eu-west-1",
    )

    result = await country.get_latest_co2g_kwh()

    assert result == co2_expected
    assert country.carbon_intensity_metadata.zone == grid_zone
    assert parse_qs(urlparse(request.call_args.kwargs["url"]).query) == {
        "dataCenterProvider": ["aws"],
        "dataCenterRegion": ["eu-west-1"],
        "emissionFactorType": ["lifecycle"],
    }


def test_get_location_detects_electricity_maps_api():
    country = Country.get_location(
        co2signal_api_key="API_KEY",
        co2signal_url=API_URLS[CarbonIntensitySource.ElectricityMapsAPI],
        country_code_alpha_iso_2="FR",
        emission_factor_type="lifecycle",
    )

    assert country.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI
    assert country.emission_factor_type == EmissionFactorType.LIFECYCLE


def test_get_location_without_api_key_uses_bundled_file(mocker, caplog):
    mocker.patch.object(CloudProviders, "auto_detect", return_value=None)

    country = Country.get_location(
        co2signal_api_key="",
        co2signal_url=API_URLS[CarbonIntensitySource.ElectricityMapsAPI],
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
        co2signal_url=API_URLS[CarbonIntensitySource.ElectricityMapsAPI],
        emission_factor_type="lifecycle",
    )

    assert country.name == country_name
    assert country.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI
    assert country.data_center_provider == data_center_provider
    assert country.data_center_region == cloud_provider.region_name


@pytest.mark.parametrize(
    ("cloud_provider", "name"),
    [
        (AWS(region_name="eu-west-1", instance_type="m5.large"), "AWS(eu-west-1)"),
        (GCP(region_name="europe-west1", instance_type="n2-standard-4"), "GCP(europe-west1)"),
    ],
)
def test_get_location_prefers_a_listed_cloud_region_to_the_country(mocker, cloud_provider, name):
    mocker.patch.object(CloudProviders, "auto_detect", return_value=cloud_provider)

    assert Country.get_location(country_code_alpha_iso_2="fr").name == name


def test_get_location_uses_the_country_when_the_cloud_region_is_not_listed(mocker, caplog):
    mocker.patch.object(
        CloudProviders, "auto_detect", return_value=AWS(region_name="eu-nowhere-1", instance_type="m5.large")
    )

    country = Country.get_location(country_code_alpha_iso_2="fr")

    assert country.name == "fr"
    assert "eu-nowhere-1" in caplog.text


def test_get_location_detects_co2signal_api():
    country = Country.get_location(
        co2signal_api_key="API_KEY",
        co2signal_url=API_URLS[CarbonIntensitySource.CO2SignalAPI],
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
