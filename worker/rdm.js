/** Thin Rail Data Marketplace Darwin LDBWS JSON client for Cloudflare Workers. */

export const DEFAULT_DEPARTURES_BASE_URL =
  "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120";
export const DEFAULT_ARRIVALS_BASE_URL =
  "https://api1.raildata.org.uk/1010-live-arrival-board-arr1_1/LDBWS/api/20220120";
export const DEFAULT_ARR_DEP_BASE_URL =
  "https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep1_1/LDBWS/api/20220120";
export const DEFAULT_SERVICE_DETAILS_BASE_URL =
  "https://api1.raildata.org.uk/1010-service-details1_2/LDBWS/api/20220120";

export const DEFAULT_USER_AGENT = "choo-choo-mcp/0.2.0 (+https://choo-choo.mcp.scot)";
const DEFAULT_TIMEOUT_MS = 3000;
const RETRY_DELAY_MS = 250;
const BOARD_CACHE_TTL_SECONDS = 20;
const SERVICE_CACHE_TTL_SECONDS = 150;

const CRS_RE = /^[A-Z]{3}$/;
const HTML_TAG_RE = /<[^>]+>/g;
const WHITESPACE_RE = /\s+/g;

const LONDON_PARTS_FORMATTER = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Europe/London",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "longOffset",
});

export class RDMClientError extends Error {
  constructor({ errorKind, message, statusCode = null, hint = null, cloudflareRay = null }) {
    super(message);
    this.name = "RDMClientError";
    this.errorKind = errorKind;
    this.statusCode = statusCode;
    this.hint = hint;
    this.cloudflareRay = cloudflareRay;
  }

  toDict(source) {
    const out = {
      source,
      error_kind: this.errorKind,
      message: this.message,
    };
    if (this.statusCode !== null) out.status_code = this.statusCode;
    if (this.hint) out.hint = this.hint;
    if (this.cloudflareRay) out.cloudflare_ray = this.cloudflareRay;
    return out;
  }
}

export function validateCrs(value, fieldName = "crs") {
  if (typeof value !== "string") {
    throw new RDMClientError({
      errorKind: "invalid_crs",
      message: `${fieldName} must be a 3-letter CRS station code (e.g. GLC, BPT).`,
    });
  }
  const cleaned = value.trim().toUpperCase();
  if (!CRS_RE.test(cleaned)) {
    throw new RDMClientError({
      errorKind: "invalid_crs",
      message: `${fieldName} must be a 3-letter CRS station code (e.g. GLC, BPT).`,
    });
  }
  return cleaned;
}

