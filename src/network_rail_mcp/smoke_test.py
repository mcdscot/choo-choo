"""Live smoke-test CLI for verifying a Rail Data Marketplace consumer key.

Usage:
    uv run rail-smoke-test
    uv run rail-smoke-test --from GLC --to BPT

Loads ``.env`` in the current directory if present (without overriding existing
environment variables) and never prints any API key.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import httpx

from network_rail_mcp.client import RailDataClient, RDMClientError
from network_rail_mcp.config import DEFAULT_DEPARTURES_BASE_URL, Settings

LEGACY_DEPARTURES_BASE_URL = (
    "https://api1.raildata.org.uk/1010-live-departure-board-dep/LDBWS/api/20220120"
)

PROBE_CANDIDATES: list[tuple[str, str, str, str]] = [
    (
        "Live Departure Board (v1.2)",
        "RDM_DEPARTURES_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120",
        "GetDepBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Departure Board (unversioned)",
        "RDM_DEPARTURES_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-departure-board-dep/LDBWS/api/20220120",
        "GetDepBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Arrival & Departure Boards (v1.1)",
        "RDM_ARR_DEP_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep1_1/LDBWS/api/20220120",
        "GetArrDepBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Arrival & Departure Boards (unversioned)",
        "RDM_ARR_DEP_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep/LDBWS/api/20220120",
        "GetArrDepBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Arrival Board (v1.1)",
        "RDM_ARRIVALS_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-arrival-board-arr1_1/LDBWS/api/20220120",
        "GetArrBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Arrival Board (unversioned)",
        "RDM_ARRIVALS_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-arrival-board-arr/LDBWS/api/20220120",
        "GetArrBoardWithDetails/GLC?numRows=1",
    ),
    (
        "Live Next/Fastest Departures (v1.2)",
        "RDM_NEXT_FASTEST_BASE_URL",
        "https://api1.raildata.org.uk/1010-live-next-fastest-departures-dep1_2/LDBWS/api/20220120",
        "GetNextDeparturesWithDetails/GLC/BPT",
    ),
]


def _load_dotenv_if_present(path: Path) -> None:
    if not path.is_file():
        return

    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(
            f"[warn] {path} has permissions {oct(mode)}; lock it down with: chmod 600 {path}",
            file=sys.stderr,
        )

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


async def _run_smoke_test(from_crs: str, to_crs: str) -> int:
    settings = Settings.from_env()
    dep_url, dep_key, _ = settings.departures_endpoint
    if not dep_key:
        print(
            "ERROR: RDM_API_KEY (or RDM_DEPARTURES_API_KEY) is not set.\n"
            "Copy .env.example to .env, chmod 600 .env, add your Rail Data Marketplace\n"
            "consumer key, and re-run: uv run rail-smoke-test",
            file=sys.stderr,
        )
        return 2

    print(f"Testing Rail Data Marketplace direct JSON API ({from_crs} -> {to_crs})")
    print(f"  Departures base URL: {dep_url}")
    print(f"  User-Agent:          {settings.user_agent}")
    print(f"  Timeout:             {settings.rdm_timeout_seconds}s")
    print()

    client = RailDataClient(settings)
    exit_code = 0
    first_service_id: str | None = None

    try:
        # 1. Next departure (GLC -> BPT)
        print(f"1) get_next_departure({from_crs}, {to_crs})")
        try:
            next_dep = await client.get_next_departure(from_crs, to_crs)
            print(json.dumps(next_dep, indent=2))
            if next_dep.get("next_departure"):
                first_service_id = next_dep["next_departure"].get("service_id")
        except RDMClientError as exc:
            exit_code = 1
            print(f"   FAILED: {json.dumps(exc.to_dict(source='get_next_departure'), indent=2)}")
            if (
                exc.status_code in {403, 404}
                and dep_url == DEFAULT_DEPARTURES_BASE_URL
                and not os.environ.get("RDM_DEPARTURES_BASE_URL")
            ):
                print("\n   Probing alternate unversioned slug (1010-live-departure-board-dep)...")
                alt_settings = Settings(
                    rdm_api_key=dep_key,
                    rdm_departures_base_url=LEGACY_DEPARTURES_BASE_URL,
                    rdm_timeout_seconds=settings.rdm_timeout_seconds,
                    user_agent=settings.user_agent,
                )
                alt_client = RailDataClient(alt_settings)
                try:
                    alt_dep = await alt_client.get_next_departure(from_crs, to_crs)
                    print(
                        "   SUCCESS with alternate slug! Set:\n"
                        f"     RDM_DEPARTURES_BASE_URL={LEGACY_DEPARTURES_BASE_URL}"
                    )
                    print(json.dumps(alt_dep, indent=2))
                    if alt_dep.get("next_departure"):
                        first_service_id = alt_dep["next_departure"].get("service_id")
                except RDMClientError as alt_exc:
                    print(
                        "   Alternate slug also failed: "
                        f"{json.dumps(alt_exc.to_dict(source='alt_probe'))}"
                    )
                finally:
                    await alt_client.aclose()

        # 2. Live departures board
        print(f"\n2) get_live_departures({from_crs}, filter_to_crs={to_crs}, num_rows=5)")
        try:
            board = await client.get_live_departures(from_crs, filter_to_crs=to_crs, num_rows=5)
            print(
                f"   OK: {board.get('station_name')} ({board.get('crs')}) — "
                f"{len(board.get('departures', []))} service(s), "
                f"generated_at={board.get('generated_at')}"
            )
            if not first_service_id and board.get("departures"):
                first_service_id = board["departures"][0].get("service_id")
        except RDMClientError as exc:
            exit_code = 1
            print(f"   FAILED: {json.dumps(exc.to_dict(source='get_live_departures'))}")

        # 3. Live arrivals board (separate RDM product unless using combined Arr+Dep)
        print(f"\n3) get_live_arrivals({to_crs}, filter_from_crs={from_crs}, num_rows=5)")
        try:
            arrivals = await client.get_live_arrivals(
                to_crs, filter_from_crs=from_crs, num_rows=5
            )
            print(
                f"   OK: {arrivals.get('station_name')} ({arrivals.get('crs')}) — "
                f"{len(arrivals.get('arrivals', []))} arrival(s)"
            )
        except RDMClientError as exc:
            print(
                "   NOTE (Arrivals is a separate RDM product unless you subscribed to "
                "'Live Arrival Board' or 'Live Arrival and Departure Boards'):\n"
                f"   {json.dumps(exc.to_dict(source='get_live_arrivals'))}"
            )

        # 4. Service details (live or cached board fallback)
        print("\n4) get_service_details(<first_service_id>)")
        if first_service_id:
            try:
                details = await client.get_service_details(first_service_id)
                print(
                    f"   OK (source={details.get('source')}): "
                    f"operator={details.get('operator')}, status={details.get('status')}, "
                    f"subsequent_branches={len(details.get('subsequent_calling_points', []))}, "
                    f"errors={len(details.get('errors', []))}"
                )
                if details.get("errors"):
                    print(f"   Partial errors: {json.dumps(details['errors'])}")
            except RDMClientError as exc:
                print(f"   FAILED: {json.dumps(exc.to_dict(source='get_service_details'))}")
        else:
            print("   SKIPPED: no live service_id returned in steps 1–2.")
    finally:
        await client.aclose()

    return exit_code


async def _run_probe() -> int:
    settings = Settings.from_env()
    key = settings.rdm_api_key or settings.rdm_departures_api_key or settings.rdm_arr_dep_api_key
    if not key:
        print(
            "ERROR: Set RDM_API_KEY in .env (chmod 600) or your environment first.",
            file=sys.stderr,
        )
        return 2

    print("Probing Rail Data Marketplace LDBWS products with your key (key not printed)...\n")
    matches: list[tuple[str, str, str]] = []
    headers = {
        "x-apikey": key,
        "User-Agent": settings.user_agent,
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.rdm_timeout_seconds, connect=2.0),
        follow_redirects=False,
    ) as http:
        for label, env_var, base_url, suffix in PROBE_CANDIDATES:
            url = f"{base_url}/{suffix}"
            try:
                resp = await http.get(url, headers=headers)
                cf = f" cf-ray={resp.headers['cf-ray']}" if resp.headers.get("cf-ray") else ""
                tag = "MATCH" if resp.status_code == 200 else f"HTTP {resp.status_code}"
                print(f"  [{tag:8s}] {label}{cf}")
                if resp.status_code == 200:
                    matches.append((label, env_var, base_url))
            except httpx.RequestError as exc:
                print(f"  [ERROR   ] {label} ({type(exc).__name__})")

    print()
    if matches:
        print("Matched product(s):")
        for label, env_var, base_url in matches:
            print(f"  - {label}")
            print(f"    {env_var}={base_url}")
        return 0

    print(
        "No LDBWS JSON board products returned 200.\n"
        "Check your subscribed products at https://raildata.org.uk/ -> My Account -> "
        "Subscriptions -> open a subscription -> Specification tab."
    )
    return 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Smoke-test your Rail Data Marketplace consumer key against live Darwin JSON."
    )
    parser.add_argument("--from", dest="from_crs", default="GLC", help="Origin CRS (default: GLC)")
    parser.add_argument("--to", dest="to_crs", default="BPT", help="Destination CRS (default: BPT)")
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Identify which Rail Data Marketplace LDBWS product your RDM_API_KEY belongs to.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to optional .env file (default: .env)",
    )
    args = parser.parse_args()

    _load_dotenv_if_present(Path(args.env_file))
    if args.probe:
        raise SystemExit(asyncio.run(_run_probe()))
    raise SystemExit(asyncio.run(_run_smoke_test(args.from_crs, args.to_crs)))


if __name__ == "__main__":
    main()
