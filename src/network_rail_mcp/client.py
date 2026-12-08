"""Thin async client for the Rail Data Marketplace Darwin LDBWS JSON API."""

from __future__ import annotations

import asyncio
import html
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from network_rail_mcp.config import LONDON_TZ, Settings

CRS_RE = re.compile(r"^[A-Z]{3}$")
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")

_RETRY_DELAY_SECONDS = 0.25
_CACHE_TTL_SECONDS = 150.0  # Darwin services drop off ~2 minutes after departure
_CACHE_MAX_ENTRIES = 500


@dataclass(slots=True)
class RDMClientError(Exception):
    """Structured error from the Rail Data Marketplace client."""

    error_kind: str
    message: str
    status_code: int | None = None
    hint: str | None = None
    cloudflare_ray: str | None = None

    def to_dict(self, *, source: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": source,
            "error_kind": self.error_kind,
            "message": self.message,
        }
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.hint:
            payload["hint"] = self.hint
        if self.cloudflare_ray:
            payload["cloudflare_ray"] = self.cloudflare_ray
        return payload


def validate_crs(value: str, *, field_name: str = "crs") -> str:
    """Validate and normalize a 3-letter UK station CRS code."""
    cleaned = value.strip().upper()
    if not CRS_RE.match(cleaned):
        raise RDMClientError(
            error_kind="invalid_crs",
            message=f"{field_name} must be a 3-letter CRS station code (e.g. GLC, BPT).",
        )
    return cleaned


def _to_london_iso(raw_ts: Any) -> str | None:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    text = raw_ts.strip()
    try:
        # Handle trailing Z and high-precision fractional seconds (7+ digits from .NET)
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LONDON_TZ)
        return dt.astimezone(LONDON_TZ).isoformat(timespec="seconds")
    except ValueError:
        return text


def _clean_html_text(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    unescaped = html.unescape(raw)
    stripped = HTML_TAG_RE.sub(" ", unescaped)
    collapsed = WHITESPACE_RE.sub(" ", stripped).strip()
    return collapsed or None


def _extract_locations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "name": item.get("locationName"),
            "crs": item.get("crs"),
        }
        if item.get("via"):
            entry["via"] = item["via"]
        out.append(entry)
    return out


def _extract_calling_point_lists(raw: Any) -> list[list[dict[str, Any]]]:
    """Normalize Darwin calling point lists (list of lists for split/join trains)."""
    if not isinstance(raw, list):
        return []
    result: list[list[dict[str, Any]]] = []
    for group in raw:
        points_raw: Any = None
        if isinstance(group, dict):
            points_raw = group.get("callingPoint")
        elif isinstance(group, list):
            points_raw = group
        if not isinstance(points_raw, list):
            continue
        normalized_group: list[dict[str, Any]] = []
        for cp in points_raw:
            if not isinstance(cp, dict):
                continue
            normalized_group.append(
                {
                    "location_name": cp.get("locationName"),
                    "crs": cp.get("crs"),
                    "scheduled_time": cp.get("st"),
                    "estimated_time": cp.get("et"),
                    "actual_time": cp.get("at"),
                    "is_cancelled": bool(cp.get("isCancelled", False)),
                    "cancel_reason": cp.get("cancelReason"),
                    "delay_reason": cp.get("delayReason"),
                    "length": cp.get("length"),
                }
            )
        if normalized_group:
            result.append(normalized_group)
    return result


def _compute_status(
    *,
    scheduled: str | None,
    estimated: str | None,
    actual: str | None,
    is_cancelled: bool,
) -> str:
    if is_cancelled:
        return "Cancelled"
    if actual:
        if actual.lower() == "on time":
            return "On time"
        if actual.lower() == "cancelled":
            return "Cancelled"
        return f"Actual {actual}"
    if not estimated:
        return "Unknown"
    est_lower = estimated.lower()
    if est_lower == "on time":
        return "On time"
    if est_lower == "cancelled":
        return "Cancelled"
    if est_lower == "delayed":
        return "Delayed"
    if scheduled and estimated == scheduled:
        return "On time"
    return f"Delayed (expected {estimated})"


