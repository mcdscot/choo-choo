/** Stateless Streamable HTTP JSON-RPC 2.0 MCP handler for choo-choo-mcp. */

import {
  formatLondonIso,
  getLiveArrivals,
  getLiveDepartures,
  getNextDeparture,
  getServiceDetails,
  RDMClientError,
} from "./rdm.js";

const SUPPORTED_PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const DEFAULT_PROTOCOL_VERSION = "2025-06-18";
const MAX_BODY_BYTES = 64 * 1024;

const READ_ONLY_ANNOTATIONS = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: true,
};

export const MCP_TOOLS = [
  {
    name: "get_next_departure",
    title: "Get Next Departure",
    description:
      "Get the next direct train departure between two UK stations using 3-letter CRS codes (e.g. GLC to BPT). Returns expected time, platform, status, operator, expected arrival at destination, any earlier cancelled services, and live board messages.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["from_crs", "to_crs"],
      properties: {
        from_crs: {
          type: "string",
          minLength: 3,
          maxLength: 3,
          description: "3-letter CRS code for the departure station (e.g. 'GLC').",
        },
        to_crs: {
          type: "string",
          minLength: 3,
          maxLength: 3,
          description: "3-letter CRS code for the destination station (e.g. 'BPT').",
        },
      },
    },
    annotations: READ_ONLY_ANNOTATIONS,
  },
  {
    name: "get_live_departures",
    title: "Get Live Departures",
    description:
      "Get the live departure board for a UK National Rail station (roughly the next 2 hours), optionally filtered to trains calling at filter_to_crs. Returns platforms, scheduled/expected times, delays, cancellations, calling points, and service_ids.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["crs"],
      properties: {
        crs: {
          type: "string",
          minLength: 3,
          maxLength: 3,
          description: "3-letter CRS code for the station (e.g. 'GLC').",
        },
        filter_to_crs: {
          type: ["string", "null"],
          description: "Optional 3-letter CRS code to filter to trains calling at that destination.",
        },
        num_rows: {
          type: "integer",
          minimum: 1,
          maximum: 50,
          default: 10,
          description: "Maximum number of departures to return (1-50, default 10).",
        },
      },
    },
    annotations: READ_ONLY_ANNOTATIONS,
  },
  {
    name: "get_live_arrivals",
    title: "Get Live Arrivals",
    description:
      "Get the live arrival board for a UK National Rail station, optionally filtered to trains arriving from filter_from_crs. Returns platforms, scheduled/expected times, delays, cancellations, and service_ids.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["crs"],
      properties: {
        crs: {
          type: "string",
          minLength: 3,
          maxLength: 3,
          description: "3-letter CRS code for the station (e.g. 'BPT').",
        },
        filter_from_crs: {
          type: ["string", "null"],
          description: "Optional 3-letter CRS code to filter to trains arriving from that origin.",
        },
        num_rows: {
          type: "integer",
          minimum: 1,
          maximum: 50,
          default: 10,
          description: "Maximum number of arrivals to return (1-50, default 10).",
        },
      },
    },
    annotations: READ_ONLY_ANNOTATIONS,
  },
  {
    name: "get_service_details",
    title: "Get Service Details",
    description:
      "Get full live details (previous/subsequent calling points, platform, and delay/cancellation reasons) for an active Darwin service_id returned by a departure or arrival board call.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["service_id"],
      properties: {
        service_id: {
          type: "string",
          minLength: 1,
          maxLength: 128,
          description: "Ephemeral Darwin service_id from a recent board call.",
        },
      },
    },
    annotations: READ_ONLY_ANNOTATIONS,
  },
];

