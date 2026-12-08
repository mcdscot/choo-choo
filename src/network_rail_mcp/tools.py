"""Read-only Network Rail MCP tools with structured logging and partial errors."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from network_rail_mcp.client import RailDataClient, RDMClientError
from network_rail_mcp.logging_utils import log_tool_call

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


async def _run_tool(
    tool_name: str,
    fn: Callable[[], Awaitable[dict[str, Any]]],
    *,
    fallback_payload: dict[str, Any],
) -> dict[str, Any]:
    start = time.monotonic()
    try:
        result = await fn()
    except RDMClientError as exc:
        duration_ms = (time.monotonic() - start) * 1000.0
        log_tool_call(
            tool=tool_name,
            ok=False,
            duration_ms=duration_ms,
            error_kind=exc.error_kind,
        )
        payload = dict(fallback_payload)
        payload["errors"] = [exc.to_dict(source=tool_name)]
        return payload
    except Exception:
        duration_ms = (time.monotonic() - start) * 1000.0
        log_tool_call(
            tool=tool_name,
            ok=False,
            duration_ms=duration_ms,
            error_kind="internal_error",
        )
        payload = dict(fallback_payload)
        payload["errors"] = [
            {
                "source": tool_name,
                "error_kind": "internal_error",
                "message": "Unexpected error while querying National Rail live data.",
            }
        ]
        return payload

    duration_ms = (time.monotonic() - start) * 1000.0
    errors = result.get("errors") or []
    error_kind = errors[0].get("error_kind") if errors and isinstance(errors[0], dict) else None
    log_tool_call(
        tool=tool_name,
        ok=len(errors) == 0,
        duration_ms=duration_ms,
        error_kind=error_kind,
    )
    return result


def register_tools(mcp: FastMCP, client: RailDataClient) -> None:
    """Register the four read-only Darwin live rail tools on the MCP server."""

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_next_departure(from_crs: str, to_crs: str) -> dict[str, Any]:
        """Get the next direct train departure between two UK stations.

        Args:
            from_crs: 3-letter CRS code for the departure station (e.g. "GLC").
            to_crs: 3-letter CRS code for the destination station (e.g. "BPT").

        Returns the next non-cancelled train (scheduled/expected time, platform,
        status, operator, expected arrival at destination, service_id), any earlier
        cancelled services, board messages, and an errors list if anything failed.
        Live boards cover roughly the next 2 hours.
        """
        return await _run_tool(
            "get_next_departure",
            lambda: client.get_next_departure(from_crs, to_crs),
            fallback_payload={
                "from_crs": from_crs.strip().upper(),
                "to_crs": to_crs.strip().upper(),
                "timezone": "Europe/London",
                "next_departure": None,
                "cancelled_before_next": [],
                "messages": [],
            },
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_live_departures(
        crs: str,
        filter_to_crs: str | None = None,
        num_rows: int = 10,
    ) -> dict[str, Any]:
        """Get the live departure board for a UK National Rail station.

        Args:
            crs: 3-letter CRS code for the station (e.g. "GLC").
            filter_to_crs: Optional 3-letter CRS code to only show trains calling at
                that destination station (e.g. "BPT").
            num_rows: Maximum number of departures to return (1-50, default 10).

        Returns platforms, scheduled and expected departure times, statuses, delays,
        cancellations, calling points, board messages, and service_ids.
        """
        return await _run_tool(
            "get_live_departures",
            lambda: client.get_live_departures(
                crs,
                filter_to_crs=filter_to_crs,
                num_rows=num_rows,
            ),
            fallback_payload={
                "crs": crs.strip().upper(),
                "filter_to_crs": filter_to_crs.strip().upper() if filter_to_crs else None,
                "timezone": "Europe/London",
                "messages": [],
                "departures": [],
            },
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_live_arrivals(
        crs: str,
        filter_from_crs: str | None = None,
        num_rows: int = 10,
    ) -> dict[str, Any]:
        """Get the live arrival board for a UK National Rail station.

        Args:
            crs: 3-letter CRS code for the station (e.g. "BPT").
            filter_from_crs: Optional 3-letter CRS code to only show trains coming
                from that origin station (e.g. "GLC").
            num_rows: Maximum number of arrivals to return (1-50, default 10).

        Returns platforms, scheduled and expected arrival times, statuses, delays,
        cancellations, board messages, and service_ids.
        """
        return await _run_tool(
            "get_live_arrivals",
            lambda: client.get_live_arrivals(
                crs,
                filter_from_crs=filter_from_crs,
                num_rows=num_rows,
            ),
            fallback_payload={
                "crs": crs.strip().upper(),
                "filter_from_crs": filter_from_crs.strip().upper() if filter_from_crs else None,
                "timezone": "Europe/London",
                "messages": [],
                "arrivals": [],
            },
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_service_details(service_id: str) -> dict[str, Any]:
        """Get full live details for a specific train service.

        Args:
            service_id: Ephemeral Darwin service_id returned by a departure or
                arrival board tool (valid until ~2 minutes after departure).

        Returns previous and subsequent calling points, scheduled/expected/actual
        times, platform, and delay or cancellation reasons.
        """
        return await _run_tool(
            "get_service_details",
            lambda: client.get_service_details(service_id),
            fallback_payload={
                "service_id": service_id.strip(),
                "timezone": "Europe/London",
                "previous_calling_points": [],
                "subsequent_calling_points": [],
            },
        )
