import assert from "node:assert/strict";
import test from "node:test";

import { createWorkerHandler } from "../worker/index.js";
import { DEFAULT_DEPARTURES_BASE_URL, toLondonIso } from "../worker/rdm.js";

const VALID_MCP_KEY = "k".repeat(40);
const RDM_KEY = "secret-rdm-key-never-log-me";

const GLC_TO_BPT_PAYLOAD = {
  generatedAt: "2026-12-08T12:15:30.1234567Z",
  locationName: "Glasgow Central",
  crs: "GLC",
  filterLocationName: "Bishopton",
  platformAvailable: true,
  nrccMessages: [{ value: "<P>Escalators out of order at <B>Glasgow Central</B>.</P>" }],
  trainServices: [
    {
      std: "12:20",
      etd: "Cancelled",
      platform: "10",
      operator: "ScotRail",
      operatorCode: "SR",
      isCancelled: true,
      cancelReason: "Fault on this train.",
      serviceID: "svc-cancelled",
      origin: [{ locationName: "Glasgow Central", crs: "GLC" }],
      destination: [{ locationName: "Gourock", crs: "GRK" }],
    },
    {
      std: "12:35",
      etd: "12:38",
      platform: "14R",
      operator: "ScotRail",
      operatorCode: "SR",
      length: 3,
      serviceID: "svc/live+1==",
      origin: [{ locationName: "Glasgow Central", crs: "GLC" }],
      destination: [{ locationName: "Gourock", crs: "GRK" }],
      subsequentCallingPoints: [
        {
          callingPoint: [
            { locationName: "Bishopton", crs: "BPT", st: "12:51", et: "12:54" },
          ],
        },
      ],
    },
  ],
};

function makeEnv(overrides = {}) {
  return {
    MCP_API_KEY: VALID_MCP_KEY,
    RDM_API_KEY: RDM_KEY,
    ...overrides,
  };
}

test("GET /healthz is open and sets security headers", async () => {
  const worker = createWorkerHandler();
  const resp = await worker.fetch(new Request("https://choo-choo.mcp.scot/healthz"), makeEnv(), {});
  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("x-content-type-options"), "nosniff");
  assert.equal(resp.headers.get("cache-control"), "no-store");
  assert.equal(resp.headers.get("referrer-policy"), "no-referrer");
  const body = await resp.json();
  assert.equal(body.status, "ok");
  assert.equal(body.auth_required, true);
  assert.equal(body.timezone, "Europe/London");
  assert.deepEqual(body.mcp_paths, ["/mcp", "/"]);
});

test("fails closed when MCP_API_KEY is missing or short", async () => {
  const worker = createWorkerHandler();
  const req = new Request("https://choo-choo.mcp.scot/mcp", {
    method: "POST",
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" }),
  });
  const resp = await worker.fetch(req, makeEnv({ MCP_API_KEY: "too-short" }), {});
  assert.equal(resp.status, 500);
});

test("rejects missing or invalid API key on both / and /mcp", async () => {
  const worker = createWorkerHandler();
  for (const path of ["/", "/mcp"]) {
    const r1 = await worker.fetch(
      new Request(`https://choo-choo.mcp.scot${path}`, { method: "POST", body: "{}" }),
      makeEnv(),
      {},
    );
    assert.equal(r1.status, 401);
    assert.match(r1.headers.get("www-authenticate") || "", /^Bearer/);

    const r2 = await worker.fetch(
      new Request(`https://choo-choo.mcp.scot${path}`, {
        method: "POST",
        headers: { Authorization: "Bearer wrong-token" },
        body: "{}",
      }),
      makeEnv(),
      {},
    );
    assert.equal(r2.status, 401);
  }
});

