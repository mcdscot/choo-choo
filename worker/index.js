/** Cloudflare Worker entrypoint for choo-choo-mcp (choo-choo.mcp.scot). */

import { extractApiKey, MIN_MCP_API_KEY_LENGTH, verifyApiKey } from "./auth.js";
import { handleMcpRequest } from "./mcp.js";

export const WORKER_VERSION = "0.2.0";

function withSecurityHeaders(response) {
  const headers = new Headers(response.headers);
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Cache-Control", "no-store");
  headers.set("Referrer-Policy", "no-referrer");
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export function createWorkerHandler(opts = {}) {
  return {
    async fetch(request, env, ctx) {
      const url = new URL(request.url);
      const path = url.pathname.replace(/\/+$/, "") || "/";
      const allowUnauth = env?.ALLOW_UNAUTHENTICATED === "true";

      try {
        if (path === "/healthz" || path === "/health") {
          if (request.method !== "GET" && request.method !== "HEAD") {
            return withSecurityHeaders(
              Response.json({ error: "method_not_allowed" }, { status: 405 }),
            );
          }
          return withSecurityHeaders(
            Response.json({
              status: "ok",
              service: "choo-choo-mcp",
              version: WORKER_VERSION,
              runtime: "cloudflare-workers",
              timezone: "Europe/London",
              auth_required: !allowUnauth,
              mcp_paths: ["/mcp", "/"],
            }),
          );
        }

        if (path === "/" || path === "/mcp") {
          if (!allowUnauth) {
            const expectedKey = typeof env?.MCP_API_KEY === "string" ? env.MCP_API_KEY.trim() : "";
            if (expectedKey.length < MIN_MCP_API_KEY_LENGTH) {
              console.error(JSON.stringify({ event: "misconfigured_auth" }));
              return withSecurityHeaders(
                Response.json({ error: "Server authentication is not configured." }, { status: 500 }),
              );
            }
            const providedKey = extractApiKey(request);
            if (!(await verifyApiKey(providedKey, expectedKey))) {
              console.log(JSON.stringify({ event: "mcp_auth_failed", method: request.method }));
              return withSecurityHeaders(
                Response.json(
                  { error: "unauthorized" },
                  {
                    status: 401,
                    headers: { "WWW-Authenticate": 'Bearer realm="choo-choo-mcp"' },
                  },
                ),
              );
            }
          }

          return withSecurityHeaders(await handleMcpRequest(request, env, ctx, opts));
        }

        return withSecurityHeaders(
          Response.json({ error: "not_found", mcp_paths: ["/mcp", "/"] }, { status: 404 }),
        );
      } catch {
        console.error(JSON.stringify({ event: "unhandled_error", method: request.method }));
        return withSecurityHeaders(
          Response.json({ error: "Internal server error" }, { status: 500 }),
        );
      }
    },
  };
}

export default createWorkerHandler();
