"""Integration tests for the stateless Streamable HTTP MCP server."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from network_rail_mcp.config import DEFAULT_DEPARTURES_BASE_URL, Settings
from network_rail_mcp.logging_utils import LOGGER_NAME
from network_rail_mcp.server import create_app

VALID_MCP_KEY = "a" * 40
RDM_KEY = "secret-rdm-consumer-key-never-log-me"


def _make_settings(mcp_api_key: str | None = VALID_MCP_KEY) -> Settings:
    return Settings(
        host="0.0.0.0",
        port=8080,
        mcp_api_key=mcp_api_key,
        rdm_api_key=RDM_KEY,
    )


def test_startup_rejects_short_mcp_api_key_but_allows_none() -> None:
    with pytest.raises(ValueError, match="at least 32 characters"):
        create_app(_make_settings(mcp_api_key="too-short"))
    # Unset MCP_API_KEY is valid (open, unauthenticated MCP mode)
    app = create_app(_make_settings(mcp_api_key=None))
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["auth_required"] is False


def test_open_mode_serves_mcp_without_auth() -> None:
    app = create_app(_make_settings(mcp_api_key=None))
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    with TestClient(app) as client:
        for path in ("/", "/mcp"):
            resp = client.post(
                path,
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert resp.status_code == 200
            tools = {t["name"] for t in resp.json()["result"]["tools"]}
            assert "get_next_departure" in tools


def test_healthz_is_open_and_mcp_routes_require_api_key() -> None:
    app = create_app(_make_settings())
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["timezone"] == "Europe/London"
        assert body["auth_required"] is True
        assert body["mcp_paths"] == ["/mcp", "/"]
        assert VALID_MCP_KEY not in health.text
        assert RDM_KEY not in health.text

        for path in ("/", "/mcp"):
            unauth = client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert unauth.status_code == 401
            assert unauth.headers.get("www-authenticate") == "Bearer"

            wrong = client.post(
                path,
                headers={"Authorization": "Bearer wrong-key"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert wrong.status_code == 401


@respx.mock
@pytest.mark.parametrize(
    ("path", "auth_headers"),
    [
        ("/mcp", {"Authorization": f"Bearer {VALID_MCP_KEY}"}),
        ("/", {"X-API-Key": VALID_MCP_KEY}),
    ],
)
def test_streamable_http_tools_list_and_call_on_both_paths(
    path: str,
    auth_headers: dict[str, str],
) -> None:
    respx.get(f"{DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC").mock(
        return_value=httpx.Response(
            200,
            json={
                "generatedAt": "2026-12-08T09:15:00Z",
                "locationName": "Glasgow Central",
                "crs": "GLC",
                "filterLocationName": "Bishopton",
                "trainServices": [
                    {
                        "std": "09:30",
                        "etd": "On time",
                        "platform": "9",
                        "operator": "ScotRail",
                        "serviceID": "svc-1",
                        "destination": [{"locationName": "Gourock", "crs": "GRK"}],
                    }
                ],
            },
        )
    )

    mcp_headers = {
        **auth_headers,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    app = create_app(_make_settings())
    logger = logging.getLogger(LOGGER_NAME)
    captured: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = _ListHandler()
    logger.addHandler(handler)
    try:
        with TestClient(app) as client:
            # 1. List tools
            list_resp = client.post(
                path,
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert list_resp.status_code == 200
            tools = list_resp.json()["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            assert tool_names == {
                "get_next_departure",
                "get_live_departures",
                "get_live_arrivals",
                "get_service_details",
            }

            # 2. Call get_next_departure
            call_resp = client.post(
                path,
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "get_next_departure",
                        "arguments": {"from_crs": "GLC", "to_crs": "BPT"},
                    },
                },
            )
            assert call_resp.status_code == 200
            rpc_result = call_resp.json()["result"]
            assert rpc_result["isError"] is False
            payload = json.loads(rpc_result["content"][0]["text"])
            assert payload["next_departure"]["platform"] == "9"
            assert payload["next_departure"]["status"] == "On time"
            assert payload["errors"] == []
    finally:
        logger.removeHandler(handler)

    # Verify structured logging: one JSON line per tool call, zero secrets/args/payloads
    tool_logs = [json.loads(r.getMessage()) for r in captured]
    assert len(tool_logs) == 1
    log_entry = tool_logs[0]
    assert log_entry["event"] == "tool_call"
    assert log_entry["tool"] == "get_next_departure"
    assert log_entry["ok"] is True
    assert log_entry["error_kind"] is None
    assert isinstance(log_entry["duration_ms"], (int, float))

    raw_log_text = json.dumps(log_entry)
    assert "GLC" not in raw_log_text
    assert "BPT" not in raw_log_text
    assert VALID_MCP_KEY not in raw_log_text
    assert RDM_KEY not in raw_log_text
