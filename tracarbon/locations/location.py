import asyncio
from abc import ABC
from abc import abstractmethod
from enum import Enum
from urllib.parse import urlparse

import orjson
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
        """Fetch a JSON object and propagate HTTP errors to the caller."""
        import aiohttp

        headers = {name: _HiddenInRepr(value) for name, value in (headers or {}).items()}
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_IN_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url, headers=headers) as response:
                response.raise_for_status()
                data = orjson.loads(await response.text())
                if not isinstance(data, dict):
                    raise ValueError("Expected a JSON object in the carbon intensity response.")
                return data
        except asyncio.TimeoutError as exception:
            raise asyncio.TimeoutError(f"{urlparse(url).hostname} did not answer in time") from exception

    @abstractmethod
    async def get_latest_co2g_kwh(self) -> float:
        """Return the location's carbon intensity in gCO2/kWh."""