export function formatLondonIso(date = new Date()) {
  const parts = Object.fromEntries(
    LONDON_PARTS_FORMATTER.formatToParts(date).map((p) => [p.type, p.value]),
  );
  const rawOffset = parts.timeZoneName || "GMT";
  const offset = rawOffset === "GMT" ? "+00:00" : rawOffset.replace(/^GMT/, "");
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}:${parts.second}${offset}`;
}

export function toLondonIso(rawTs) {
  if (typeof rawTs !== "string" || rawTs.trim().length === 0) return null;
  const text = rawTs.trim();
  // Trim .NET 7-digit fractional seconds to milliseconds for Date.parse
  const normalized = text.replace(/(\.\d{3})\d+/, "$1");
  const ms = Date.parse(normalized);
  if (Number.isNaN(ms)) return text;
  return formatLondonIso(new Date(ms));
}

function decodeHtmlEntities(str) {
  return str
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&nbsp;/g, " ");
}

function cleanHtmlText(raw) {
  if (typeof raw !== "string") return null;
  const decoded = decodeHtmlEntities(raw);
  const stripped = decoded.replace(HTML_TAG_RE, " ");
  const collapsed = stripped.replace(WHITESPACE_RE, " ").trim();
  return collapsed || null;
}

function extractLocations(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const entry = {
      name: item.locationName ?? null,
      crs: item.crs ?? null,
    };
    if (item.via) entry.via = item.via;
    out.push(entry);
  }
  return out;
}

function extractCallingPointLists(raw) {
  if (!Array.isArray(raw)) return [];
  const result = [];
  for (const group of raw) {
    const pointsRaw = Array.isArray(group)
      ? group
      : group && typeof group === "object"
        ? group.callingPoint
        : null;
    if (!Array.isArray(pointsRaw)) continue;
    const normalizedGroup = [];
    for (const cp of pointsRaw) {
      if (!cp || typeof cp !== "object" || Array.isArray(cp)) continue;
      normalizedGroup.push({
        location_name: cp.locationName ?? null,
        crs: cp.crs ?? null,
        scheduled_time: cp.st ?? null,
        estimated_time: cp.et ?? null,
        actual_time: cp.at ?? null,
        is_cancelled: Boolean(cp.isCancelled),
        cancel_reason: cp.cancelReason ?? null,
        delay_reason: cp.delayReason ?? null,
        length: cp.length ?? null,
      });
    }
    if (normalizedGroup.length > 0) result.push(normalizedGroup);
  }
  return result;
}

function computeStatus({ scheduled, estimated, actual, isCancelled }) {
  if (isCancelled) return "Cancelled";
  if (actual) {
    const low = String(actual).toLowerCase();
    if (low === "on time") return "On time";
    if (low === "cancelled") return "Cancelled";
    return `Actual ${actual}`;
  }
  if (!estimated) return "Unknown";
  const estLow = String(estimated).toLowerCase();
  if (estLow === "on time") return "On time";
  if (estLow === "cancelled") return "Cancelled";
  if (estLow === "delayed") return "Delayed";
  if (scheduled && estimated === scheduled) return "On time";
  return `Delayed (expected ${estimated})`;
}

function normalizeBoardService(raw, { mode, stationName, stationCrs }) {
  const isCancelledFlag = Boolean(raw.isCancelled);
  const std = raw.std ?? null;
  const etd = raw.etd ?? null;
  const sta = raw.sta ?? null;
  const eta = raw.eta ?? null;

  const status =
    mode === "arrival"
      ? computeStatus({
          scheduled: sta,
          estimated: eta,
          actual: null,
          isCancelled:
            isCancelledFlag || (typeof eta === "string" && eta.toLowerCase() === "cancelled"),
        })
      : computeStatus({
          scheduled: std,
          estimated: etd,
          actual: null,
          isCancelled:
            isCancelledFlag || (typeof etd === "string" && etd.toLowerCase() === "cancelled"),
        });

  const subsequent = extractCallingPointLists(raw.subsequentCallingPoints);
  const previous = extractCallingPointLists(raw.previousCallingPoints);

  const service = {
    service_id: raw.serviceID ?? raw.serviceId ?? null,
    operator: raw.operator ?? null,
    operator_code: raw.operatorCode ?? null,
    platform: raw.platform ?? null,
    status,
    is_cancelled: status === "Cancelled",
    cancel_reason: raw.cancelReason ?? null,
    delay_reason: raw.delayReason ?? null,
    length: raw.length ?? null,
    origin: extractLocations(raw.origin),
    destination: extractLocations(raw.destination),
  };

  if (mode === "arrival") {
    service.scheduled_arrival = sta;
    service.expected_arrival = eta;
    if (std) {
      service.scheduled_departure = std;
      service.expected_departure = etd;
    }
  } else {
    service.scheduled_departure = std;
    service.expected_departure = etd;
    if (sta) {
      service.scheduled_arrival = sta;
      service.expected_arrival = eta;
    }
  }

  if (subsequent.length > 0) service.subsequent_calling_points = subsequent;
  if (previous.length > 0) service.previous_calling_points = previous;

  return {
    publicService: service,
    cacheSnapshot: {
      ...service,
      _board_station_name: stationName ?? null,
      _board_station_crs: stationCrs ?? null,
    },
  };
}

function extractMessages(raw) {
  if (!Array.isArray(raw)) return [];
  const messages = [];
  for (const item of raw) {
    let text = null;
    if (item && typeof item === "object") {
      text = cleanHtmlText(item.value ?? item.Value);
    } else if (typeof item === "string") {
      text = cleanHtmlText(item);
    }
    if (text) messages.push(text);
  }
  return messages;
}

function getCache() {
  return typeof caches !== "undefined" && caches.default ? caches.default : null;
}

function cleanEnvString(env, name) {
  const v = env?.[name];
  if (typeof v !== "string") return null;
  const trimmed = v.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function resolveDeparturesEndpoint(env) {
  const depUrl = (cleanEnvString(env, "RDM_DEPARTURES_BASE_URL") || DEFAULT_DEPARTURES_BASE_URL).replace(/\/+$/, "");
  const depKey = cleanEnvString(env, "RDM_DEPARTURES_API_KEY");
  const primaryKey = cleanEnvString(env, "RDM_API_KEY");
  const arrDepKey = cleanEnvString(env, "RDM_ARR_DEP_API_KEY");
  const arrDepUrl = (cleanEnvString(env, "RDM_ARR_DEP_BASE_URL") || DEFAULT_ARR_DEP_BASE_URL).replace(/\/+$/, "");

  if (depKey) return { baseUrl: depUrl, apiKey: depKey, isCombined: false };
  if (arrDepKey && !primaryKey) return { baseUrl: arrDepUrl, apiKey: arrDepKey, isCombined: true };
  return { baseUrl: depUrl, apiKey: primaryKey, isCombined: false };
}

function resolveArrivalsEndpoint(env) {
  const arrUrl = (cleanEnvString(env, "RDM_ARRIVALS_BASE_URL") || DEFAULT_ARRIVALS_BASE_URL).replace(/\/+$/, "");
  const arrKey = cleanEnvString(env, "RDM_ARRIVALS_API_KEY");
  const primaryKey = cleanEnvString(env, "RDM_API_KEY");
  const arrDepKey = cleanEnvString(env, "RDM_ARR_DEP_API_KEY");
  const arrDepUrl = (cleanEnvString(env, "RDM_ARR_DEP_BASE_URL") || DEFAULT_ARR_DEP_BASE_URL).replace(/\/+$/, "");

  if (arrKey) return { baseUrl: arrUrl, apiKey: arrKey, isCombined: false };
  if (arrDepKey) return { baseUrl: arrDepUrl, apiKey: arrDepKey, isCombined: true };
  return { baseUrl: arrUrl, apiKey: primaryKey, isCombined: false };
}

function resolveServiceDetailsEndpoint(env) {
  const baseUrl = (
    cleanEnvString(env, "RDM_SERVICE_DETAILS_BASE_URL") || DEFAULT_SERVICE_DETAILS_BASE_URL
  ).replace(/\/+$/, "");
  const apiKey =
    cleanEnvString(env, "RDM_SERVICE_DETAILS_API_KEY") || cleanEnvString(env, "RDM_API_KEY");
  return { baseUrl, apiKey };
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function fetchRdmJson({ url, apiKey, productLabel, env, fetchImpl, cacheKeyUrl, ctx }) {
  if (!apiKey) {
    throw new RDMClientError({
      errorKind: "missing_api_key",
      message: `No Rail Data Marketplace API key configured for ${productLabel}.`,
      hint: "Set RDM_API_KEY (or the product-specific RDM_*_API_KEY) as a Cloudflare Worker secret.",
    });
  }

  const cache = cacheKeyUrl ? getCache() : null;
  if (cache && cacheKeyUrl) {
    const cachedResp = await cache.match(new Request(cacheKeyUrl));
    if (cachedResp) {
      return await cachedResp.json();
    }
  }

  const timeoutRaw = Number(cleanEnvString(env, "RDM_TIMEOUT_SECONDS"));
  const timeoutMs =
    Number.isFinite(timeoutRaw) && timeoutRaw > 0 ? Math.round(timeoutRaw * 1000) : DEFAULT_TIMEOUT_MS;
  const userAgent = cleanEnvString(env, "RDM_USER_AGENT") || DEFAULT_USER_AGENT;
  const doFetch = fetchImpl || fetch;

  let lastError = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    let response;
    try {
      response = await doFetch(url, {
        method: "GET",
        headers: {
          "x-apikey": apiKey,
          "User-Agent": userAgent,
          Accept: "application/json",
        },
        redirect: "manual",
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (err) {
      const isTimeout = err && (err.name === "TimeoutError" || err.name === "AbortError");
      lastError = new RDMClientError({
        errorKind: isTimeout ? "upstream_timeout" : "upstream_network_error",
        message: isTimeout
          ? `Rail Data Marketplace ${productLabel} timed out after ${timeoutMs / 1000}s.`
          : `Network error contacting Rail Data Marketplace ${productLabel}.`,
      });
      if (attempt === 0) {
        await sleep(RETRY_DELAY_MS);
        continue;
      }
      throw lastError;
    }

    const status = response.status;
    const cfRay = response.headers.get("cf-ray");

    // Never retry 401/403/404/429
    if (status === 401) {
      throw new RDMClientError({
        errorKind: "upstream_auth_error",
        statusCode: 401,
        message: `Rail Data Marketplace returned 401 Unauthorized for ${productLabel}.`,
        hint:
          `Check key/endpoint pairing (whether this consumer key belongs to the ${productLabel} ` +
          "subscription and matching base URL) before rotating the key.",
        cloudflareRay: cfRay,
      });
    }
    if (status === 403) {
      const hint = cfRay
        ? "Cloudflare header (cf-ray) detected: check User-Agent / WAF rules before rotating the key, and verify your subscription covers this product URL."
        : `Verify you are subscribed to the ${productLabel} product on raildata.org.uk and that its consumer key and base URL match the Specification tab — do not rotate the key first.`;
      throw new RDMClientError({
        errorKind: "upstream_forbidden",
        statusCode: 403,
        message: `Rail Data Marketplace returned 403 Forbidden for ${productLabel}.`,
        hint,
        cloudflareRay: cfRay,
      });
    }
    if (status === 404) {
      throw new RDMClientError({
        errorKind: "not_found",
        statusCode: 404,
        message: `Rail Data Marketplace returned 404 Not Found for ${productLabel}.`,
        hint:
          "Check the CRS code / service ID (service IDs expire ~2 minutes after departure) and " +
          "verify the base URL slug matches your RDM Specification tab.",
        cloudflareRay: cfRay,
      });
    }
    if (status === 429) {
      throw new RDMClientError({
        errorKind: "rate_limited",
        statusCode: 429,
        message: `Rail Data Marketplace rate-limited ${productLabel} (429).`,
        cloudflareRay: cfRay,
      });
    }
    if (status >= 500 && status <= 599) {
      lastError = new RDMClientError({
        errorKind: "upstream_server_error",
        statusCode: status,
        message: `Rail Data Marketplace ${productLabel} returned HTTP ${status}.`,
        cloudflareRay: cfRay,
      });
      if (attempt === 0) {
        await sleep(RETRY_DELAY_MS);
        continue;
      }
      throw lastError;
    }
    if (status < 200 || status >= 300) {
      throw new RDMClientError({
        errorKind: "upstream_http_error",
        statusCode: status,
        message: `Rail Data Marketplace ${productLabel} returned HTTP ${status}.`,
        cloudflareRay: cfRay,
      });
    }

    let data;
    try {
      data = await response.json();
    } catch {
      throw new RDMClientError({
        errorKind: "invalid_json",
        statusCode: status,
        message: `Rail Data Marketplace ${productLabel} returned invalid JSON.`,
      });
    }

    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new RDMClientError({
        errorKind: "unexpected_payload",
        statusCode: status,
        message: `Rail Data Marketplace ${productLabel} returned a non-object JSON payload.`,
      });
    }

    if (cache && cacheKeyUrl) {
      const cachePut = cache.put(
        new Request(cacheKeyUrl),
        new Response(JSON.stringify(data), {
          headers: {
            "Content-Type": "application/json",
            "Cache-Control": `public, max-age=${BOARD_CACHE_TTL_SECONDS}`,
          },
        }),
      );
      if (ctx && typeof ctx.waitUntil === "function") {
        ctx.waitUntil(cachePut);
      } else {
        await cachePut;
      }
    }

    return data;
  }

  throw lastError;
}

function serviceCacheKey(serviceId) {
  return `https://cache.choo-choo.internal/service/${encodeURIComponent(serviceId)}`;
}