function isRecord(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function rpcResult(id, result) {
  return Response.json({ jsonrpc: "2.0", id, result });
}

function rpcError(id, code, message, status = 200) {
  return Response.json({ jsonrpc: "2.0", id, error: { code, message } }, { status });
}

function logToolCall({ tool, ok, durationMs, errorKind = null }) {
  // Structured single-line JSON log — intentionally excludes arguments, CRS codes, data, and keys.
  console.log(
    JSON.stringify({
      ts: formatLondonIso(new Date()),
      event: "tool_call",
      tool,
      ok,
      duration_ms: Math.round(durationMs * 10) / 10,
      error_kind: errorKind,
    }),
  );
}

class BodyTooLargeError extends Error {}

async function readBoundedJson(request, maxBytes = MAX_BODY_BYTES) {
  const cl = request.headers.get("Content-Length");
  if (cl) {
    const declared = Number(cl);
    if (Number.isFinite(declared) && declared > maxBytes) {
      throw new BodyTooLargeError();
    }
  }
  const reader = request.body?.getReader();
  if (!reader) throw new Error("Empty request body");
  const chunks = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel();
      throw new BodyTooLargeError();
    }
    chunks.push(value);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return JSON.parse(new TextDecoder().decode(merged));
}

function isOriginAllowed(request) {
  const originHeader = request.headers.get("Origin");
  if (!originHeader) return true;
  try {
    const originUrl = new URL(originHeader);
    const requestUrl = new URL(request.url);
    return new Set(["localhost", "127.0.0.1", "[::1]", requestUrl.hostname]).has(
      originUrl.hostname,
    );
  } catch {
    return false;
  }
}

function toolPayloadResult(data) {
  return {
    content: [{ type: "text", text: JSON.stringify(data, null, 2) }],
    structuredContent: data,
    isError: false,
  };
}

async function runTool(toolName, fn, fallbackPayload) {
  const start = performance.now();
  let data;
  try {
    data = await fn();
  } catch (err) {
    const durationMs = performance.now() - start;
    if (err instanceof RDMClientError) {
      logToolCall({ tool: toolName, ok: false, durationMs, errorKind: err.errorKind });
      return toolPayloadResult({
        ...fallbackPayload,
        errors: [err.toDict(toolName)],
      });
    }
    logToolCall({ tool: toolName, ok: false, durationMs, errorKind: "internal_error" });
    return toolPayloadResult({
      ...fallbackPayload,
      errors: [
        {
          source: toolName,
          error_kind: "internal_error",
          message: "Unexpected error while querying National Rail live data.",
        },
      ],
    });
  }

  const durationMs = performance.now() - start;
  const errors = Array.isArray(data.errors) ? data.errors : [];
  const firstErrorKind = errors.length > 0 && isRecord(errors[0]) ? errors[0].error_kind ?? null : null;
  logToolCall({
    tool: toolName,
    ok: errors.length === 0,
    durationMs,
    errorKind: firstErrorKind,
  });
  return toolPayloadResult(data);
}

