# choo-choo (`choo-choo-mcp`)

Zero-dependency **Cloudflare Worker** MCP server for UK National Rail live departures, arrivals, and service details, backed directly by the official **Rail Data Marketplace** Darwin JSON API (`api1.raildata.org.uk`).

## Connector details

- **Runtime:** Cloudflare Workers (zero runtime npm dependencies, ~1 ms cold start, Workers Logs + Traces enabled)
- **Transport:** Stateless Streamable HTTP JSON-RPC 2.0
- **MCP URL path:** **`https://choo-choo.mcp.scot/mcp`** (`/` is also accepted as an alias)
- **Health check:** `GET /healthz` (unauthenticated, returns `200 OK`)
- **Authentication:** `Authorization: Bearer <MCP_API_KEY>` or `X-API-Key: <MCP_API_KEY>` (`MCP_API_KEY` ≥ 32 chars, verified via SHA-256 + `crypto.subtle.timingSafeEqual`; fail-closed by default)
- **Edge caching:** 20-second `caches.default` cache per station board query to protect your Rail Data Marketplace consumer key
- **Timezone:** `Europe/London` (explicit GMT/BST conversion)

## Tools (read-only)

1. `get_next_departure(from_crs, to_crs)` — next non-cancelled direct train, scheduled/expected departure, platform, status, expected arrival at `to_crs`, plus any earlier cancelled services and board messages.
2. `get_live_departures(crs, filter_to_crs?, num_rows=10)` — live departure board with platforms, scheduled/expected times, delays, cancellations, calling points, and `service_id`s.
3. `get_live_arrivals(crs, filter_from_crs?, num_rows=10)` — live arrival board with platforms, scheduled/expected times, delays, cancellations, and `service_id`s.
4. `get_service_details(service_id)` — previous/subsequent calling points and delay/cancellation reasons (falls back to recent cached board calling points + partial `errors` entry if the separate Service Details Marketplace product is not subscribed).

> **Board window:** Darwin live boards cover roughly the next 2 hours, and a service drops off ~2 minutes after its expected departure. Station codes are 3-letter CRS codes (e.g. `GLC` = Glasgow Central, `BPT` = Bishopton).

## Deploy to Cloudflare Workers

1. Subscribe to the free **Live Departure Board** product on [Rail Data Marketplace](https://raildata.org.uk/) and copy your **Consumer Key** from the **Specification** tab.
2. Authenticate Wrangler and deploy:

```bash
npx wrangler login
npx wrangler secret put RDM_API_KEY
npx wrangler secret put MCP_API_KEY   # >= 32 chars; e.g. openssl rand -base64 32

# Optional if subscribed to separate Marketplace products:
# npx wrangler secret put RDM_ARRIVALS_API_KEY
# npx wrangler secret put RDM_ARR_DEP_API_KEY
# npx wrangler secret put RDM_SERVICE_DETAILS_API_KEY

npx wrangler deploy
```

## Test locally

Run the zero-dependency Cloudflare Worker test suite (Node 22+):

```bash
npm test
```

Test your Rail Data Marketplace consumer key live against `GLC` → `BPT` (Python helper):

```bash
cp .env.example .env && chmod 600 .env
# Add RDM_API_KEY to .env
uv sync
uv run rail-smoke-test --probe
uv run rail-smoke-test
```