function storeServicesInCache(snapshots, generatedAt, ctx) {
  const cache = getCache();
  if (!cache || snapshots.length === 0) return;

  const writes = snapshots
    .filter((s) => typeof s.service_id === "string" && s.service_id.length > 0)
    .slice(0, 25)
    .map((s) =>
      cache.put(
        new Request(serviceCacheKey(s.service_id)),
        new Response(JSON.stringify({ ...s, _generated_at: generatedAt }), {
          headers: {
            "Content-Type": "application/json",
            "Cache-Control": `public, max-age=${SERVICE_CACHE_TTL_SECONDS}`,
          },
        }),
      ),
    );

  if (writes.length === 0) return;
  const all = Promise.all(writes);
  if (ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(all);
  }
}

async function readServiceFromCache(serviceId) {
  const cache = getCache();
  if (!cache) return null;
  const hit = await cache.match(new Request(serviceCacheKey(serviceId)));
  if (!hit) return null;
  try {
    return await hit.json();
  } catch {
    return null;
  }
}

export async function getLiveDepartures(
  env,
  { crs, filterToCrs = null, numRows = 10 },
  { fetchImpl, ctx } = {},
) {
  const stationCrs = validateCrs(crs, "crs");
  const filterCrs = filterToCrs ? validateCrs(filterToCrs, "filter_to_crs") : null;
  const clampedRows = Math.max(1, Math.min(50, Math.trunc(Number(numRows) || 10)));

  const { baseUrl, apiKey, isCombined } = resolveDeparturesEndpoint(env);
  const endpoint = isCombined ? "GetArrDepBoardWithDetails" : "GetDepBoardWithDetails";
  const target = new URL(`${baseUrl}/${endpoint}/${stationCrs}`);
  target.searchParams.set("numRows", String(clampedRows));
  if (filterCrs) {
    target.searchParams.set("filterCrs", filterCrs);
    target.searchParams.set("filterType", "to");
  }

  const cacheKeyUrl = `https://cache.choo-choo.internal/board/dep/${stationCrs}?filter=${filterCrs || ""}&rows=${clampedRows}&combined=${isCombined ? 1 : 0}`;
  const payload = await fetchRdmJson({
    url: target.toString(),
    apiKey,
    productLabel: "Live Departure Board",
    env,
    fetchImpl,
    cacheKeyUrl,
    ctx,
  });

  const generatedAt = toLondonIso(payload.generatedAt);
  const stationName = payload.locationName ?? null;
  const resolvedCrs = payload.crs || stationCrs;
  let rawServices = payload.trainServices ?? [];
  const errors = [];

  if (!Array.isArray(rawServices)) {
    errors.push({
      source: "trainServices",
      error_kind: "unexpected_payload",
      message: "Upstream trainServices field was not a list.",
    });
    rawServices = [];
  }

  const departures = [];
  const snapshots = [];
  for (let i = 0; i < rawServices.length; i++) {
    const rawSvc = rawServices[i];
    if (!rawSvc || typeof rawSvc !== "object" || Array.isArray(rawSvc)) {
      errors.push({
        source: `trainServices[${i}]`,
        error_kind: "malformed_service",
        message: "Skipped malformed service entry.",
      });
      continue;
    }
    if (isCombined && !rawSvc.std) continue;
    const { publicService, cacheSnapshot } = normalizeBoardService(rawSvc, {
      mode: "departure",
      stationName,
      stationCrs: resolvedCrs,
    });
    departures.push(publicService);
    snapshots.push(cacheSnapshot);
  }

  storeServicesInCache(snapshots, generatedAt, ctx);

  return {
    station_name: stationName,
    crs: resolvedCrs,
    filter_to_crs: filterCrs,
    filter_location_name: payload.filterLocationName ?? null,
    generated_at: generatedAt,
    timezone: "Europe/London",
    platforms_available: payload.platformAvailable ?? null,
    messages: extractMessages(payload.nrccMessages),
    departures,
    errors,
  };
}

