# Network Rail MCP (`network-rail-mcp`)

Read-only MCP server for UK National Rail live departures, arrivals, and service details, backed directly by the official **Rail Data Marketplace** Darwin JSON API (`api1.raildata.org.uk`).

## Connector details

- **Transport:** Stateless Streamable HTTP (`stateless_http=True`, `json_response=True`)
- **MCP URL path:** **`/mcp`** (canonical; `/` is also accepted as an alias so either root or `/mcp` works cleanly)
- **Health check:** `GET /healthz` (unauthenticated, returns `200 OK`)
- **Authentication:** None required by default (public read-only endpoint). Optional: set `MCP_API_KEY` (≥ 32 chars) to enable `Authorization: Bearer` / `X-API-Key` gating.
- **Timezone:** `Europe/London` (explicit, independent of Fly machine UTC clock)
- **Live endpoint:** `https://choo-choo.mcp.scot/mcp` (Fly app: `choo-choo-mcp-mcdscot`)

## Tools (read-only)

1. `get_next_departure(from_crs, to_crs)` — next non-cancelled direct train, scheduled/expected departure, platform, status, expected arrival at `to_crs`, plus any earlier cancelled services and board messages.
2. `get_live_departures(crs, filter_to_crs?, num_rows=10)` — live departure board with platforms, scheduled/expected times, delays, cancellations, calling points, and `service_id`s.
3. `get_live_arrivals(crs, filter_from_crs?, num_rows=10)` — live arrival board with platforms, scheduled/expected times, delays, cancellations, and `service_id`s.
4. `get_service_details(service_id)` — previous/subsequent calling points and delay/cancellation reasons. If live `GetServiceDetails` returns 401/403 (separate Marketplace subscription) but the service was recently seen on a board call, returns the cached calling points together with a partial `errors` entry.

> **Board window:** Darwin live boards cover roughly the next 2 hours, and a service drops off ~2 minutes after its expected departure. Station codes are 3-letter CRS codes (e.g. `GLC` = Glasgow Central, `BPT` = Bishopton).

## 1. Test your Rail Data Marketplace key locally first

Never commit secrets or paste keys into chat. Create a `0600` git-ignored `.env`:

```bash
cp .env.example .env
chmod 600 .env
```

Add your Rail Data Marketplace **Consumer Key** (from your subscription's **Specification** tab on [raildata.org.uk](https://raildata.org.uk/)) as `RDM_API_KEY`, then run the live smoke test against `GLC` → `BPT`:

```bash
uv sync
uv run rail-smoke-test
```

### Rail Data Marketplace multi-product note

On Rail Data Marketplace, **Live Departure Board**, **Live Arrival Board**, **Live Arrival and Departure Boards**, and **Service Details** are separate free products, each with its own consumer key and Server URL slug:

| Product | Env key | Default base URL |
|---|---|---|
| Live Departure Board | `RDM_API_KEY` (or `RDM_DEPARTURES_API_KEY`) | `https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120` |
| Live Arrival Board | `RDM_ARRIVALS_API_KEY` | `https://api1.raildata.org.uk/1010-live-arrival-board-arr1_1/LDBWS/api/20220120` |
| Combined Arr + Dep *(optional)* | `RDM_ARR_DEP_API_KEY` | `https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep1_1/LDBWS/api/20220120` |
| Service Details | `RDM_SERVICE_DETAILS_API_KEY` | `https://api1.raildata.org.uk/1010-service-details1_2/LDBWS/api/20220120` |

If your first test returns `401` or `403`, check the **Server URL** on your subscription's Specification tab and check for Cloudflare `cf-ray` headers before rotating the key (the client never retries 401/403).

## 2. Run locally

Generate an API key (`>= 32` chars):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set `MCP_API_KEY` and `RDM_API_KEY` in your shell (or `.env`) and start the server:

```bash
set -a; source .env; set +a
uv run network-rail-mcp
```

Verify health check (open) and auth gate:

```bash
curl -s http://127.0.0.1:8080/healthz
```

## 3. Deploy to Fly.io (`lhr`)

```bash
cp fly.example.toml fly.toml
fly launch --no-deploy --copy-config --name choo-choo-mcp-mcdscot --region lhr

fly secrets set RDM_API_KEY="<paste-consumer-key-locally>"

# Optional if using separate Marketplace subscriptions for arrivals / service details:
# fly secrets set RDM_ARRIVALS_API_KEY="..." RDM_SERVICE_DETAILS_API_KEY="..."
# Or if using the combined Live Arrival and Departure Boards product:
# fly secrets set RDM_ARR_DEP_API_KEY="..."

fly deploy
fly certs add choo-choo.mcp.scot
```

## 4. Development & tests

```bash
uv run pytest
uv run ruff check src tests
```