test("rejects untrusted browser Origin header", async () => {
  const worker = createWorkerHandler();
  const resp = await worker.fetch(
    new Request("https://choo-choo.mcp.scot/mcp", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${VALID_MCP_KEY}`,
        Origin: "https://evil.example",
      },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" }),
    }),
    makeEnv(),
    {},
  );
  assert.equal(resp.status, 403);
});

test("serves initialize, notifications/initialized, tools/list, and get_next_departure on /mcp and /", async () => {
  const seenRequests = [];
  const fetchImpl = async (url, init) => {
    seenRequests.push({ url, headers: init.headers });
    assert.equal(
      url,
      `${DEFAULT_DEPARTURES_BASE_URL}/GetDepBoardWithDetails/GLC?numRows=10&filterCrs=BPT&filterType=to`,
    );
    assert.equal(init.headers["x-apikey"], RDM_KEY);
    assert.match(init.headers["User-Agent"], /^choo-choo-mcp\//);
    return Response.json(GLC_TO_BPT_PAYLOAD);
  };

  const worker = createWorkerHandler({ fetchImpl });

  // Both Bearer on /mcp and X-API-Key on /
  for (const [path, authHeader] of [
    ["/mcp", { Authorization: `Bearer ${VALID_MCP_KEY}` }],
    ["/", { "X-API-Key": VALID_MCP_KEY }],
  ]) {
    const initResp = await worker.fetch(
      new Request(`https://choo-choo.mcp.scot${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeader },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "initialize",
          params: { protocolVersion: "2025-03-26", capabilities: {}, clientInfo: { name: "t", version: "1" } },
        }),
      }),
      makeEnv(),
      {},
    );
    assert.equal(initResp.status, 200);
    const initJson = await initResp.json();
    assert.equal(initJson.result.protocolVersion, "2025-03-26");

    const notifResp = await worker.fetch(
      new Request(`https://choo-choo.mcp.scot${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeader },
        body: JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
      }),
      makeEnv(),
      {},
    );
    assert.equal(notifResp.status, 202);

    const listResp = await worker.fetch(
      new Request(`https://choo-choo.mcp.scot${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeader },
        body: JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }),
      }),
      makeEnv(),
      {},
    );
    assert.equal(listResp.status, 200);
    const tools = (await listResp.json()).result.tools.map((t) => t.name);
    assert.deepEqual(tools, [
      "get_next_departure",
      "get_live_departures",
      "get_live_arrivals",
      "get_service_details",
    ]);
  }

  // Live tool call with structured logging verification (no secrets or CRS codes in logs)
  const logs = [];
  const origLog = console.log;
  console.log = (msg) => logs.push(msg);
  try {
    const callResp = await worker.fetch(
      new Request("https://choo-choo.mcp.scot/mcp", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${VALID_MCP_KEY}` },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 3,
          method: "tools/call",
          params: { name: "get_next_departure", arguments: { from_crs: "glc", to_crs: "bpt" } },
        }),
      }),
      makeEnv(),
      {},
    );
    assert.equal(callResp.status, 200);
    const rpc = await callResp.json();
    assert.equal(rpc.result.isError, false);
    const payload = rpc.result.structuredContent;
    assert.equal(payload.from_crs, "GLC");
    assert.equal(payload.to_crs, "BPT");
    assert.equal(payload.next_departure.platform, "14R");
    assert.equal(payload.next_departure.status, "Delayed (expected 12:38)");
    assert.equal(payload.next_departure.destination_stop.expected_arrival, "12:54");
    assert.equal(payload.cancelled_before_next.length, 1);
    assert.deepEqual(payload.messages, ["Escalators out of order at Glasgow Central ."]);
    assert.deepEqual(payload.errors, []);
  } finally {
    console.log = origLog;
  }

  assert.equal(logs.length, 1);
  const parsedLog = JSON.parse(logs[0]);
  assert.equal(parsedLog.event, "tool_call");
  assert.equal(parsedLog.tool, "get_next_departure");
  assert.equal(parsedLog.ok, true);
  assert.equal(parsedLog.error_kind, null);
  assert.ok(!logs[0].includes("GLC"));
  assert.ok(!logs[0].includes("BPT"));
  assert.ok(!logs[0].includes(RDM_KEY));
  assert.ok(!logs[0].includes(VALID_MCP_KEY));
});

test("retries once on 5xx and never retries 401/403", async () => {
  let calls = 0;
  const retryFetch = async () => {
    calls++;
    if (calls === 1) return new Response("unavailable", { status: 503 });
    return Response.json({
      generatedAt: "2026-07-01T12:00:00Z",
      locationName: "Glasgow Central",
      crs: "GLC",
      trainServices: [],
    });
  };
  const workerRetry = createWorkerHandler({ fetchImpl: retryFetch });
  const r = await workerRetry.fetch(
    new Request("https://choo-choo.mcp.scot/mcp", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${VALID_MCP_KEY}` },
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: { name: "get_live_departures", arguments: { crs: "GLC" } },
      }),
    }),
    makeEnv(),
    {},
  );
  const data = (await r.json()).result.structuredContent;
  assert.equal(calls, 2);
  assert.equal(data.generated_at, "2026-07-01T13:00:00+01:00");

  let authCalls = 0;
  const forbiddenFetch = async () => {
    authCalls++;
    return new Response("blocked", { status: 403, headers: { "cf-ray": "ray123-LHR" } });
  };
  const worker403 = createWorkerHandler({ fetchImpl: forbiddenFetch });
  const r403 = await worker403.fetch(
    new Request("https://choo-choo.mcp.scot/mcp", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${VALID_MCP_KEY}` },
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "get_live_departures", arguments: { crs: "GLC" } },
      }),
    }),
    makeEnv(),
    {},
  );
  const data403 = (await r403.json()).result.structuredContent;
  assert.equal(authCalls, 1);
  assert.equal(data403.errors[0].error_kind, "upstream_forbidden");
  assert.equal(data403.errors[0].cloudflare_ray, "ray123-LHR");
});

test("toLondonIso converts winter GMT and summer BST cleanly", () => {
  assert.equal(toLondonIso("2026-12-08T12:15:30.1234567Z"), "2026-12-08T12:15:30+00:00");
  assert.equal(toLondonIso("2026-07-01T12:15:30Z"), "2026-07-01T13:15:30+01:00");
});