def _normalize_board_service(
    raw: dict[str, Any],
    *,
    mode: str,
    station_name: str | None = None,
    station_crs: str | None = None,
) -> dict[str, Any]:
    is_cancelled = bool(raw.get("isCancelled", False))
    std = raw.get("std")
    etd = raw.get("etd")
    sta = raw.get("sta")
    eta = raw.get("eta")

    if mode == "arrival":
        status = _compute_status(
            scheduled=sta,
            estimated=eta,
            actual=None,
            is_cancelled=is_cancelled or (isinstance(eta, str) and eta.lower() == "cancelled"),
        )
    else:
        status = _compute_status(
            scheduled=std,
            estimated=etd,
            actual=None,
            is_cancelled=is_cancelled or (isinstance(etd, str) and etd.lower() == "cancelled"),
        )

    subsequent = _extract_calling_point_lists(raw.get("subsequentCallingPoints"))
    previous = _extract_calling_point_lists(raw.get("previousCallingPoints"))

    service: dict[str, Any] = {
        "service_id": raw.get("serviceID") or raw.get("serviceId"),
        "operator": raw.get("operator"),
        "operator_code": raw.get("operatorCode"),
        "platform": raw.get("platform"),
        "status": status,
        "is_cancelled": status == "Cancelled",
        "cancel_reason": raw.get("cancelReason"),
        "delay_reason": raw.get("delayReason"),
        "length": raw.get("length"),
        "origin": _extract_locations(raw.get("origin")),
        "destination": _extract_locations(raw.get("destination")),
    }
    if mode == "arrival":
        service["scheduled_arrival"] = sta
        service["expected_arrival"] = eta
        if std:
            service["scheduled_departure"] = std
            service["expected_departure"] = etd
    else:
        service["scheduled_departure"] = std
        service["expected_departure"] = etd
        if sta:
            service["scheduled_arrival"] = sta
            service["expected_arrival"] = eta

    if subsequent:
        service["subsequent_calling_points"] = subsequent
    if previous:
        service["previous_calling_points"] = previous
    if station_name or station_crs:
        service["_board_station_name"] = station_name
        service["_board_station_crs"] = station_crs
    return service


