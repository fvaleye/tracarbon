import asyncio
import csv
import importlib.resources
import os
import time
import warnings
from typing import Any
from urllib.parse import ParseResult
from urllib.parse import urlencode
from urllib.parse import urlparse

import orjson
import requests
from loguru import logger
from pydantic import PrivateAttr

from tracarbon.exceptions import CloudProviderRegionIsMissing
from tracarbon.exceptions import CO2SignalAPIKeyIsMissing
from tracarbon.exceptions import CountryIsMissing
from tracarbon.hardwares import AWS
from tracarbon.hardwares import GCP
from tracarbon.hardwares import Azure
from tracarbon.hardwares import CloudProviders
from tracarbon.locations.location import REQUEST_TIMEOUT_IN_SECONDS
from tracarbon.locations.location import CarbonIntensityMetadata
from tracarbon.locations.location import CarbonIntensitySource
from tracarbon.locations.location import EmissionFactorType
from tracarbon.locations.location import Location
from tracarbon.locations.location import _HiddenInRepr

__all__ = [
    "Country",
    "AWSLocation",
    "CloudLocation",
    "GCPLocation",
    "AzureLocation",
]

_READING_CACHE_SECONDS = 3600
_FALLBACK_RETRY_SECONDS = 60


def _carbon_intensity_source(api_key: str | None, endpoint: ParseResult) -> CarbonIntensitySource:
    if not api_key:
        return CarbonIntensitySource.FILE
    host = endpoint.hostname or ""
    if host == "electricitymaps.com" or host.endswith(".electricitymaps.com"):
        return CarbonIntensitySource.ElectricityMapsAPI
    return CarbonIntensitySource.CO2SignalAPI


def _is_electricity_maps_v5(source: CarbonIntensitySource, endpoint: ParseResult) -> bool:
    return source == CarbonIntensitySource.ElectricityMapsAPI and endpoint.path == "/v5/carbon-intensity/actuals/latest"


def _require_reading(data: object) -> dict[str, object]:
    if not isinstance(data, dict):
        raise ValueError("Expected an object containing the carbon intensity.")
    return data


def _parse_carbon_intensity(
    response: dict[str, object],
    *,
    url: str,
    source: CarbonIntensitySource,
    requested_zone: str | None,
    requested_factor: EmissionFactorType | None,
) -> CarbonIntensityMetadata:
    if _is_electricity_maps_v5(source, urlparse(url)):
        zone = response.get("zone")
        factor = response.get("emissionFactorType")
        if zone is None or factor is None or response.get("unit") != "gCO₂eq/kWh":
            raise ValueError("Expected a zone, emission factor, and gCO₂eq/kWh unit in the v5 response.")
        reading = _require_reading(response.get("data"))
        value = reading.get("value")
    else:
        reading = _require_reading(response.get("data", response))
        value = reading.get("carbonIntensity")
        zone = reading.get("zone")
        if zone is None:
            zone = response.get("countryCode")
        factor = reading.get("emissionFactorType")

    if isinstance(value, bool) or value is None:
        raise ValueError("carbonIntensity must be a finite number.")

    metadata = CarbonIntensityMetadata.model_validate(
        {
            "source": source,
            "co2g_kwh": value,
            "zone": zone,
            "datetime": reading.get("datetime"),
            "updated_at": reading.get("updatedAt"),
            "emission_factor_type": factor,
            "is_estimated": reading.get("isEstimated"),
            "estimation_method": reading.get("estimationMethod"),
        }
    )
    if (
        requested_zone is not None
        and metadata.zone is not None
        and metadata.zone.casefold() != requested_zone.casefold()
    ):
        raise ValueError(f"Expected zone {requested_zone}, received {metadata.zone}.")
    if requested_factor is not None and metadata.emission_factor_type not in (None, requested_factor):
        raise ValueError("Unexpected emission factor type in carbon intensity response.")
    return metadata


def _failure_reason(error: Exception) -> str:
    import aiohttp

    if isinstance(error, aiohttp.ClientResponseError):
        return f"HTTP {error.status}"
    return type(error).__name__