export async function getLiveArrivals(
  env,
  { crs, filterFromCrs = null, numRows = 10 },
  { fetchImpl, ctx } = {},
) {
  const stationCrs = validateCrs(crs, "crs");
  const filterCrs = filterFromCrs ? validateCrs(filterFromCrs, "filter_from_crs") : null;
  const clampedRows = Math.max(1, Math.min(50, Math.trunc(Number(numRows) || 10)));

  const { baseUrl, apiKey, isCombined } = resolveArrivalsEndpoint(env);
  const endpoint = isCombined ? "GetArrDepBoardWithDetails" : "GetArrBoardWithDetails";
  const target = new URL(`${baseUrl}/${endpoint}/${stationCrs}`);
  target.searchParams.set("numRows", String(clampedRows));
  if (filterCrs) {
    target.searchParams.set("filterCrs", filterCrs);
    target.searchParams.set("filterType", "from");
  }

  const cacheKeyUrl = `https://cache.choo-choo.internal/board/arr/${stationCrs}?filter=${filterCrs || ""}&rows=${clampedRows}&combined=${isCombined ? 1 : 0}`;
  const payload = await fetchRdmJson({
    url: target.toString(),
    apiKey,
    productLabel: isCombined ? "Live Arrival and Departure Boards" : "Live Arrival Board",
    env,
    fetchImpl,
    cacheKeyUrl,
    ctx,
  });

  const generatedAt = toLondonIso(payload.generatedAt);
  const stationName = payload.locationName ?? null;
  const resolvedCrs = payload.crs || stationCrs;
  let rawServices = payload.trainServices ?? [];
  const errors = [];

  if (!Array.isArray(rawServices)) {
    errors.push({
      source: "trainServices",
      error_kind: "unexpected_payload",
      message: "Upstream trainServices field was not a list.",
    });
    rawServices = [];
  }

  const arrivals = [];
  const snapshots = [];
  for (let i = 0; i < rawServices.length; i++) {
    const rawSvc = rawServices[i];
    if (!rawSvc || typeof rawSvc !== "object" || Array.isArray(rawSvc)) {
      errors.push({
        source: `trainServices[${i}]`,
        error_kind: "malformed_service",
        message: "Skipped malformed service entry.",
      });
      continue;
    }
    if (isCombined && !rawSvc.sta) continue;
    const { publicService, cacheSnapshot } = normalizeBoardService(rawSvc, {
      mode: "arrival",
      stationName,
      stationCrs: resolvedCrs,
    });
    arrivals.push(publicService);
    snapshots.push(cacheSnapshot);
  }

  storeServicesInCache(snapshots, generatedAt, ctx);

  return {
    station_name: stationName,
    crs: resolvedCrs,
    filter_from_crs: filterCrs,
    filter_location_name: payload.filterLocationName ?? null,
    generated_at: generatedAt,
    timezone: "Europe/London",
    platforms_available: payload.platformAvailable ?? null,
    messages: extractMessages(payload.nrccMessages),
    arrivals,
    errors,
  };
}

