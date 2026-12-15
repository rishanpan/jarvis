// The map's aircraft layer asks the Rust bridge for `/api/flights`, and only that.
//
// When the bridge is not running (a plain browser, the QA runner, or an install
// where the bridge service is stopped) that request 404s against the page's own
// origin, the layer reports "FEED UNAVAILABLE / Flight feed HTTP 404", and the user
// is told the internet is down while the server's own feed is answering 200 with
// aircraft. The server already serves that data at /v1/feeds/flights, so this is a
// wiring change, not a new source.
//
// Order matters and is deliberate:
//   1. ask the bridge first, exactly as before, and return its answer untouched
//      when it works, so a working bridge keeps its cache, its `fresh` flag and
//      its source timestamps;
//   2. only when the bridge is absent, 404s or is unreachable, ask the API and
//      translate its rows into the ADS-B shape the layer already reads.
// A failed bridge answer is returned unchanged when the API also fails, so the
// layer's status names the path and code it really got.

import * as api from './api.js';

const FEED_PATH = '/api/flights';

function askedFeed(input) {
  const raw = typeof input === 'string'
    ? input
    : input instanceof URL
      ? input.href
      : input && typeof input.url === 'string' ? input.url : '';
  if (!raw) return null;
  try {
    const parsed = new URL(raw, window.location.href);
    return parsed.pathname === FEED_PATH ? parsed : null;
  } catch {
    return null;
  }
}

// The layer's own row reader (ui/index.html `normalize`) wants ADS-B Exchange
// field names: hex/flight/alt_baro/gs/track/seen_pos. The API returns
// icao24/callsign/alt_ft/ground_speed_kt/track_deg/seen_s.
function adsbRow(row) {
  const alt = Number(row.alt_ft);
  const gs = Number(row.ground_speed_kt);
  const track = Number(row.track_deg);
  const rate = Number(row.vertical_rate_fpm);
  const seen = Number(row.seen_s);
  return {
    hex: String(row.icao24 || '').toLowerCase(),
    flight: String(row.callsign || '').trim().slice(0, 8) || undefined,
    lat: Number(row.lat),
    lon: Number(row.lon),
    alt_baro: Number.isFinite(alt) ? alt : undefined,
    gs: Number.isFinite(gs) ? gs : undefined,
    track: Number.isFinite(track) ? track : undefined,
    baro_rate: Number.isFinite(rate) ? rate : undefined,
    seen_pos: Number.isFinite(seen) ? seen : undefined,
    category: row.category || undefined,
  };
}

async function apiFeed(parsed) {
  const query = parsed.searchParams;
  const lat = Number(query.get('lat'));
  const lon = Number(query.get('lon'));
  const radius = Number(query.get('radius'));
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
  const params = new URLSearchParams({ lat: String(lat), lon: String(lon) });
  if (Number.isFinite(radius)) params.set('radius', String(radius));
  const feed = await api.request(`/v1/feeds/flights?${params.toString()}`);
  const rows = Array.isArray(feed?.aircraft)
    ? feed.aircraft
      .map(adsbRow)
      .filter((row) => row.hex && Number.isFinite(row.lat) && Number.isFinite(row.lon))
    : [];
  const body = JSON.stringify({ ac: rows, now: Math.round(Date.now() / 1000), source: 'jarvis-api' });
  return {
    count: rows.length,
    response: new Response(body, {
      status: 200,
      headers: { 'Content-Type': 'application/json', 'X-Jarvis-Feed': 'api' },
    }),
  };
}

export function installFlightFeedFallback() {
  if (window.__jarvisFlightFallback) return false;
  window.__jarvisFlightFallback = { source: null, rows: 0, at: 0 };
  const baseFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const asked = askedFeed(input);
    if (!asked) return baseFetch(input, init);
    let bridgeAnswer = null;
    try {
      bridgeAnswer = await baseFetch(input, init);
      if (bridgeAnswer.ok) return bridgeAnswer;
    } catch {
      // The bridge is not listening: the fallback below is the whole reason.
    }
    try {
      const answer = await apiFeed(asked);
      if (answer) {
        window.__jarvisFlightFallback = { source: 'api', rows: answer.count, at: Date.now() };
        return answer.response;
      }
    } catch {
      // Keep the bridge's own answer below: it names the status the layer reports.
    }
    if (bridgeAnswer) return bridgeAnswer;
    throw new Error('Flight feed unreachable: no bridge and the server feed did not answer');
  };
  return true;
}