class Country(Location):
    """
    Country definition.

    With an API source, ``co2g_kwh`` set without ``carbon_intensity_metadata`` is the fallback until the first
    reading. A reading restored from ``model_dump()`` is not reused as a fallback.
    """

    data_center_provider: str | None = None
    data_center_region: str | None = None
    _carbon_intensity_cache_key: tuple[str, str] | None = PrivateAttr(default=None)
    _carbon_intensity_expires_at: float = PrivateAttr(default=0.0)

    def _require_co2g_kwh(self) -> float:
        if self.co2g_kwh is None:
            raise CountryIsMissing(f"No carbon intensity is available for {self.name}.")
        return self.co2g_kwh

    def _metadata_for_reading(self, co2g_kwh: float) -> CarbonIntensityMetadata:
        return CarbonIntensityMetadata(
            source=self.co2g_kwh_source,
            co2g_kwh=co2g_kwh,
            zone=self.name,
            emission_factor_type=(
                self.emission_factor_type if self.co2g_kwh_source == CarbonIntensitySource.ElectricityMapsAPI else None
            ),
        )

    def _fallback_metadata(self, cache_key: tuple[str, str]) -> CarbonIntensityMetadata | None:
        metadata = self.carbon_intensity_metadata
        if self._carbon_intensity_cache_key is None and metadata.co2g_kwh is None and self.co2g_kwh is not None:
            metadata = self._metadata_for_reading(self.co2g_kwh)
        elif self._carbon_intensity_cache_key != cache_key:
            return None
        return metadata.model_copy(update={"fallback_used": True})

    @classmethod
    def from_file(cls, country_code_alpha_iso_2: str) -> "Country":
        """
        Load a country's bundled yearly carbon intensity.

        :param country_code_alpha_iso_2: the alpha_iso_2 name of the country
        :return:
        """
        resource_file = importlib.resources.files("tracarbon.locations.data").joinpath("co2-emission-intensity.json")
        with resource_file.open("rb") as json_file:
            carbon_intensity = orjson.loads(json_file.read())
            for country in carbon_intensity["countries"]:
                if country_code_alpha_iso_2.lower() == country["name"]:
                    return cls(
                        name=country["name"],
                        co2g_kwh=country["co2g_kwh"],
                        carbon_intensity_metadata=CarbonIntensityMetadata(
                            co2g_kwh=country["co2g_kwh"],
                            zone=country["name"],
                            datetime=str(country["year"]),
                            updated_at=carbon_intensity["updated_at"],
                            emission_factor_type=EmissionFactorType.LIFECYCLE,
                        ),
                    )
        raise CountryIsMissing(f"The country [{country_code_alpha_iso_2}] is not in the co2 emission file.")

    @classmethod
    def from_eu_file(cls, country_code_alpha_iso_2: str) -> "Country":
        """Deprecated. Use Country.from_file instead."""
        warnings.warn(
            "Country.from_eu_file is deprecated, use Country.from_file instead.", DeprecationWarning, stacklevel=2
        )
        return cls.from_file(country_code_alpha_iso_2=country_code_alpha_iso_2)

    @classmethod
    def get_current_country(
        cls,
        url: str = "https://ipinfo.io/json",
        timeout: int = REQUEST_TIMEOUT_IN_SECONDS,
        token: str | None = None,
    ) -> str:
        """
        Get the client's country using an internet access.

        :param url: the url to fetch the country from IP
        :param timeout: the timeout in seconds for the request
        :param token: an ipinfo.io API token to lift the anonymous rate limit,
            falling back to the TRACARBON_IPINFO_TOKEN environment variable
        :return: the client's country alpha_iso_2 name.
        """
        token = token or os.environ.get("TRACARBON_IPINFO_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else None
        try:
            logger.debug(f"Send request to this url: {url}, timeout {timeout}s")
            response = requests.get(url, timeout=timeout, headers=headers)
            response.raise_for_status()
            return orjson.loads(response.text)["country"]
        except (requests.RequestException, ValueError, KeyError) as exception:
            raise CountryIsMissing(
                f"Failed to detect the country from {url}: {exception!r}. "
                "Set it with --country-code-alpha-iso-2 on the CLI, or with TracarbonBuilder.with_location in Python."
            ) from exception

    @classmethod
    def get_location(
        cls,
        co2signal_api_key: str | None = None,
        co2signal_url: str | None = None,
        country_code_alpha_iso_2: str | None = None,
        emission_factor_type: str | None = None,
    ) -> "Country":
        """
        Resolve a cloud region or country. Electricity Maps v5 always uses the supplied zone.

        :param country_code_alpha_iso_2: the alpha iso 2 country code or Electricity Maps zone, required for v5.
        :param co2signal_api_key: api key for fetching CO2 Signal API or Electricity Maps API.
        :param co2signal_url: api url for fetching the carbon intensity API endpoint.
        :param emission_factor_type: the emission factor type (lifecycle or direct) for Electricity Maps API.
        :return: the country
        """
        endpoint = urlparse(co2signal_url or "")
        source = _carbon_intensity_source(co2signal_api_key, endpoint)
        requires_zone = _is_electricity_maps_v5(source, endpoint)
        if requires_zone and not country_code_alpha_iso_2:
            raise CountryIsMissing(
                "Electricity Maps v5 needs an explicit zone. Set it with --country-code-alpha-iso-2 on the CLI, "
                "or with TracarbonBuilder.with_location in Python."
            )
        factor_type = EmissionFactorType(emission_factor_type) if emission_factor_type else EmissionFactorType.LIFECYCLE

        cloud_provider = None if requires_zone else CloudProviders.auto_detect()
        if cloud_provider:
            if source == CarbonIntensitySource.ElectricityMapsAPI:
                provider_display_name = type(cloud_provider).__name__
                return cls(
                    co2signal_api_key=co2signal_api_key,
                    co2signal_url=co2signal_url,
                    name=f"{provider_display_name}({cloud_provider.region_name})",
                    co2g_kwh_source=source,
                    emission_factor_type=factor_type,
                    data_center_provider=provider_display_name.lower(),
                    data_center_region=cloud_provider.region_name,
                )
            if isinstance(cloud_provider, AWS):
                return AWSLocation(region_name=cloud_provider.region_name)
            if isinstance(cloud_provider, GCP):
                return GCPLocation(region_name=cloud_provider.region_name)
            if isinstance(cloud_provider, Azure):
                return AzureLocation(region_name=cloud_provider.region_name)

        country_code_alpha_iso_2 = country_code_alpha_iso_2 or cls.get_current_country()
        if source != CarbonIntensitySource.FILE:
            return cls(
                co2signal_api_key=co2signal_api_key,
                co2signal_url=co2signal_url,
                name=country_code_alpha_iso_2,
                co2g_kwh_source=source,
                emission_factor_type=factor_type,
            )
        if factor_type == EmissionFactorType.DIRECT:
            logger.warning(
                "The bundled carbon intensity only has lifecycle emission factors: "
                "set an Electricity Maps API key to use direct emission factors."
            )
        return cls.from_file(country_code_alpha_iso_2=country_code_alpha_iso_2)

    async def get_latest_co2g_kwh(self) -> float:
        """Return gCO2/kWh. A failed refresh reuses the last valid reading for the same URL and API key, or raises."""
        if self.co2g_kwh_source == CarbonIntensitySource.FILE:
            co2g_kwh = self._require_co2g_kwh()
            self.carbon_intensity_metadata = self.carbon_intensity_metadata.model_copy(
                update={"co2g_kwh": co2g_kwh, "zone": self.name}
            )
            return co2g_kwh

        if not self.co2signal_api_key:
            raise CO2SignalAPIKeyIsMissing()

        source = self.co2g_kwh_source
        location_name = self.name
        if source == CarbonIntensitySource.ElectricityMapsAPI:
            requested_factor = self.emission_factor_type
            query = {"emissionFactorType": requested_factor.value}
            if self.data_center_provider and self.data_center_region:
                query["dataCenterProvider"] = self.data_center_provider
                query["dataCenterRegion"] = self.data_center_region
            else:
                query["zone"] = location_name
            requested_zone = query.get("zone")
            url = f"{self.co2signal_url}?{urlencode(query)}"
        else:
            requested_factor = None
            requested_zone = location_name
            url = f"{self.co2signal_url}{location_name}"

        api_key = _HiddenInRepr(self.co2signal_api_key)
        cache_key = (url, api_key)
        if (
            self._carbon_intensity_cache_key == cache_key
            and self.co2g_kwh is not None
            and time.monotonic() < self._carbon_intensity_expires_at
        ):
            return self.co2g_kwh

        import aiohttp

        try:
            response = await self.request(url=url, headers={"auth-token": api_key})
            metadata = _parse_carbon_intensity(
                response, url=url, source=source, requested_zone=requested_zone, requested_factor=requested_factor
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            metadata = self._fallback_metadata(cache_key)
            if metadata is None:
                raise
            logger.error(
                f"Failed to refresh carbon intensity for {location_name} ({_failure_reason(error)}). "
                f"Using the last reading of {metadata.co2g_kwh} gCO2/kWh."
            )
        else:
            metadata.zone = metadata.zone or location_name
            metadata.emission_factor_type = metadata.emission_factor_type or requested_factor
            logger.info(f"Carbon intensity for {location_name} is {metadata.co2g_kwh} gCO2/kWh.")

        self.carbon_intensity_metadata = metadata
        self.co2g_kwh = metadata.co2g_kwh
        self._carbon_intensity_cache_key = cache_key
        self._carbon_intensity_expires_at = time.monotonic() + (
            _FALLBACK_RETRY_SECONDS if metadata.fallback_used else _READING_CACHE_SECONDS
        )
        return self._require_co2g_kwh()

    def __hash__(self) -> int:
        return hash(self.name)


class CloudLocation(Country):
    """
    Base class for cloud provider locations.
    """

    @classmethod
    def _get_csv_filename(cls) -> str:
        """Get the CSV filename for this cloud provider."""
        raise NotImplementedError

    @classmethod
    def _get_provider_name(cls) -> str:
        """Get the provider name for display."""
        raise NotImplementedError

    @classmethod
    def _get_conversion_factor(cls) -> float:
        """
        Get the conversion factor to convert CSV value to gCO2/kWh.

        :return: Conversion factor (1.0 if already in gCO2/kWh, 1000000 if in metric tons/kWh)
        """
        return 1000000.0  # Default: convert from metric tons/kWh to gCO2/kWh

    def __init__(self, region_name: str, **data: Any) -> None:
        resource_file = importlib.resources.files("tracarbon.locations.data").joinpath(self._get_csv_filename())
        provider_name = self._get_provider_name()
        conversion_factor = self._get_conversion_factor()
        with resource_file.open("r", encoding="utf-8") as csv_file:
            reader = csv.reader(csv_file)
            header = next(reader)  # Get header to determine format
            # Determine CO2e column index based on header
            # AWS: Region,Country,NERC Region,CO2e (metric ton/kWh),Source -> index 3
            # Azure: Region,Location,CO2e (metric ton/kWh),Source -> index 2
            # GCP: Google Cloud Region,Location,Google CFE,Grid carbon intensity (gCO2eq / kWh) -> index 3
            co2e_col_idx = None
            for idx, col in enumerate(header):
                if "CO2e" in col or "carbon intensity" in col.lower():
                    co2e_col_idx = idx
                    break

            if co2e_col_idx is None:
                raise ValueError(f"Could not find CO2e column in {provider_name} CSV header: {header}")

            normalized_region_name = region_name.replace(" ", "").casefold()
            for row in reader:
                if row[0].replace(" ", "").casefold() == normalized_region_name:
                    # Apply conversion factor (1.0 for GCP, 1000000 for AWS/Azure)
                    co2g_kwh = float(row[co2e_col_idx]) * conversion_factor
                    super().__init__(name=f"{provider_name}({region_name})", co2g_kwh=co2g_kwh, **data)
                    return
        raise CloudProviderRegionIsMissing(
            f"The region [{region_name}] is not in the {provider_name} grid emissions factors file."
        )

    async def get_latest_co2g_kwh(self) -> float:
        """
        Get the latest co2g_kwh for this cloud provider.

        :return: the latest co2g_kwh
        """
        co2g_kwh = self._require_co2g_kwh()
        self.carbon_intensity_metadata = self._metadata_for_reading(co2g_kwh)
        return co2g_kwh

    async def get_co2g_kwh(self) -> float:
        """
        Get the Co2g per kwh.

        :return: the co2g/kwh value
        """
        return self._require_co2g_kwh()


class AWSLocation(CloudLocation):
    """AWS Location."""

    @classmethod
    def _get_csv_filename(cls) -> str:
        return "grid-emissions-factors-aws.csv"

    @classmethod
    def _get_provider_name(cls) -> str:
        return "AWS"

    def __init__(self, region_name: str, **data: Any) -> None:
        super().__init__(region_name=region_name, **data)


class GCPLocation(CloudLocation):
    """GCP Location."""

    @classmethod
    def _get_csv_filename(cls) -> str:
        return "grid-emissions-factors-gcp.csv"

    @classmethod
    def _get_provider_name(cls) -> str:
        return "GCP"

    @classmethod
    def _get_conversion_factor(cls) -> float:
        """
        GCP CSV has Grid carbon intensity already in gCO2eq/kWh, no conversion needed.

        :return: 1.0 (no conversion)
        """
        return 1.0  # GCP values are already in gCO2/kWh

    def __init__(self, region_name: str, **data: Any) -> None:
        """Initialize GCP location with region name."""
        super().__init__(region_name=region_name, **data)


class AzureLocation(CloudLocation):
    """Azure Location."""

    @classmethod
    def _get_csv_filename(cls) -> str:
        return "grid-emissions-factors-azure.csv"

    @classmethod
    def _get_provider_name(cls) -> str:
        return "Azure"

    def __init__(self, region_name: str, **data: Any) -> None:
        super().__init__(region_name=region_name, **data)