def _extract_messages(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    messages: list[str] = []
    for item in raw:
        text: str | None = None
        if isinstance(item, dict):
            text = _clean_html_text(item.get("value") or item.get("Value"))
        elif isinstance(item, str):
            text = _clean_html_text(item)
        if text:
            messages.append(text)
    return messages


def _strip_internal_fields(service: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in service.items() if not k.startswith("_")}


class RailDataClient:
    """Async client for Rail Data Marketplace Darwin JSON APIs."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                settings.rdm_timeout_seconds,
                connect=min(2.0, settings.rdm_timeout_seconds),
            ),
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "application/json",
            },
            follow_redirects=False,
        )
        # Short-TTL cache of services seen on detailed boards for partial fallback.
        self._service_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _cache_service(self, service: dict[str, Any], generated_at: str | None) -> None:
        service_id = service.get("service_id")
        if not isinstance(service_id, str) or not service_id:
            return
        now = time.monotonic()
        if len(self._service_cache) >= _CACHE_MAX_ENTRIES:
            cutoff = now - _CACHE_TTL_SECONDS
            self._service_cache = {
                k: v for k, v in self._service_cache.items() if v[0] >= cutoff
            }
            if len(self._service_cache) >= _CACHE_MAX_ENTRIES:
                oldest_key = next(iter(self._service_cache))
                self._service_cache.pop(oldest_key, None)

        snapshot = dict(service)
        snapshot["_generated_at"] = generated_at
        self._service_cache[service_id] = (now, snapshot)

    def _get_cached_service(self, service_id: str) -> dict[str, Any] | None:
        entry = self._service_cache.get(service_id)
        if entry is None:
            return None
        cached_at, data = entry
        if time.monotonic() - cached_at > _CACHE_TTL_SECONDS:
            self._service_cache.pop(service_id, None)
            return None
        return data

    async def _get_json(
        self,
        *,
        url: str,
        api_key: str | None,
        params: dict[str, Any] | None,
        product_label: str,
    ) -> dict[str, Any]:
        if not api_key:
            raise RDMClientError(
                error_kind="missing_api_key",
                message=f"No Rail Data Marketplace API key configured for {product_label}.",
                hint=(
                    "Set RDM_API_KEY (or the product-specific RDM_*_API_KEY) via "
                    "environment variable or fly secrets set."
                ),
            )

        headers = {
            "x-apikey": api_key,
            "User-Agent": self._settings.user_agent,
            "Accept": "application/json",
        }

        last_error: RDMClientError | None = None
        for attempt in range(2):
            try:
                response = await self._http.get(url, params=params, headers=headers)
            except httpx.TimeoutException as exc:
                last_error = RDMClientError(
                    error_kind="upstream_timeout",
                    message=(
                        f"Rail Data Marketplace {product_label} timed out after "
                        f"{self._settings.rdm_timeout_seconds}s."
                    ),
                )
                if attempt == 0:
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
                    continue
                raise last_error from exc
            except httpx.RequestError as exc:
                last_error = RDMClientError(
                    error_kind="upstream_network_error",
                    message=f"Network error contacting Rail Data Marketplace {product_label}.",
                )
                if attempt == 0:
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
                    continue
                raise last_error from exc

            status = response.status_code
            cf_ray = response.headers.get("cf-ray")

            # Never retry 401/403 or other 4xx errors.
            if status == 401:
                raise RDMClientError(
                    error_kind="upstream_auth_error",
                    status_code=401,
                    message=f"Rail Data Marketplace returned 401 Unauthorized for {product_label}.",
                    hint=(
                        "Check key/endpoint pairing (whether this consumer key belongs to "
                        f"the {product_label} subscription and matching base URL) before "
                        "rotating the key."
                    ),
                    cloudflare_ray=cf_ray,
                )
            if status == 403:
                hint = (
                    "Cloudflare header (cf-ray) detected: check User-Agent / WAF rules before "
                    "rotating the key, and verify your subscription covers this product URL."
                    if cf_ray
                    else (
                        f"Verify you are subscribed to the {product_label} product on "
                        "raildata.org.uk and that its consumer key and base URL match the "
                        "Specification tab — do not rotate the key first."
                    )
                )
                raise RDMClientError(
                    error_kind="upstream_forbidden",
                    status_code=403,
                    message=f"Rail Data Marketplace returned 403 Forbidden for {product_label}.",
                    hint=hint,
                    cloudflare_ray=cf_ray,
                )
            if status == 404:
                raise RDMClientError(
                    error_kind="not_found",
                    status_code=404,
                    message=f"Rail Data Marketplace returned 404 Not Found for {product_label}.",
                    hint=(
                        "Check the CRS code / service ID (service IDs expire ~2 minutes after "
                        "departure) and verify the base URL slug matches your RDM "
                        "Specification tab."
                    ),
                    cloudflare_ray=cf_ray,
                )
            if status == 429:
                raise RDMClientError(
                    error_kind="rate_limited",
                    status_code=429,
                    message=f"Rail Data Marketplace rate-limited {product_label} (429).",
                    cloudflare_ray=cf_ray,
                )
            if 500 <= status <= 599:
                last_error = RDMClientError(
                    error_kind="upstream_server_error",
                    status_code=status,
                    message=f"Rail Data Marketplace {product_label} returned HTTP {status}.",
                    cloudflare_ray=cf_ray,
                )
                if attempt == 0:
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
                    continue
                raise last_error
            if status < 200 or status >= 300:
                raise RDMClientError(
                    error_kind="upstream_http_error",
                    status_code=status,
                    message=f"Rail Data Marketplace {product_label} returned HTTP {status}.",
                    cloudflare_ray=cf_ray,
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise RDMClientError(
                    error_kind="invalid_json",
                    status_code=status,
                    message=f"Rail Data Marketplace {product_label} returned invalid JSON.",
                ) from exc

            if not isinstance(data, dict):
                raise RDMClientError(
                    error_kind="unexpected_payload",
                    status_code=status,
                    message=(
                        f"Rail Data Marketplace {product_label} returned a non-object "
                        "JSON payload."
                    ),
                )
            return data

        assert last_error is not None
        raise last_error

    async def get_live_departures(
        self,
        crs: str,
        *,
        filter_to_crs: str | None = None,
        num_rows: int = 10,
    ) -> dict[str, Any]:
        station_crs = validate_crs(crs, field_name="crs")
        filter_crs = (
            validate_crs(filter_to_crs, field_name="filter_to_crs")
            if filter_to_crs
            else None
        )
        clamped_rows = max(1, min(50, int(num_rows)))

        base_url, api_key, is_combined = self._settings.departures_endpoint
        endpoint = "GetArrDepBoardWithDetails" if is_combined else "GetDepBoardWithDetails"
        url = f"{base_url}/{endpoint}/{station_crs}"
        params: dict[str, Any] = {"numRows": clamped_rows}
        if filter_crs:
            params["filterCrs"] = filter_crs
            params["filterType"] = "to"

        payload = await self._get_json(
            url=url,
            api_key=api_key,
            params=params,
            product_label="Live Departure Board",
        )

        generated_at = _to_london_iso(payload.get("generatedAt"))
        station_name = payload.get("locationName")
        raw_services = payload.get("trainServices") or []

        services: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        if not isinstance(raw_services, list):
            errors.append(
                {
                    "source": "trainServices",
                    "error_kind": "unexpected_payload",
                    "message": "Upstream trainServices field was not a list.",
                }
            )
            raw_services = []

        for idx, raw_svc in enumerate(raw_services):
            if not isinstance(raw_svc, dict):
                errors.append(
                    {
                        "source": f"trainServices[{idx}]",
                        "error_kind": "malformed_service",
                        "message": "Skipped malformed service entry.",
                    }
                )
                continue
            if is_combined and not raw_svc.get("std"):
                continue
            normalized = _normalize_board_service(
                raw_svc,
                mode="departure",
                station_name=station_name,
                station_crs=payload.get("crs") or station_crs,
            )
            self._cache_service(normalized, generated_at)
            services.append(_strip_internal_fields(normalized))

        return {
            "station_name": station_name,
            "crs": payload.get("crs") or station_crs,
            "filter_to_crs": filter_crs,
            "filter_location_name": payload.get("filterLocationName"),
            "generated_at": generated_at,
            "timezone": "Europe/London",
            "platforms_available": payload.get("platformAvailable"),
            "messages": _extract_messages(payload.get("nrccMessages")),
            "departures": services,
            "errors": errors,
        }

    async def get_live_arrivals(
        self,
        crs: str,
        *,
        filter_from_crs: str | None = None,
        num_rows: int = 10,
    ) -> dict[str, Any]:
        station_crs = validate_crs(crs, field_name="crs")
        filter_crs = (
            validate_crs(filter_from_crs, field_name="filter_from_crs")
            if filter_from_crs
            else None
        )
        clamped_rows = max(1, min(50, int(num_rows)))

        base_url, api_key, is_combined = self._settings.arrivals_endpoint
        endpoint = "GetArrDepBoardWithDetails" if is_combined else "GetArrBoardWithDetails"
        url = f"{base_url}/{endpoint}/{station_crs}"
        params: dict[str, Any] = {"numRows": clamped_rows}
        if filter_crs:
            params["filterCrs"] = filter_crs
            params["filterType"] = "from"

        payload = await self._get_json(
            url=url,
            api_key=api_key,
            params=params,
            product_label=(
                "Live Arrival and Departure Boards" if is_combined else "Live Arrival Board"
            ),
        )

        generated_at = _to_london_iso(payload.get("generatedAt"))
        station_name = payload.get("locationName")
        raw_services = payload.get("trainServices") or []

        services: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        if not isinstance(raw_services, list):
            errors.append(
                {
                    "source": "trainServices",
                    "error_kind": "unexpected_payload",
                    "message": "Upstream trainServices field was not a list.",
                }
            )
            raw_services = []

        for idx, raw_svc in enumerate(raw_services):
            if not isinstance(raw_svc, dict):
                errors.append(
                    {
                        "source": f"trainServices[{idx}]",
                        "error_kind": "malformed_service",
                        "message": "Skipped malformed service entry.",
                    }
                )
                continue
            if is_combined and not raw_svc.get("sta"):
                continue
            normalized = _normalize_board_service(
                raw_svc,
                mode="arrival",
                station_name=station_name,
                station_crs=payload.get("crs") or station_crs,
            )
            self._cache_service(normalized, generated_at)
            services.append(_strip_internal_fields(normalized))

        return {
            "station_name": station_name,
            "crs": payload.get("crs") or station_crs,
            "filter_from_crs": filter_crs,
            "filter_location_name": payload.get("filterLocationName"),
            "generated_at": generated_at,
            "timezone": "Europe/London",
            "platforms_available": payload.get("platformAvailable"),
            "messages": _extract_messages(payload.get("nrccMessages")),
            "arrivals": services,
            "errors": errors,
        }

    async def get_next_departure(self, from_crs: str, to_crs: str) -> dict[str, Any]:
        origin_crs = validate_crs(from_crs, field_name="from_crs")
        dest_crs = validate_crs(to_crs, field_name="to_crs")

        board = await self.get_live_departures(
            origin_crs,
            filter_to_crs=dest_crs,
            num_rows=10,
        )
        departures: list[dict[str, Any]] = board["departures"]

        next_train: dict[str, Any] | None = None
        cancelled_earlier: list[dict[str, Any]] = []

        for svc in departures:
            if svc.get("is_cancelled"):
                cancelled_earlier.append(
                    {
                        "scheduled_departure": svc.get("scheduled_departure"),
                        "status": svc.get("status"),
                        "cancel_reason": svc.get("cancel_reason"),
                        "service_id": svc.get("service_id"),
                    }
                )
                continue
            next_train = svc
            break

        # Extract expected arrival at destination CRS from subsequent calling points if available
        destination_stop: dict[str, Any] | None = None
        if next_train is not None:
            for branch in next_train.get("subsequent_calling_points", []):
                for cp in branch:
                    if (cp.get("crs") or "").upper() == dest_crs:
                        destination_stop = {
                            "location_name": cp.get("location_name"),
                            "crs": cp.get("crs"),
                            "scheduled_arrival": cp.get("scheduled_time"),
                            "expected_arrival": cp.get("estimated_time"),
                            "actual_arrival": cp.get("actual_time"),
                            "is_cancelled": cp.get("is_cancelled", False),
                        }
                        break
                if destination_stop is not None:
                    break

        next_summary: dict[str, Any] | None = None
        if next_train is not None:
            next_summary = {
                "service_id": next_train.get("service_id"),
                "scheduled_departure": next_train.get("scheduled_departure"),
                "expected_departure": next_train.get("expected_departure"),
                "platform": next_train.get("platform"),
                "status": next_train.get("status"),
                "operator": next_train.get("operator"),
                "length": next_train.get("length"),
                "destination": next_train.get("destination"),
                "delay_reason": next_train.get("delay_reason"),
                "destination_stop": destination_stop,
            }

        return {
            "from_station": board.get("station_name"),
            "from_crs": origin_crs,
            "to_station": board.get("filter_location_name")
            or (destination_stop.get("location_name") if destination_stop else None),
            "to_crs": dest_crs,
            "generated_at": board.get("generated_at"),
            "timezone": "Europe/London",
            "next_departure": next_summary,
            "cancelled_before_next": cancelled_earlier,
            "messages": board.get("messages", []),
            "errors": board.get("errors", []),
        }

    async def get_service_details(self, service_id: str) -> dict[str, Any]:
        cleaned_id = service_id.strip()
        if not cleaned_id:
            raise RDMClientError(
                error_kind="invalid_service_id",
                message="service_id must be a non-empty Darwin serviceID from a board call.",
            )

        base_url, api_key = self._settings.service_details_endpoint
        encoded_id = quote(cleaned_id, safe="")
        url = f"{base_url}/GetServiceDetails/{encoded_id}"

        try:
            payload = await self._get_json(
                url=url,
                api_key=api_key,
                params=None,
                product_label="Service Details",
            )
        except RDMClientError as exc:
            # Partial fallback: if live GetServiceDetails failed (e.g., separate product not
            # subscribed yet) but we have fresh details from a board call, return those plus error.
            cached = self._get_cached_service(cleaned_id)
            if cached is not None:
                return {
                    "service_id": cleaned_id,
                    "location_name": cached.get("_board_station_name"),
                    "crs": cached.get("_board_station_crs"),
                    "generated_at": cached.get("_generated_at"),
                    "timezone": "Europe/London",
                    "operator": cached.get("operator"),
                    "operator_code": cached.get("operator_code"),
                    "platform": cached.get("platform"),
                    "scheduled_departure": cached.get("scheduled_departure"),
                    "expected_departure": cached.get("expected_departure"),
                    "actual_departure": None,
                    "scheduled_arrival": cached.get("scheduled_arrival"),
                    "expected_arrival": cached.get("expected_arrival"),
                    "actual_arrival": None,
                    "status": cached.get("status"),
                    "is_cancelled": cached.get("is_cancelled", False),
                    "cancel_reason": cached.get("cancel_reason"),
                    "delay_reason": cached.get("delay_reason"),
                    "length": cached.get("length"),
                    "previous_calling_points": cached.get("previous_calling_points", []),
                    "subsequent_calling_points": cached.get("subsequent_calling_points", []),
                    "source": "board_cache_fallback",
                    "errors": [exc.to_dict(source="GetServiceDetails")],
                }
            raise

        is_cancelled = bool(payload.get("isCancelled", False))
        std = payload.get("std")
        etd = payload.get("etd")
        atd = payload.get("atd")
        sta = payload.get("sta")
        eta = payload.get("eta")
        ata = payload.get("ata")

        status = _compute_status(
            scheduled=std or sta,
            estimated=etd or eta,
            actual=atd or ata,
            is_cancelled=is_cancelled,
        )

        return {
            "service_id": cleaned_id,
            "location_name": payload.get("locationName"),
            "crs": payload.get("crs"),
            "generated_at": _to_london_iso(payload.get("generatedAt")),
            "timezone": "Europe/London",
            "operator": payload.get("operator"),
            "operator_code": payload.get("operatorCode"),
            "platform": payload.get("platform"),
            "scheduled_departure": std,
            "expected_departure": etd,
            "actual_departure": atd,
            "scheduled_arrival": sta,
            "expected_arrival": eta,
            "actual_arrival": ata,
            "status": status,
            "is_cancelled": status == "Cancelled",
            "cancel_reason": payload.get("cancelReason"),
            "delay_reason": payload.get("delayReason"),
            "overdue_message": payload.get("overdueMessage"),
            "length": payload.get("length"),
            "previous_calling_points": _extract_calling_point_lists(
                payload.get("previousCallingPoints")
            ),
            "subsequent_calling_points": _extract_calling_point_lists(
                payload.get("subsequentCallingPoints")
            ),
            "source": "live",
            "errors": [],
        }
