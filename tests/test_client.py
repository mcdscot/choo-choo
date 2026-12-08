"""Unit tests for the Rail Data Marketplace Darwin JSON client."""

from __future__ import annotations

import httpx
import pytest
import respx

from network_rail_mcp.client import RailDataClient, RDMClientError
from network_rail_mcp.config import (
    DEFAULT_ARR_DEP_BASE_URL,
    DEFAULT_ARRIVALS_BASE_URL,
    DEFAULT_DEPARTURES_BASE_URL,
    DEFAULT_SERVICE_DETAILS_BASE_URL,
    Settings,
)

GLC_TO_BPT_PAYLOAD = {
    "generatedAt": "2026-12-08T09:15:30.1234567Z",
    "locationName": "Glasgow Central",
    "crs": "GLC",
    "filterLocationName": "Bishopton",
    "filtercrs": "BPT",
    "platformAvailable": True,
    "nrccMessages": [
        {"value": "<P>Good service on the <A href='https://example.com'>Inverclyde line</A>.</P>"}
    ],
    "trainServices": [
        {
            "std": "09:20",
            "etd": "Cancelled",
            "platform": "10",
            "operator": "ScotRail",
            "operatorCode": "SR",
            "isCancelled": True,
            "cancelReason": "This train has been cancelled because of a fault on this train.",
            "serviceID": "svc-cancelled-1",
            "origin": [{"locationName": "Glasgow Central", "crs": "GLC"}],
            "destination": [{"locationName": "Gourock", "crs": "GRK"}],
        },
        {
            "std": "09:35",
            "etd": "09:38",
            "platform": "11",
            "operator": "ScotRail",
            "operatorCode": "SR",
            "length": 6,
            "delayReason": "Delayed by earlier signalling problem.",
            "serviceID": "svc/live+2==",
            "origin": [{"locationName": "Glasgow Central", "crs": "GLC"}],
            "destination": [{"locationName": "Wemyss Bay", "crs": "WMS"}],
            "subsequentCallingPoints": [
                {
                    "callingPoint": [
                        {
                            "locationName": "Paisley Gilmour Street",
                            "crs": "PYG",
                            "st": "09:45",
                            "et": "09:48",
                        },
                        {
                            "locationName": "Bishopton",
                            "crs": "BPT",
                            "st": "09:53",
                            "et": "09:56",
                        },
                    ]
                }
            ],
        },
    ],
}


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "rdm_api_key": "test-rdm-key",
        "rdm_timeout_seconds": 2.5,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


@respx.mock
async def test_get_next_departure_glc_to_bpt_skips_cancelled_and_extracts_stop() -> None:
    route = respx.get(
        f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC",
        params={"numRows": "10", "filterCrs": "BPT", "filterType": "to"},
    ).mock(return_value=httpx.Response(200, json=GLC_TO_BPT_PAYLOAD))

    client = RailDataClient(_make_settings())
    try:
        result = await client.get_next_departure("glc", " bpt ")
    finally:
        await client.aclose()

    assert route.called
    req = route.calls[0].request
    assert req.headers["x-apikey"] == "test-rdm-key"
    assert "network-rail-mcp/" in req.headers["user-agent"]

    assert result["from_crs"] == "GLC"
    assert result["to_crs"] == "BPT"
    assert result["from_station"] == "Glasgow Central"
    assert result["to_station"] == "Bishopton"
    assert result["timezone"] == "Europe/London"
    assert result["generated_at"] == "2026-12-08T09:15:30+00:00"
    assert result["messages"] == ["Good service on the Inverclyde line ."]
    assert result["errors"] == []

    # Earlier cancelled train captured separately
    assert len(result["cancelled_before_next"]) == 1
    assert result["cancelled_before_next"][0]["scheduled_departure"] == "09:20"

    # Next non-cancelled train selected with destination stop timing
    nxt = result["next_departure"]
    assert nxt is not None
    assert nxt["scheduled_departure"] == "09:35"
    assert nxt["expected_departure"] == "09:38"
    assert nxt["platform"] == "11"
    assert nxt["status"] == "Delayed (expected 09:38)"
    assert nxt["service_id"] == "svc/live+2=="
    assert nxt["destination_stop"] == {
        "location_name": "Bishopton",
        "crs": "BPT",
        "scheduled_arrival": "09:53",
        "expected_arrival": "09:56",
        "actual_arrival": None,
        "is_cancelled": False,
    }


@respx.mock
async def test_no_retry_on_401_or_403_and_cloudflare_hint() -> None:
    route_401 = respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC").mock(
        return_value=httpx.Response(401, json={"fault": "invalid"})
    )
    client = RailDataClient(_make_settings())
    try:
        with pytest.raises(RDMClientError) as exc_info:
            await client.get_live_departures("GLC")
        assert exc_info.value.error_kind == "upstream_auth_error"
        assert exc_info.value.status_code == 401
        assert route_401.call_count == 1  # Never retry 401

        route_403 = respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/BPT").mock(
            return_value=httpx.Response(403, headers={"cf-ray": "abc123-LHR"})
        )
        with pytest.raises(RDMClientError) as exc_403:
            await client.get_live_departures("BPT")
        assert exc_403.value.error_kind == "upstream_forbidden"
        assert exc_403.value.cloudflare_ray == "abc123-LHR"
        assert "Cloudflare" in (exc_403.value.hint or "")
        assert route_403.call_count == 1  # Never retry 403
    finally:
        await client.aclose()