export async function getNextDeparture(env, { fromCrs, toCrs }, opts = {}) {
  const originCrs = validateCrs(fromCrs, "from_crs");
  const destCrs = validateCrs(toCrs, "to_crs");

  const board = await getLiveDepartures(
    env,
    { crs: originCrs, filterToCrs: destCrs, numRows: 10 },
    opts,
  );

  let nextTrain = null;
  const cancelledEarlier = [];

  for (const svc of board.departures) {
    if (svc.is_cancelled) {
      cancelledEarlier.push({
        scheduled_departure: svc.scheduled_departure,
        status: svc.status,
        cancel_reason: svc.cancel_reason,
        service_id: svc.service_id,
      });
      continue;
    }
    nextTrain = svc;
    break;
  }

  let destinationStop = null;
  if (nextTrain && Array.isArray(nextTrain.subsequent_calling_points)) {
    for (const branch of nextTrain.subsequent_calling_points) {
      for (const cp of branch) {
        if ((cp.crs || "").toUpperCase() === destCrs) {
          destinationStop = {
            location_name: cp.location_name,
            crs: cp.crs,
            scheduled_arrival: cp.scheduled_time,
            expected_arrival: cp.estimated_time,
            actual_arrival: cp.actual_time,
            is_cancelled: Boolean(cp.is_cancelled),
          };
          break;
        }
      }
      if (destinationStop) break;
    }
  }

  const nextSummary = nextTrain
    ? {
        service_id: nextTrain.service_id,
        scheduled_departure: nextTrain.scheduled_departure,
        expected_departure: nextTrain.expected_departure,
        platform: nextTrain.platform,
        status: nextTrain.status,
        operator: nextTrain.operator,
        length: nextTrain.length,
        destination: nextTrain.destination,
        delay_reason: nextTrain.delay_reason,
        destination_stop: destinationStop,
      }
    : null;

  return {
    from_station: board.station_name,
    from_crs: originCrs,
    to_station: board.filter_location_name || destinationStop?.location_name || null,
    to_crs: destCrs,
    generated_at: board.generated_at,
    timezone: "Europe/London",
    next_departure: nextSummary,
    cancelled_before_next: cancelledEarlier,
    messages: board.messages,
    errors: board.errors,
  };
}

