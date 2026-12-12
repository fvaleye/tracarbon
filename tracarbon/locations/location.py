from abc import ABC
from abc import abstractmethod
from enum import Enum

import orjson
from loguru import logger
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field

REQUEST_TIMEOUT_IN_SECONDS = 10


class _HiddenInRepr(str):
    """Keep the header value out of exception reports and diagnostic logs."""

    def __repr__(self) -> str:
        return "'**********'"


class CarbonIntensitySource(str, Enum):
    FILE = "file"
    CO2SignalAPI = "CO2SignalAPI"
    ElectricityMapsAPI = "ElectricityMapsAPI"


class EmissionFactorType(str, Enum):
    LIFECYCLE = "lifecycle"
    DIRECT = "direct"


class CarbonIntensityMetadata(BaseModel):
    """
    Metadata about the carbon intensity value used for emission calculations.
    """

    model_config = ConfigDict(allow_inf_nan=False)

    source: CarbonIntensitySource = CarbonIntensitySource.FILE
    co2g_kwh: float | None = None
    zone: str | None = None
    datetime: str | None = None
    updated_at: str | None = None
    emission_factor_type: EmissionFactorType | None = None
    is_estimated: bool | None = None
    estimation_method: str | None = None
    fallback_used: bool = False

    @classmethod
    def from_api_response(
        cls,
        response: dict[str, object],
        *,
        source: CarbonIntensitySource,
        zone: str,
        emission_factor_type: EmissionFactorType | None,
        by_region: bool,
    ) -> "CarbonIntensityMetadata":
        """Read a flat Electricity Maps response or a nested CO2 Signal response."""
        payload = response.get("data", response)
        if not isinstance(payload, dict):
            raise ValueError("Expected an object containing carbonIntensity.")
        value = payload["carbonIntensity"]
        if isinstance(value, bool) or value is None:
            raise ValueError("carbonIntensity must be a finite number.")
        metadata = cls.model_validate(
            {
                "source": source,
                "co2g_kwh": value,
                "zone": payload.get("zone", response.get("countryCode", zone)),
                "datetime": payload.get("datetime"),
                "updated_at": payload.get("updatedAt"),
                "emission_factor_type": payload.get("emissionFactorType", emission_factor_type),
                "is_estimated": payload.get("isEstimated"),
                "estimation_method": payload.get("estimationMethod"),
            }
        )
        if not by_region and (metadata.zone is None or metadata.zone.casefold() != zone.casefold()):
            raise ValueError(f"Expected zone {zone}, received {metadata.zone}.")
        if emission_factor_type is not None and metadata.emission_factor_type != emission_factor_type:
            raise ValueError("Unexpected emission factor type in carbon intensity response.")
        return metadata


class Location(ABC, BaseModel):
    """
    Generic Location.
    """

    model_config = ConfigDict(allow_inf_nan=False)

    name: str
    co2g_kwh_source: CarbonIntensitySource = CarbonIntensitySource.FILE
    co2signal_api_key: str | None = Field(default=None, repr=False)
    co2signal_url: str | None = None
    co2g_kwh: float | None = None
    emission_factor_type: EmissionFactorType = EmissionFactorType.LIFECYCLE
    carbon_intensity_metadata: CarbonIntensityMetadata = Field(default_factory=CarbonIntensityMetadata)

    @classmethod
    async def request(cls, url: str, headers: dict[str, str] | None = None) -> dict[str, object]:
        """
        Launch an async request.

        :param url: url to request
        :param headers: headers to add to the request
        :return: the response
        """
        import aiohttp

        headers = {name: _HiddenInRepr(value) for name, value in (headers or {}).items()}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_IN_SECONDS)) as session:
            async with session.get(url, headers=headers) as response:
                try:
                    logger.info(f"Sending request to the url: {url}.")
                    response.raise_for_status()
                    data = orjson.loads(await response.text())
                    if not isinstance(data, dict):
                        raise ValueError("Expected a JSON object in the carbon intensity response.")
                    return data
                except Exception as exception:
                    logger.exception(f"Failed to request this url: {url}")
                    raise exception

    @abstractmethod
    async def get_latest_co2g_kwh(self) -> float:
        """
        Get the latest co2g_kwh for France.

        :return: the latest co2g_kwh
        """
        pass