@respx.mock
async def test_retries_once_on_5xx() -> None:
    route = respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC").mock(
        side_effect=[
            httpx.Response(503, text="Service Unavailable"),
            httpx.Response(
                200,
                json={
                    "generatedAt": "2026-07-01T12:00:00Z",
                    "locationName": "Glasgow Central",
                    "crs": "GLC",
                    "trainServices": [],
                },
            ),
        ]
    )

    client = RailDataClient(_make_settings())
    try:
        result = await client.get_live_departures("GLC")
    finally:
        await client.aclose()

    assert route.call_count == 2
    # Summer BST offset (+01:00) verifies Europe/London conversion!
    assert result["generated_at"] == "2026-07-01T13:00:00+01:00"
    assert result["departures"] == []


@respx.mock
async def test_partial_error_on_malformed_service_entry() -> None:
    respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC").mock(
        return_value=httpx.Response(
            200,
            json={
                "generatedAt": "2026-12-08T10:00:00Z",
                "locationName": "Glasgow Central",
                "crs": "GLC",
                "trainServices": [
                    "not-a-dict",
                    {
                        "std": "10:05",
                        "etd": "On time",
                        "platform": "4",
                        "operator": "ScotRail",
                        "serviceID": "svc-ok",
                    },
                ],
            },
        )
    )

    client = RailDataClient(_make_settings())
    try:
        result = await client.get_live_departures("GLC")
    finally:
        await client.aclose()

    assert len(result["departures"]) == 1
    assert result["departures"][0]["status"] == "On time"
    assert len(result["errors"]) == 1
    assert result["errors"][0]["error_kind"] == "malformed_service"


@respx.mock
async def test_live_arrivals_supports_combined_arr_dep_product() -> None:
    route = respx.get(
        f"{DEFAULT_ARR_DEP_BASE_URL}/GetArrDepBoardWithDetails/BPT",
        params={"numRows": "5", "filterCrs": "GLC", "filterType": "from"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "generatedAt": "2026-12-08T09:50:00Z",
                "locationName": "Bishopton",
                "crs": "BPT",
                "trainServices": [
                    {
                        "sta": "09:53",
                        "eta": "On time",
                        "std": "09:54",
                        "etd": "On time",
                        "platform": "2",
                        "operator": "ScotRail",
                        "serviceID": "arr-1",
                    },
                    {
                        # Departure-only row (no sta) should be filtered out of arrivals
                        "std": "10:01",
                        "etd": "On time",
                        "platform": "1",
                        "operator": "ScotRail",
                        "serviceID": "dep-only",
                    },
                ],
            },
        )
    )

    settings = _make_settings(
        rdm_arr_dep_api_key="combined-key",
        rdm_arr_dep_base_url=DEFAULT_ARR_DEP_BASE_URL,
    )
    client = RailDataClient(settings)
    try:
        result = await client.get_live_arrivals("BPT", filter_from_crs="GLC", num_rows=5)
    finally:
        await client.aclose()

    assert route.called
    assert route.calls[0].request.headers["x-apikey"] == "combined-key"
    assert len(result["arrivals"]) == 1
    assert result["arrivals"][0]["scheduled_arrival"] == "09:53"
    assert result["arrivals"][0]["status"] == "On time"


@respx.mock
async def test_service_details_url_encodes_id_and_falls_back_to_board_cache_on_403() -> None:
    # Populate cache via GetDepBoardWithDetails
    respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC").mock(
        return_value=httpx.Response(200, json=GLC_TO_BPT_PAYLOAD)
    )
    # Simulate user only subscribed to Departures (Service Details returns 403)
    details_route = respx.get(
        f"{DEFAULT_SERVICE_DETAILS_BASE_URL}/GetServiceDetails/svc%2Flive%2B2%3D%3D"
    ).mock(return_value=httpx.Response(403))

    client = RailDataClient(_make_settings())
    try:
        await client.get_live_departures("GLC", filter_to_crs="BPT")
        details = await client.get_service_details("svc/live+2==")
    finally:
        await client.aclose()

    assert details_route.called
    assert details["source"] == "board_cache_fallback"
    assert details["operator"] == "ScotRail"
    assert details["delay_reason"] == "Delayed by earlier signalling problem."
    assert len(details["subsequent_calling_points"][0]) == 2
    assert len(details["errors"]) == 1
    assert details["errors"][0]["error_kind"] == "upstream_forbidden"


@respx.mock
async def test_live_arrivals_uses_dedicated_arrivals_key() -> None:
    route = respx.get(f"{DEFAULT_ARRIVALS_BASE_URL}/GetArrBoardWithDetails/BPT").mock(
        return_value=httpx.Response(
            200,
            json={
                "generatedAt": "2026-12-08T09:50:00Z",
                "locationName": "Bishopton",
                "crs": "BPT",
                "trainServices": [],
            },
        )
    )
    settings = _make_settings(rdm_arrivals_api_key="arr-specific-key")
    client = RailDataClient(settings)
    try:
        result = await client.get_live_arrivals("BPT")
    finally:
        await client.aclose()

    assert route.called
    assert route.calls[0].request.headers["x-apikey"] == "arr-specific-key"
    assert result["arrivals"] == []


async def test_invalid_crs_rejected() -> None:
    client = RailDataClient(_make_settings())
    try:
        with pytest.raises(RDMClientError) as exc_info:
            await client.get_live_departures("GLASGOW")
        assert exc_info.value.error_kind == "invalid_crs"
    finally:
        await client.aclose()