export async function getServiceDetails(env, { serviceId }, { fetchImpl, ctx } = {}) {
  if (typeof serviceId !== "string" || serviceId.trim().length === 0) {
    throw new RDMClientError({
      errorKind: "invalid_service_id",
      message: "service_id must be a non-empty Darwin serviceID from a board call.",
    });
  }
  const cleanedId = serviceId.trim();
  const { baseUrl, apiKey } = resolveServiceDetailsEndpoint(env);
  const url = `${baseUrl}/GetServiceDetails/${encodeURIComponent(cleanedId)}`;

  let payload;
  try {
    payload = await fetchRdmJson({
      url,
      apiKey,
      productLabel: "Service Details",
      env,
      fetchImpl,
      cacheKeyUrl: null,
      ctx,
    });
  } catch (err) {
    if (err instanceof RDMClientError) {
      const cached = await readServiceFromCache(cleanedId);
      if (cached) {
        return {
          service_id: cleanedId,
          location_name: cached._board_station_name ?? null,
          crs: cached._board_station_crs ?? null,
          generated_at: cached._generated_at ?? null,
          timezone: "Europe/London",
          operator: cached.operator ?? null,
          operator_code: cached.operator_code ?? null,
          platform: cached.platform ?? null,
          scheduled_departure: cached.scheduled_departure ?? null,
          expected_departure: cached.expected_departure ?? null,
          actual_departure: null,
          scheduled_arrival: cached.scheduled_arrival ?? null,
          expected_arrival: cached.expected_arrival ?? null,
          actual_arrival: null,
          status: cached.status ?? null,
          is_cancelled: Boolean(cached.is_cancelled),
          cancel_reason: cached.cancel_reason ?? null,
          delay_reason: cached.delay_reason ?? null,
          length: cached.length ?? null,
          previous_calling_points: cached.previous_calling_points ?? [],
          subsequent_calling_points: cached.subsequent_calling_points ?? [],
          source: "board_cache_fallback",
          errors: [err.toDict("GetServiceDetails")],
        };
      }
    }
    throw err;
  }

  const isCancelled = Boolean(payload.isCancelled);
  const std = payload.std ?? null;
  const etd = payload.etd ?? null;
  const atd = payload.atd ?? null;
  const sta = payload.sta ?? null;
  const eta = payload.eta ?? null;
  const ata = payload.ata ?? null;

  const status = computeStatus({
    scheduled: std || sta,
    estimated: etd || eta,
    actual: atd || ata,
    isCancelled,
  });

  return {
    service_id: cleanedId,
    location_name: payload.locationName ?? null,
    crs: payload.crs ?? null,
    generated_at: toLondonIso(payload.generatedAt),
    timezone: "Europe/London",
    operator: payload.operator ?? null,
    operator_code: payload.operatorCode ?? null,
    platform: payload.platform ?? null,
    scheduled_departure: std,
    expected_departure: etd,
    actual_departure: atd,
    scheduled_arrival: sta,
    expected_arrival: eta,
    actual_arrival: ata,
    status,
    is_cancelled: status === "Cancelled",
    cancel_reason: payload.cancelReason ?? null,
    delay_reason: payload.delayReason ?? null,
    overdue_message: payload.overdueMessage ?? null,
    length: payload.length ?? null,
    previous_calling_points: extractCallingPointLists(payload.previousCallingPoints),
    subsequent_calling_points: extractCallingPointLists(payload.subsequentCallingPoints),
    source: "live",
    errors: [],
  };
}
