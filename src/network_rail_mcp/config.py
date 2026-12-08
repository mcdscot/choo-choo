"""Runtime configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

LONDON_TZ = ZoneInfo("Europe/London")

DEFAULT_DEPARTURES_BASE_URL = (
    "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120"
)
DEFAULT_ARRIVALS_BASE_URL = (
    "https://api1.raildata.org.uk/1010-live-arrival-board-arr1_1/LDBWS/api/20220120"
)
DEFAULT_ARR_DEP_BASE_URL = (
    "https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep1_1"
    "/LDBWS/api/20220120"
)
DEFAULT_SERVICE_DETAILS_BASE_URL = (
    "https://api1.raildata.org.uk/1010-service-details1_2/LDBWS/api/20220120"
)

MIN_MCP_API_KEY_LENGTH = 32
DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_USER_AGENT = "network-rail-mcp/0.1.0 (+https://choo-choo.mcp.scot)"


def _clean_env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True, slots=True)
class Settings:
    """Server and Rail Data Marketplace configuration.

    All secret fields use ``repr=False`` so credentials can never leak into
    tracebacks or logs.
    """

    host: str = "0.0.0.0"
    port: int = 8080
    mcp_api_key: str | None = field(default=None, repr=False)

    rdm_api_key: str | None = field(default=None, repr=False)
    rdm_departures_api_key: str | None = field(default=None, repr=False)
    rdm_arrivals_api_key: str | None = field(default=None, repr=False)
    rdm_arr_dep_api_key: str | None = field(default=None, repr=False)
    rdm_service_details_api_key: str | None = field(default=None, repr=False)

    rdm_departures_base_url: str = DEFAULT_DEPARTURES_BASE_URL
    rdm_arrivals_base_url: str = DEFAULT_ARRIVALS_BASE_URL
    rdm_arr_dep_base_url: str | None = None
    rdm_service_details_base_url: str = DEFAULT_SERVICE_DETAILS_BASE_URL

    rdm_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    user_agent: str = DEFAULT_USER_AGENT

    @classmethod
    def from_env(cls) -> Settings:
        port_raw = _clean_env("PORT") or "8080"
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid PORT value: {port_raw!r}") from exc

        timeout_raw = _clean_env("RDM_TIMEOUT_SECONDS")
        if timeout_raw is not None:
            try:
                timeout_seconds = float(timeout_raw)
            except ValueError as exc:
                raise ValueError(f"Invalid RDM_TIMEOUT_SECONDS value: {timeout_raw!r}") from exc
            if timeout_seconds <= 0:
                raise ValueError("RDM_TIMEOUT_SECONDS must be positive")
        else:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS

        arr_dep_url = _clean_env("RDM_ARR_DEP_BASE_URL")
        arr_dep_key = _clean_env("RDM_ARR_DEP_API_KEY")
        if arr_dep_key and not arr_dep_url:
            arr_dep_url = DEFAULT_ARR_DEP_BASE_URL

        return cls(
            host=_clean_env("HOST") or "0.0.0.0",
            port=port,
            mcp_api_key=_clean_env("MCP_API_KEY"),
            rdm_api_key=_clean_env("RDM_API_KEY"),
            rdm_departures_api_key=_clean_env("RDM_DEPARTURES_API_KEY"),
            rdm_arrivals_api_key=_clean_env("RDM_ARRIVALS_API_KEY"),
            rdm_arr_dep_api_key=arr_dep_key,
            rdm_service_details_api_key=_clean_env("RDM_SERVICE_DETAILS_API_KEY"),
            rdm_departures_base_url=(
                (_clean_env("RDM_DEPARTURES_BASE_URL") or DEFAULT_DEPARTURES_BASE_URL).rstrip("/")
            ),
            rdm_arrivals_base_url=(
                (_clean_env("RDM_ARRIVALS_BASE_URL") or DEFAULT_ARRIVALS_BASE_URL).rstrip("/")
            ),
            rdm_arr_dep_base_url=arr_dep_url.rstrip("/") if arr_dep_url else None,
            rdm_service_details_base_url=(
                (
                    _clean_env("RDM_SERVICE_DETAILS_BASE_URL")
                    or DEFAULT_SERVICE_DETAILS_BASE_URL
                ).rstrip("/")
            ),
            rdm_timeout_seconds=timeout_seconds,
            user_agent=_clean_env("RDM_USER_AGENT") or DEFAULT_USER_AGENT,
        )

    @property
    def departures_endpoint(self) -> tuple[str, str | None, bool]:
        """Return ``(base_url, api_key, is_combined_arr_dep)`` for departures."""
        if self.rdm_departures_api_key:
            return (self.rdm_departures_base_url, self.rdm_departures_api_key, False)
        if self.rdm_arr_dep_api_key and self.rdm_arr_dep_base_url and not self.rdm_api_key:
            return (self.rdm_arr_dep_base_url, self.rdm_arr_dep_api_key, True)
        return (self.rdm_departures_base_url, self.rdm_api_key, False)

    @property
    def arrivals_endpoint(self) -> tuple[str, str | None, bool]:
        """Return ``(base_url, api_key, is_combined_arr_dep)`` for arrivals."""
        if self.rdm_arrivals_api_key:
            return (self.rdm_arrivals_base_url, self.rdm_arrivals_api_key, False)
        if self.rdm_arr_dep_api_key and self.rdm_arr_dep_base_url:
            return (self.rdm_arr_dep_base_url, self.rdm_arr_dep_api_key, True)
        return (self.rdm_arrivals_base_url, self.rdm_api_key, False)

    @property
    def service_details_endpoint(self) -> tuple[str, str | None]:
        """Return ``(base_url, api_key)`` for service details."""
        key = self.rdm_service_details_api_key or self.rdm_api_key
        return (self.rdm_service_details_base_url, key)

    def validate_for_http_server(self) -> None:
        """Validate optional HTTP server auth settings.

        When ``MCP_API_KEY`` is unset, the MCP endpoint is served openly without
        authentication. If set, it must be at least 32 characters long.
        """
        if self.mcp_api_key is not None and len(self.mcp_api_key) < MIN_MCP_API_KEY_LENGTH:
            raise ValueError(
                f"MCP_API_KEY must be at least {MIN_MCP_API_KEY_LENGTH} characters long when set."
            )