async function executeTool(name, args, env, opts) {
  if (name === "get_next_departure") {
    const fromCrs = typeof args.from_crs === "string" ? args.from_crs : "";
    const toCrs = typeof args.to_crs === "string" ? args.to_crs : "";
    return runTool(
      "get_next_departure",
      () => getNextDeparture(env, { fromCrs, toCrs }, opts),
      {
        from_crs: fromCrs.trim().toUpperCase(),
        to_crs: toCrs.trim().toUpperCase(),
        timezone: "Europe/London",
        next_departure: null,
        cancelled_before_next: [],
        messages: [],
      },
    );
  }

  if (name === "get_live_departures") {
    const crs = typeof args.crs === "string" ? args.crs : "";
    const filterToCrs = typeof args.filter_to_crs === "string" ? args.filter_to_crs : null;
    const numRows = args.num_rows ?? 10;
    return runTool(
      "get_live_departures",
      () => getLiveDepartures(env, { crs, filterToCrs, numRows }, opts),
      {
        crs: crs.trim().toUpperCase(),
        filter_to_crs: filterToCrs ? filterToCrs.trim().toUpperCase() : null,
        timezone: "Europe/London",
        messages: [],
        departures: [],
      },
    );
  }

  if (name === "get_live_arrivals") {
    const crs = typeof args.crs === "string" ? args.crs : "";
    const filterFromCrs = typeof args.filter_from_crs === "string" ? args.filter_from_crs : null;
    const numRows = args.num_rows ?? 10;
    return runTool(
      "get_live_arrivals",
      () => getLiveArrivals(env, { crs, filterFromCrs, numRows }, opts),
      {
        crs: crs.trim().toUpperCase(),
        filter_from_crs: filterFromCrs ? filterFromCrs.trim().toUpperCase() : null,
        timezone: "Europe/London",
        messages: [],
        arrivals: [],
      },
    );
  }

  if (name === "get_service_details") {
    const serviceId = typeof args.service_id === "string" ? args.service_id : "";
    return runTool(
      "get_service_details",
      () => getServiceDetails(env, { serviceId }, opts),
      {
        service_id: serviceId.trim(),
        timezone: "Europe/London",
        previous_calling_points: [],
        subsequent_calling_points: [],
      },
    );
  }

  return {
    isError: true,
    content: [{ type: "text", text: `Unknown tool: ${name}` }],
  };
}

export async function handleMcpRequest(request, env, ctx, opts = {}) {
  if (!isOriginAllowed(request)) {
    return Response.json({ error: "Forbidden origin" }, { status: 403 });
  }

  if (request.method === "GET" || request.method === "DELETE") {
    return Response.json(
      {
        jsonrpc: "2.0",
        error: { code: -32000, message: "Method not allowed on stateless MCP server." },
        id: null,
      },
      { status: 405, headers: { Allow: "POST" } },
    );
  }

  if (request.method !== "POST") {
    return Response.json(
      { error: "Method not allowed" },
      { status: 405, headers: { Allow: "POST" } },
    );
  }

  let body;
  try {
    body = await readBoundedJson(request, MAX_BODY_BYTES);
  } catch (err) {
    if (err instanceof BodyTooLargeError) {
      return Response.json({ error: "Payload too large" }, { status: 413 });
    }
    return rpcError(null, -32700, "Parse error", 400);
  }

  if (!isRecord(body) || body.jsonrpc !== "2.0" || typeof body.method !== "string") {
    return rpcError(null, -32600, "Invalid Request", 400);
  }

  const hasId = "id" in body && body.id !== undefined;
  const id =
    typeof body.id === "string" || typeof body.id === "number" || body.id === null
      ? body.id
      : null;
  const method = body.method;
  const params = isRecord(body.params) ? body.params : {};

  // JSON-RPC notifications (e.g. notifications/initialized) carry no id
  if (!hasId) {
    return new Response(null, { status: 202 });
  }

  if (method === "initialize") {
    const reqVer = typeof params.protocolVersion === "string" ? params.protocolVersion : "";
    const negotiated = SUPPORTED_PROTOCOL_VERSIONS.includes(reqVer)
      ? reqVer
      : DEFAULT_PROTOCOL_VERSION;
    return rpcResult(id, {
      protocolVersion: negotiated,
      capabilities: { tools: { listChanged: false } },
      serverInfo: { name: "choo-choo-mcp", version: "0.2.0" },
    });
  }

  if (method === "ping") {
    return rpcResult(id, {});
  }

  if (method === "tools/list") {
    return rpcResult(id, { tools: MCP_TOOLS });
  }

  if (method === "tools/call") {
    const toolName = params.name;
    if (typeof toolName !== "string" || toolName.length === 0) {
      return rpcError(id, -32602, "Invalid params: missing tool name.");
    }
    const toolArgs = isRecord(params.arguments) ? params.arguments : {};
    const result = await executeTool(toolName, toolArgs, env, { ...opts, ctx });
    return rpcResult(id, result);
  }

  return rpcError(id, -32601, `Method not found: ${method}`);
}
