"""Stateless Streamable HTTP ASGI server for Network Rail MCP.

Serves MCP at both ``/mcp`` (canonical) and ``/``, with an open ``GET /healthz``
endpoint. Authentication is optional: if ``MCP_API_KEY`` is set (>= 32 chars),
all non-healthz routes require ``Authorization: Bearer`` or ``X-API-Key``; when
unset, the MCP endpoints are open without authentication.
"""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from network_rail_mcp import __version__
from network_rail_mcp.client import RailDataClient
from network_rail_mcp.config import Settings
from network_rail_mcp.logging_utils import configure_logging
from network_rail_mcp.tools import register_tools

MCP_PATHS = frozenset({"/", "/mcp", "/mcp/"})


def _extract_api_key(scope: Scope) -> str | None:
    headers = dict(scope.get("headers") or [])
    auth_raw = headers.get(b"authorization")
    if auth_raw:
        auth_value = auth_raw.decode("latin-1").strip()
        scheme, _, token = auth_value.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()

    x_api_key_raw = headers.get(b"x-api-key")
    if x_api_key_raw:
        token = x_api_key_raw.decode("latin-1").strip()
        if token:
            return token

    return None


def create_app(
    settings: Settings | None = None,
    *,
    client: RailDataClient | None = None,
) -> ASGIApp:
    """Create the stateless Streamable HTTP ASGI application."""
    cfg = settings or Settings.from_env()
    cfg.validate_for_http_server()

    configure_logging()

    rdm_client = client or RailDataClient(cfg)
    owns_client = client is None

    mcp = FastMCP(
        "network-rail-mcp",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    register_tools(mcp, rdm_client)
    mcp_asgi_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(mcp.session_manager.run())
            try:
                yield
            finally:
                if owns_client:
                    await rdm_client.aclose()

    expected_key = cfg.mcp_api_key
    health_payload: dict[str, Any] = {
        "status": "ok",
        "service": "network-rail-mcp",
        "version": __version__,
        "timezone": "Europe/London",
        "auth_required": expected_key is not None,
        "mcp_paths": ["/mcp", "/"],
    }

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]

        if scope_type == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    try:
                        cm = lifespan()
                        await cm.__aenter__()
                    except Exception as exc:  # pragma: no cover
                        await send({"type": "lifespan.startup.failed", "message": str(exc)})
                        return
                    await send({"type": "lifespan.startup.complete"})
                    # Wait for shutdown signal
                    while True:
                        shutdown_msg = await receive()
                        if shutdown_msg["type"] == "lifespan.shutdown":
                            try:
                                await cm.__aexit__(None, None, None)
                            except Exception as exc:  # pragma: no cover
                                await send(
                                    {"type": "lifespan.shutdown.failed", "message": str(exc)}
                                )
                                return
                            await send({"type": "lifespan.shutdown.complete"})
                            return
                elif message["type"] == "lifespan.shutdown":  # pragma: no cover
                    await send({"type": "lifespan.shutdown.complete"})
                    return

        if scope_type != "http":
            return

        path = scope.get("path", "")
        method = scope.get("method", "").upper()

        # Open health check endpoint (no auth required)
        if path == "/healthz":
            if method in {"GET", "HEAD"}:
                response = JSONResponse(health_payload, status_code=200)
            else:
                response = JSONResponse({"error": "method_not_allowed"}, status_code=405)
            await response(scope, receive, send)
            return

        # Optional API-key gate when MCP_API_KEY is configured
        if expected_key is not None:
            provided_key = _extract_api_key(scope)
            if not provided_key or not hmac.compare_digest(provided_key, expected_key):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

        # Serve Streamable HTTP MCP at both /mcp (canonical) and /
        if path in MCP_PATHS:
            forwarded_scope = dict(scope)
            forwarded_scope["path"] = "/"
            forwarded_scope["raw_path"] = b"/"
            await mcp_asgi_app(forwarded_scope, receive, send)
            return

        response = JSONResponse(
            {"error": "not_found", "mcp_paths": ["/mcp", "/"]},
            status_code=404,
        )
        await response(scope, receive, send)

    return app


def main() -> None:
    """Entrypoint for ``uv run network-rail-mcp``."""
    settings = Settings.from_env()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
