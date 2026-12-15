use std::collections::{HashMap, VecDeque};
use std::env;
use std::fmt::Write as _;
use std::future::Future;
use std::hash::Hash;
use std::io::Read;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use axum::body::Body;
use axum::extract::{Query, State};
use axum::http::header::{
    ACCESS_CONTROL_ALLOW_CREDENTIALS, ACCESS_CONTROL_ALLOW_HEADERS,
    ACCESS_CONTROL_ALLOW_METHODS, ACCESS_CONTROL_ALLOW_ORIGIN, ACCESS_CONTROL_MAX_AGE,
    CACHE_CONTROL, CONTENT_TYPE, HOST, ORIGIN, RETRY_AFTER, USER_AGENT, VARY,
};
use axum::http::{HeaderMap, HeaderValue, Request, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::Router;
use bytes::Bytes;
use flate2::read::GzDecoder;
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::net::TcpListener;

const BRIDGE_USER_AGENT: &str = "JarvisUI/1.8";

/// Clock abstraction to allow deterministic testing of TTLs and rate-limit budgets.
pub trait Clock: Send + Sync + 'static {
    fn now_instant(&self) -> Instant;
    fn now_unix_secs(&self) -> u64;
}

#[derive(Debug, Default, Clone, Copy)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now_instant(&self) -> Instant {
        Instant::now()
    }

    fn now_unix_secs(&self) -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0)
    }
}

/// Configuration for the bridge server and upstream endpoints.
#[derive(Clone)]
pub struct Config {
    pub port: u16,
    pub clock: Arc<dyn Clock>,
    pub flights_cache_ttl: Duration,
    pub aircraft_cache_ttl: Duration,
    pub history_cache_ttl: Duration,
    pub route_cache_ttl: Duration,
    pub airport_cache_ttl: Duration,
    pub tle_cache_ttl: Duration,
    pub news_cache_ttl: Duration,
    pub ais_cache_ttl: Duration,
    pub flights_min_interval: Duration,
    pub flights_daily_budget: usize,
    pub flights_daily_window: Duration,
    pub aishub_key: Option<String>,
    pub adsb_lol_base: String,
    pub adsbdb_base: String,
    pub aviationweather_base: String,
    pub celestrak_url: String,
    pub bbc_rss_url: String,
    pub aishub_url: String,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            port: 8765,
            clock: Arc::new(SystemClock),
            flights_cache_ttl: Duration::from_secs(300),
            aircraft_cache_ttl: Duration::from_secs(3600),
            history_cache_ttl: Duration::from_secs(300),
            route_cache_ttl: Duration::from_secs(3600),
            airport_cache_ttl: Duration::from_secs(300),
            tle_cache_ttl: Duration::from_secs(7200),
            news_cache_ttl: Duration::from_secs(300),
            ais_cache_ttl: Duration::from_secs(300),
            flights_min_interval: Duration::from_secs(10),
            flights_daily_budget: 450,
            flights_daily_window: Duration::from_secs(86400),
            aishub_key: env::var("JARVIS_AISHUB_KEY").ok().filter(|s| !s.trim().is_empty()),
            adsb_lol_base: "https://api.adsb.lol".to_string(),
            adsbdb_base: "https://api.adsbdb.com".to_string(),
            aviationweather_base: "https://aviationweather.gov".to_string(),
            celestrak_url: "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=TLE"
                .to_string(),
            bbc_rss_url: "https://feeds.bbci.co.uk/news/world/rss.xml".to_string(),
            aishub_url: "https://data.aishub.net/ws.php".to_string(),
        }
    }
}

/// Bounded FIFO/LRU-style cache with explicit TTL expiration.
struct TtlCache<K, V> {
    max_entries: usize,
    entries: HashMap<K, (Instant, V)>,
    order: VecDeque<K>,
}

impl<K: Eq + Hash + Clone, V: Clone> TtlCache<K, V> {
    fn new(max_entries: usize) -> Self {
        Self {
            max_entries,
            entries: HashMap::with_capacity(max_entries),
            order: VecDeque::with_capacity(max_entries),
        }
    }

    fn get(&mut self, key: &K, now: Instant, ttl: Duration) -> Option<V> {
        if let Some((inserted_at, val)) = self.entries.get(key) {
            if now.saturating_duration_since(*inserted_at) < ttl {
                return Some(val.clone());
            }
        }
        self.entries.remove(key);
        self.order.retain(|k| k != key);
        None
    }

    fn insert(&mut self, key: K, val: V, now: Instant) {
        if self.entries.contains_key(&key) {
            self.order.retain(|k| k != &key);
        } else if self.entries.len() >= self.max_entries {
            while let Some(oldest) = self.order.pop_front() {
                if self.entries.remove(&oldest).is_some() {
                    break;
                }
            }
        }
        self.entries.insert(key.clone(), (now, val));
        self.order.push_back(key);
    }
}

struct FlightsRateState {
    last_upstream_call: Option<Instant>,
    call_timestamps: VecDeque<Instant>,
    blocked_until: Option<Instant>,
}

impl FlightsRateState {
    fn new() -> Self {
        Self {
            last_upstream_call: None,
            call_timestamps: VecDeque::with_capacity(512),
            blocked_until: None,
        }
    }
}

#[derive(Clone)]
struct CachedBytes {
    status: StatusCode,
    body: Bytes,
}

pub struct AppState {
    cfg: Config,
    client: reqwest::Client,
    flights_cache: Mutex<TtlCache<(i64, i64, u32), Bytes>>,
    flights_rate: Mutex<FlightsRateState>,
    aircraft_cache: Mutex<TtlCache<String, CachedBytes>>,
    history_cache: Mutex<TtlCache<String, CachedBytes>>,
    route_cache: Mutex<TtlCache<(String, Option<i64>, Option<i64>), CachedBytes>>,
    airport_cache: Mutex<TtlCache<String, CachedBytes>>,
    tle_cache: Mutex<TtlCache<(), Bytes>>,
    news_cache: Mutex<TtlCache<(), Bytes>>,
    ais_cache: Mutex<TtlCache<(), Bytes>>,
}

impl AppState {
    pub fn new(cfg: Config) -> Result<Arc<Self>> {
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(12))
            .user_agent(BRIDGE_USER_AGENT)
            .no_gzip()
            .no_brotli()
            .no_deflate()
            .build()
            .context("failed to build reqwest rustls client")?;

        Ok(Arc::new(Self {
            cfg,
            client,
            flights_cache: Mutex::new(TtlCache::new(24)),
            flights_rate: Mutex::new(FlightsRateState::new()),
            aircraft_cache: Mutex::new(TtlCache::new(512)),
            history_cache: Mutex::new(TtlCache::new(128)),
            route_cache: Mutex::new(TtlCache::new(512)),
            airport_cache: Mutex::new(TtlCache::new(256)),
            tle_cache: Mutex::new(TtlCache::new(1)),
            news_cache: Mutex::new(TtlCache::new(1)),
            ais_cache: Mutex::new(TtlCache::new(1)),
        }))
    }
}

/// Build the Axum router using default configuration (port 8765).
pub fn router() -> Router {
    router_with(Config::default()).expect("default router initialization must succeed")
}

/// Build the Axum router with a custom `Config`.
pub fn router_with(cfg: Config) -> Result<Router> {
    let state = AppState::new(cfg)?;
    Ok(build_router_from_state(state))
}

fn build_router_from_state(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/api/flights", get(handle_flights))
        .route("/api", get(handle_flights))
        .route("/api/aircraft", get(handle_aircraft))
        .route("/api/history", get(handle_history))
        .route("/api/route", get(handle_route))
        .route("/api/airport", get(handle_airport))
        .route("/api/tle", get(handle_tle))
        .route("/api/news", get(handle_news))
        .route("/api/ais", get(handle_ais))
        .route("/api/system", get(handle_system))
        .fallback(handle_not_found)
        .layer(middleware::from_fn_with_state(
            state.clone(),
            security_and_headers_middleware,
        ))
        .with_state(state)
}

/// Serve the bridge on `127.0.0.1:<port>` with default configuration.
pub async fn serve(port: u16) -> Result<()> {
    let cfg = Config {
        port,
        ..Config::default()
    };
    serve_with(port, cfg).await
}

/// Serve the bridge on `127.0.0.1:<port>` with explicit configuration.
pub async fn serve_with(port: u16, mut cfg: Config) -> Result<()> {
    cfg.port = port;
    let app = router_with(cfg)?;
    let addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), port);
    let listener = TcpListener::bind(addr)
        .await
        .with_context(|| format!("failed to bind to {addr}"))?;
    axum::serve(listener, app)
        .await
        .context("axum server exited with error")
}

// ---------------------------------------------------------------------------
// Security & Global Header Middleware
// ---------------------------------------------------------------------------

async fn security_and_headers_middleware(
    State(state): State<Arc<AppState>>,
    req: Request<Body>,
    next: Next,
) -> Response {
    let port = state.cfg.port;
    let expected_ip_host = format!("127.0.0.1:{port}");
    let expected_local_host = format!("localhost:{port}");

    let host_ok = req
        .headers()
        .get(HOST)
        .and_then(|v| v.to_str().ok())
        .map(|h| {
            let h_lower = h.trim().to_ascii_lowercase();
            h_lower == expected_ip_host || h_lower == expected_local_host
        })
        .unwrap_or(false);

    if !host_ok {
        let mut resp = json_error(StatusCode::FORBIDDEN, "Invalid host");
        apply_global_headers(resp.headers_mut());
        return resp;
    }

    // The webview is a different origin from this server (http(s)://tauri.localhost
    // against 127.0.0.1:8790), so every response the page reads needs the origin
    // echoed back. Never "*": the allowed set is explicit and small.
    let origin = match req.headers().get(ORIGIN) {
        Some(value) => match allowed_origin(value, port) {
            Some(origin) => Some(origin),
            None => {
                let mut resp = json_error(StatusCode::FORBIDDEN, "Invalid origin");
                apply_global_headers(resp.headers_mut());
                return resp;
            }
        },
        None => None,
    };

    // Preflight: answer it here, so the router never needs OPTIONS routes.
    if req.method() == axum::http::Method::OPTIONS {
        if let Some(ref origin) = origin {
            let mut resp = Response::new(Body::empty());
            *resp.status_mut() = StatusCode::NO_CONTENT;
            apply_global_headers(resp.headers_mut());
            apply_cors_headers(resp.headers_mut(), origin);
            return resp;
        }
    }

    let mut resp = next.run(req).await;
    apply_global_headers(resp.headers_mut());
    if let Some(origin) = origin {
        apply_cors_headers(resp.headers_mut(), &origin);
    }
    resp
}

/// The two Tauri webview origins and this server's own loopback origins. Anything
/// else is refused rather than silently given a permissive header.
fn allowed_origin(value: &HeaderValue, port: u16) -> Option<HeaderValue> {
    let raw = value
        .to_str()
        .ok()?
        .trim()
        .trim_end_matches('/')
        .to_ascii_lowercase();
    let allowed = raw == format!("http://127.0.0.1:{port}")
        || raw == format!("http://localhost:{port}")
        || raw == "http://tauri.localhost"
        || raw == "https://tauri.localhost";
    if allowed {
        Some(value.clone())
    } else {
        None
    }
}

fn apply_cors_headers(headers: &mut HeaderMap, origin: &HeaderValue) {
    headers.insert(ACCESS_CONTROL_ALLOW_ORIGIN, origin.clone());
    headers.insert(
        ACCESS_CONTROL_ALLOW_CREDENTIALS,
        HeaderValue::from_static("true"),
    );
    headers.insert(
        ACCESS_CONTROL_ALLOW_METHODS,
        HeaderValue::from_static("GET, POST, OPTIONS"),
    );
    headers.insert(
        ACCESS_CONTROL_ALLOW_HEADERS,
        HeaderValue::from_static(
            "content-type, authorization, x-body-encoding, x-requested-with",
        ),
    );
    headers.insert(ACCESS_CONTROL_MAX_AGE, HeaderValue::from_static("600"));
    headers.insert(VARY, HeaderValue::from_static("Origin"));
}

fn apply_global_headers(headers: &mut HeaderMap) {
    headers.insert(CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert(
        "X-Content-Type-Options",
        HeaderValue::from_static("nosniff"),
    );
}

fn json_error(status: StatusCode, msg: &str) -> Response {
    let body = serde_json::to_vec(&json!({ "error": msg }))
        .unwrap_or_else(|_| br#"{"error":"Internal error"}"#.to_vec());
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .body(Body::from(body))
        .unwrap_or_else(|_| Response::new(Body::from(r#"{"error":"Internal error"}"#)))
}

fn json_error_with_retry(status: StatusCode, msg: &str, retry_after_secs: u64) -> Response {
    let mut resp = json_error(status, msg);
    if let Ok(val) = HeaderValue::from_str(&retry_after_secs.max(1).to_string()) {
        resp.headers_mut().insert(RETRY_AFTER, val);
    }
    resp
}

fn json_bytes_response(status: StatusCode, body: Bytes) -> Response {
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .body(Body::from(body))
        .unwrap_or_else(|_| json_error(StatusCode::INTERNAL_SERVER_ERROR, "Response build error"))
}

async fn handle_not_found() -> Response {
    json_error(StatusCode::NOT_FOUND, "Not found")
}

// ---------------------------------------------------------------------------
// Upstream Fetch Helpers (Non-blocking streaming with strict byte caps)
// ---------------------------------------------------------------------------

enum FetchError {
    HttpStatus(StatusCode, Option<u64>),
    TransportOrLimit,
}

async fn fetch_bounded_bytes(
    client: &reqwest::Client,
    req: reqwest::RequestBuilder,
    max_bytes: usize,
) -> std::result::Result<Bytes, FetchError> {
    let resp = req
        .send()
        .await
        .map_err(|_| FetchError::TransportOrLimit)?;

    let status = resp.status();
    if !status.is_success() {
        let retry_after = resp
            .headers()
            .get(RETRY_AFTER)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.trim().parse::<u64>().ok());
        return Err(FetchError::HttpStatus(status, retry_after));
    }

    if let Some(len) = resp.content_length() {
        if len as usize > max_bytes {
            return Err(FetchError::TransportOrLimit);
        }
    }

    let mut stream = resp.bytes_stream();
    let mut buf = Vec::new();
    while let Some(chunk_res) = stream.next().await {
        let chunk = chunk_res.map_err(|_| FetchError::TransportOrLimit)?;
        if buf.len().saturating_add(chunk.len()) > max_bytes {
            return Err(FetchError::TransportOrLimit);
        }
        buf.extend_from_slice(&chunk);
    }

    Ok(Bytes::from(buf))
}

// ---------------------------------------------------------------------------
// 1) /api/flights & /api
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
struct FlightsQuery {
    lat: Option<String>,
    lon: Option<String>,
    radius: Option<String>,
    fresh: Option<String>,
}

async fn handle_flights(
    State(state): State<Arc<AppState>>,
    Query(q): Query<FlightsQuery>,
) -> Response {
    let Some((lat, lon, radius)) = parse_geo_params(&q) else {
        return json_error(StatusCode::BAD_REQUEST, "Invalid search area");
    };

    let fresh = q.fresh.as_deref() == Some("1");
    let cache_key = (
        (lat * 1000.0).round() as i64,
        (lon * 1000.0).round() as i64,
        radius,
    );
    let now = state.cfg.clock.now_instant();

    if !fresh {
        if let Ok(mut cache) = state.flights_cache.lock() {
            if let Some(cached) = cache.get(&cache_key, now, state.cfg.flights_cache_ttl) {
                return json_bytes_response(StatusCode::OK, cached);
            }
        }
    }

    // Check rate limits, upstream 429 block window, and daily budget
    {
        let Ok(mut rate) = state.flights_rate.lock() else {
            return json_error(StatusCode::INTERNAL_SERVER_ERROR, "State lock error");
        };

        if let Some(blocked_until) = rate.blocked_until {
            if now < blocked_until {
                let rem = blocked_until.saturating_duration_since(now).as_secs().max(1);
                return json_error_with_retry(
                    StatusCode::TOO_MANY_REQUESTS,
                    "Upstream rate limited",
                    rem,
                );
            }
            rate.blocked_until = None;
        }

        if let Some(last_call) = rate.last_upstream_call {
            let elapsed = now.saturating_duration_since(last_call);
            if elapsed < state.cfg.flights_min_interval {
                let wait = (state.cfg.flights_min_interval - elapsed)
                    .as_secs()
                    .max(1);
                return json_error_with_retry(
                    StatusCode::TOO_MANY_REQUESTS,
                    "Local refresh interval",
                    wait,
                );
            }
        }

        let window = state.cfg.flights_daily_window;
        while let Some(&oldest) = rate.call_timestamps.front() {
            if now.saturating_duration_since(oldest) >= window {
                rate.call_timestamps.pop_front();
            } else {
                break;
            }
        }

        if rate.call_timestamps.len() >= state.cfg.flights_daily_budget {
            let wait = rate
                .call_timestamps
                .front()
                .map(|&oldest| {
                    window
                        .saturating_sub(now.saturating_duration_since(oldest))
                        .as_secs()
                        .max(1)
                })
                .unwrap_or(60);
            return json_error_with_retry(
                StatusCode::TOO_MANY_REQUESTS,
                "Local daily safety budget reached",
                wait,
            );
        }

        // Reserve upstream budget slot before issuing network request
        rate.last_upstream_call = Some(now);
        rate.call_timestamps.push_back(now);
    }

    let url = format!(
        "{}/v2/point/{}/{}/{}",
        state.cfg.adsb_lol_base.trim_end_matches('/'),
        lat,
        lon,
        radius
    );
    // Bound the upstream call. Without this the bridge sat on a hung socket for
    // 12 s and the Doctor's "Aircraft feed" row timed out on a request that never
    // answered (run 49138276249: B-03 AT1 failed on exactly that). The panel asks
    // every 900 ms, so an answer that arrives after a few seconds is useless
    // anyway: 6 s here turns a hang into an honest 502 the caller can read.
    let req = state
        .client
        .get(&url)
        .header(USER_AGENT, BRIDGE_USER_AGENT)
        .timeout(Duration::from_secs(6));

    match fetch_bounded_bytes(&state.client, req, 8_000_000).await {
        Ok(bytes) => {
            let valid = serde_json::from_slice::<Value>(&bytes)
                .ok()
                .and_then(|v| v.get("ac").and_then(|ac| ac.as_array()).map(|_| ()))
                .is_some();

            if !valid {
                return json_error(StatusCode::BAD_GATEWAY, "Upstream feed unavailable");
            }

            if let Ok(mut cache) = state.flights_cache.lock() {
                cache.insert(cache_key, bytes.clone(), state.cfg.clock.now_instant());
            }

            json_bytes_response(StatusCode::OK, bytes)
        }
        Err(FetchError::HttpStatus(StatusCode::TOO_MANY_REQUESTS, retry_after)) => {
            let backoff = retry_after.unwrap_or(300).max(1);
            if let Ok(mut rate) = state.flights_rate.lock() {
                rate.blocked_until =
                    Some(state.cfg.clock.now_instant() + Duration::from_secs(backoff));
            }
            json_error_with_retry(
                StatusCode::TOO_MANY_REQUESTS,
                "Upstream rate limited",
                backoff,
            )
        }
        Err(_) => json_error(StatusCode::BAD_GATEWAY, "Upstream feed unavailable"),
    }
}

fn parse_geo_params(q: &FlightsQuery) -> Option<(f64, f64, u32)> {
    let lat: f64 = q.lat.as_deref()?.trim().parse().ok()?;
    let lon: f64 = q.lon.as_deref()?.trim().parse().ok()?;
    let radius: u32 = q.radius.as_deref()?.trim().parse().ok()?;

    if !lat.is_finite() || !(-90.0..=90.0).contains(&lat) {
        return None;
    }
    if !lon.is_finite() || !(-180.0..=180.0).contains(&lon) {
        return None;
    }
    if !(25..=250).contains(&radius) {
        return None;
    }
    Some((lat, lon, radius))
}

// ---------------------------------------------------------------------------
// 2) /api/aircraft
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
struct HexQuery {
    hex: Option<String>,
}

fn validate_icao_hex(raw: Option<&str>) -> Option<String> {
    let s = raw?.trim();
    if s.len() == 6 && s.chars().all(|c| c.is_ascii_hexdigit()) {
        Some(s.to_ascii_lowercase())
    } else {
        None
    }
}

async fn handle_aircraft(
    State(state): State<Arc<AppState>>,
    Query(q): Query<HexQuery>,
) -> Response {
    let Some(hex) = validate_icao_hex(q.hex.as_deref()) else {
        return json_error(StatusCode::BAD_REQUEST, "Invalid aircraft");
    };

    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.aircraft_cache.lock() {
        if let Some(cached) = cache.get(&hex, now, state.cfg.aircraft_cache_ttl) {
            return json_bytes_response(cached.status, cached.body);
        }
    }

    let url = format!(
        "{}/v0/aircraft/{}",
        state.cfg.adsbdb_base.trim_end_matches('/'),
        hex
    );
    let req = state.client.get(&url);

    match fetch_bounded_bytes(&state.client, req, 2_000_000).await {
        Ok(bytes) => {
            if serde_json::from_slice::<Value>(&bytes).is_err() {
                return json_error(StatusCode::BAD_GATEWAY, "Aircraft details unavailable");
            }
            if let Ok(mut cache) = state.aircraft_cache.lock() {
                cache.insert(
                    hex,
                    CachedBytes {
                        status: StatusCode::OK,
                        body: bytes.clone(),
                    },
                    state.cfg.clock.now_instant(),
                );
            }
            json_bytes_response(StatusCode::OK, bytes)
        }
        Err(FetchError::HttpStatus(StatusCode::NOT_FOUND, _)) => {
            json_error(StatusCode::NOT_FOUND, "Aircraft details unavailable")
        }
        Err(_) => json_error(StatusCode::BAD_GATEWAY, "Aircraft details unavailable"),
    }
}

// ---------------------------------------------------------------------------
// 3) /api/history
// ---------------------------------------------------------------------------

#[derive(Debug, Serialize, Deserialize, PartialEq)]
pub struct HistoryPoint {
    pub lat: f64,
    pub lon: f64,
    pub alt: Option<f64>,
    #[serde(rename = "geomAlt")]
    pub geom_alt: Option<f64>,
    pub fix: i64,
}

#[derive(Debug, Serialize, Deserialize, PartialEq)]
pub struct HistoryResponse {
    pub points: Vec<HistoryPoint>,
    pub source: &'static str,
    pub scope: &'static str,
}

async fn handle_history(
    State(state): State<Arc<AppState>>,
    Query(q): Query<HexQuery>,
) -> Response {
    let Some(hex) = validate_icao_hex(q.hex.as_deref()) else {
        return json_error(StatusCode::BAD_REQUEST, "Invalid aircraft");
    };

    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.history_cache.lock() {
        if let Some(cached) = cache.get(&hex, now, state.cfg.history_cache_ttl) {
            return json_bytes_response(cached.status, cached.body);
        }
    }

    let suffix = &hex[4..6];
    let url = format!("https://adsb.lol/data/traces/{suffix}/trace_full_{hex}.json");
    let req = state.client.get(&url).header("Accept-Encoding", "gzip");

    let raw_bytes = match fetch_bounded_bytes(&state.client, req, 4_000_000).await {
        Ok(b) => b,
        Err(FetchError::HttpStatus(StatusCode::NOT_FOUND, _)) => {
            let err_body = Bytes::from_static(br#"{"error":"Historical track unavailable"}"#);
            if let Ok(mut cache) = state.history_cache.lock() {
                cache.insert(
                    hex,
                    CachedBytes {
                        status: StatusCode::NOT_FOUND,
                        body: err_body.clone(),
                    },
                    state.cfg.clock.now_instant(),
                );
            }
            return json_bytes_response(StatusCode::NOT_FOUND, err_body);
        }
        Err(_) => return json_error(StatusCode::BAD_GATEWAY, "Historical track unavailable"),
    };

    let json_bytes = match maybe_gunzip_bounded(raw_bytes, 12_000_000).await {
        Ok(b) => b,
        Err(_) => return json_error(StatusCode::BAD_GATEWAY, "Historical track unavailable"),
    };

    let Some(points) = parse_history_trace(&json_bytes) else {
        return json_error(StatusCode::BAD_GATEWAY, "Historical track unavailable");
    };

    let (status, body) = if points.is_empty() {
        (
            StatusCode::NOT_FOUND,
            Bytes::from_static(br#"{"error":"Historical track unavailable"}"#),
        )
    } else {
        let payload = HistoryResponse {
            points,
            source: "adsb.lol public trace",
            scope: "latest reported leg",
        };
        match serde_json::to_vec(&payload) {
            Ok(v) => (StatusCode::OK, Bytes::from(v)),
            Err(_) => {
                return json_error(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "Serialization error",
                )
            }
        }
    };

    if let Ok(mut cache) = state.history_cache.lock() {
        cache.insert(
            hex,
            CachedBytes {
                status,
                body: body.clone(),
            },
            state.cfg.clock.now_instant(),
        );
    }

    json_bytes_response(status, body)
}

async fn maybe_gunzip_bounded(raw: Bytes, max_decompressed: usize) -> Result<Bytes> {
    if raw.len() >= 2 && raw[0] == 0x1f && raw[1] == 0x8b {
        tokio::task::spawn_blocking(move || -> Result<Bytes> {
            let mut decoder = GzDecoder::new(&raw[..]);
            let mut out = Vec::new();
            let mut chunk = [0u8; 8192];
            loop {
                let n = decoder
                    .read(&mut chunk)
                    .context("gzip decompression failed")?;
                if n == 0 {
                    break;
                }
                if out.len().saturating_add(n) > max_decompressed {
                    anyhow::bail!("decompressed trace exceeded maximum size");
                }
                out.extend_from_slice(&chunk[..n]);
            }
            Ok(Bytes::from(out))
        })
        .await
        .context("decompression task panicked")?
    } else {
        if raw.len() > max_decompressed {
            anyhow::bail!("trace exceeded maximum size");
        }
        Ok(raw)
    }
}

/// Parse adsb.lol full trace JSON into normalized `HistoryPoint` records.
pub fn parse_history_trace(raw_json: &[u8]) -> Option<Vec<HistoryPoint>> {
    let root: Value = serde_json::from_slice(raw_json).ok()?;
    let base_ts = root.get("timestamp").and_then(|v| v.as_f64())?;
    if !base_ts.is_finite() {
        return None;
    }

    let trace = root.get("trace").and_then(|v| v.as_array())?;
    let mut points = Vec::new();

    for row_val in trace {
        let Some(row) = row_val.as_array() else {
            continue;
        };
        if row.len() < 7 {
            continue;
        }

        let Some(t) = row[0].as_f64() else {
            continue;
        };
        let Some(lat) = row[1].as_f64() else {
            continue;
        };
        let Some(lon) = row[2].as_f64() else {
            continue;
        };

        if !t.is_finite() || !lat.is_finite() || !lon.is_finite() {
            continue;
        }
        if lat.abs() > 90.0 || lon.abs() > 180.0 {
            continue;
        }

        let flags = row[6]
            .as_i64()
            .or_else(|| row[6].as_u64().map(|u| u as i64))
            .or_else(|| row[6].as_f64().map(|f| f as i64))
            .unwrap_or(0);

        // Bit 1 set -> new leg starts; reset accumulated points so only latest leg remains.
        if (flags & 2) != 0 {
            points.clear();
        }

        // Bit 0 set -> skip point.
        if (flags & 1) != 0 {
            continue;
        }

        let alt = match &row[3] {
            Value::String(s) if s == "ground" => Some(0.0),
            Value::Number(n) => n.as_f64().filter(|v| v.is_finite()),
            _ => None,
        };

        let geom_alt = row
            .get(10)
            .and_then(|v| v.as_f64())
            .filter(|v| v.is_finite());

        let fix_f = (base_ts + t) * 1000.0;
        if !fix_f.is_finite() {
            continue;
        }
        let fix = fix_f.round() as i64;

        points.push(HistoryPoint {
            lat,
            lon,
            alt,
            geom_alt,
            fix,
        });
    }

    Some(points)
}

// ---------------------------------------------------------------------------
// 4) /api/route
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
struct RouteQuery {
    call: Option<String>,
    lat: Option<String>,
    lon: Option<String>,
}

fn validate_callsign(raw: Option<&str>) -> Option<String> {
    let s = raw?.trim();
    if (2..=8).contains(&s.len())
        && s.chars()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit())
    {
        Some(s.to_string())
    } else {
        None
    }
}

fn parse_optional_coord(lat_str: Option<&str>, lon_str: Option<&str>) -> Option<(f64, f64)> {
    let lat: f64 = lat_str?.trim().parse().ok()?;
    let lon: f64 = lon_str?.trim().parse().ok()?;
    if lat.is_finite() && (-90.0..=90.0).contains(&lat) && lon.is_finite() && (-180.0..=180.0).contains(&lon) {
        Some((lat, lon))
    } else {
        None
    }
}

async fn handle_route(
    State(state): State<Arc<AppState>>,
    Query(q): Query<RouteQuery>,
) -> Response {
    let Some(call) = validate_callsign(q.call.as_deref()) else {
        return json_error(StatusCode::BAD_REQUEST, "Invalid callsign");
    };

    let coords = parse_optional_coord(q.lat.as_deref(), q.lon.as_deref());
    let cache_key = (
        call.clone(),
        coords.map(|(lat, _)| lat.round() as i64),
        coords.map(|(_, lon)| lon.round() as i64),
    );

    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.route_cache.lock() {
        if let Some(cached) = cache.get(&cache_key, now, state.cfg.route_cache_ttl) {
            return json_bytes_response(cached.status, cached.body);
        }
    }

    let mut upstream_failed = false;
    let mut resolved_route: Option<Value> = None;

    // Primary: adsb.lol routeset (only when lat/lon are present and valid)
    if let Some((lat, lon)) = coords {
        let url = format!(
            "{}/api/0/routeset",
            state.cfg.adsb_lol_base.trim_end_matches('/')
        );
        let payload = json!({
            "planes": [{
                "callsign": call,
                "lat": lat,
                "lng": lon
            }]
        });
        let req = state.client.post(&url).json(&payload);
        match fetch_bounded_bytes(&state.client, req, 1_000_000).await {
            Ok(bytes) => {
                if let Ok(val) = serde_json::from_slice::<Value>(&bytes) {
                    resolved_route = extract_adsb_lol_routeset(&val);
                } else {
                    upstream_failed = true;
                }
            }
            Err(_) => {
                upstream_failed = true;
            }
        }
    }

    // Fallback: adsbdb callsign endpoint
    if resolved_route.is_none() {
        let url = format!(
            "{}/v0/callsign/{}",
            state.cfg.adsbdb_base.trim_end_matches('/'),
            call
        );
        let req = state.client.get(&url);
        match fetch_bounded_bytes(&state.client, req, 1_000_000).await {
            Ok(bytes) => {
                if let Ok(val) = serde_json::from_slice::<Value>(&bytes) {
                    if let Some(fr) = val
                        .get("response")
                        .and_then(|r| r.get("flightroute"))
                        .filter(|fr| !fr.is_null())
                    {
                        resolved_route = Some(fr.clone());
                    }
                } else {
                    upstream_failed = true;
                }
            }
            Err(FetchError::HttpStatus(StatusCode::NOT_FOUND, _)) => {}
            Err(_) => {
                upstream_failed = true;
            }
        }
    }

    if let Some(route_val) = resolved_route {
        let wrapped = json!({
            "response": {
                "flightroute": route_val
            }
        });
        let Ok(vec) = serde_json::to_vec(&wrapped) else {
            return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
        };
        let bytes = Bytes::from(vec);
        if let Ok(mut cache) = state.route_cache.lock() {
            cache.insert(
                cache_key,
                CachedBytes {
                    status: StatusCode::OK,
                    body: bytes.clone(),
                },
                state.cfg.clock.now_instant(),
            );
        }
        return json_bytes_response(StatusCode::OK, bytes);
    }

    if upstream_failed {
        json_error(StatusCode::BAD_GATEWAY, "Route unavailable")
    } else {
        let err_body = Bytes::from_static(br#"{"error":"Route unavailable"}"#);
        if let Ok(mut cache) = state.route_cache.lock() {
            cache.insert(
                cache_key,
                CachedBytes {
                    status: StatusCode::NOT_FOUND,
                    body: err_body.clone(),
                },
                state.cfg.clock.now_instant(),
            );
        }
        json_bytes_response(StatusCode::NOT_FOUND, err_body)
    }
}

/// Evaluate the adsb.lol routeset acceptance rule:
/// list of length 1, `_airports` of length 2, and `plausible` truthy (1, true, or "1").
pub fn extract_adsb_lol_routeset(val: &Value) -> Option<Value> {
    let arr = val.as_array()?;
    if arr.len() != 1 {
        return None;
    }
    let item = &arr[0];
    let plausible = match item.get("plausible") {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64() == Some(1) || n.as_f64() == Some(1.0),
        Some(Value::String(s)) => s.trim() == "1" || s.trim().eq_ignore_ascii_case("true"),
        _ => false,
    };
    if !plausible {
        return None;
    }

    let airports = item.get("_airports")?.as_array()?;
    if airports.len() != 2 {
        return None;
    }

    let map_airport = |a: &Value| -> Value {
        json!({
            "iata_code": a.get("iata").cloned().unwrap_or(Value::Null),
            "icao_code": a.get("icao").cloned().unwrap_or(Value::Null),
            "municipality": a.get("location").cloned().unwrap_or(Value::Null),
            "name": a.get("name").cloned().unwrap_or(Value::Null),
            "latitude": a.get("lat").cloned().unwrap_or(Value::Null),
            "longitude": a.get("lon").cloned().unwrap_or(Value::Null),
        })
    };

    Some(json!({
        "origin": map_airport(&airports[0]),
        "destination": map_airport(&airports[1]),
        "source": "adsb.lol"
    }))
}

// ---------------------------------------------------------------------------
// 5) /api/airport
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
struct AirportQuery {
    icao: Option<String>,
}

fn validate_icao_code(raw: Option<&str>) -> Option<String> {
    let s = raw?.trim();
    if s.len() == 4 && s.chars().all(|c| c.is_ascii_alphanumeric()) {
        Some(s.to_ascii_uppercase())
    } else {
        None
    }
}

async fn handle_airport(
    State(state): State<Arc<AppState>>,
    Query(q): Query<AirportQuery>,
) -> Response {
    let Some(code) = validate_icao_code(q.icao.as_deref()) else {
        return json_error(StatusCode::BAD_REQUEST, "Invalid ICAO code");
    };

    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.airport_cache.lock() {
        if let Some(cached) = cache.get(&code, now, state.cfg.airport_cache_ttl) {
            return json_bytes_response(cached.status, cached.body);
        }
    }

    let base = state.cfg.aviationweather_base.trim_end_matches('/');
    let airport_url = format!("{base}/api/data/airport?ids={code}&format=json");
    let metar_url = format!("{base}/api/data/metar?ids={code}&format=json");

    let airport_fut = fetch_json_array_or_empty(&state.client, &airport_url);
    let metar_fut = fetch_json_array_or_empty(&state.client, &metar_url);

    let (airport_arr, metar_arr) = tokio::join!(airport_fut, metar_fut);

    if airport_arr.is_empty() && metar_arr.is_empty() {
        return json_error(StatusCode::NOT_FOUND, "No airport or METAR data");
    }

    let body_val = json!({
        "airport": airport_arr,
        "metar": metar_arr
    });
    let Ok(vec) = serde_json::to_vec(&body_val) else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
    };
    let bytes = Bytes::from(vec);

    if let Ok(mut cache) = state.airport_cache.lock() {
        cache.insert(
            code,
            CachedBytes {
                status: StatusCode::OK,
                body: bytes.clone(),
            },
            state.cfg.clock.now_instant(),
        );
    }

    json_bytes_response(StatusCode::OK, bytes)
}

async fn fetch_json_array_or_empty(client: &reqwest::Client, url: &str) -> Vec<Value> {
    let req = client.get(url);
    match fetch_bounded_bytes(client, req, 2_000_000).await {
        Ok(bytes) => serde_json::from_slice::<Value>(&bytes)
            .ok()
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default(),
        Err(_) => Vec::new(),
    }
}

// ---------------------------------------------------------------------------
// 6) /api/tle
// ---------------------------------------------------------------------------

async fn handle_tle(State(state): State<Arc<AppState>>) -> Response {
    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.tle_cache.lock() {
        if let Some(cached) = cache.get(&(), now, state.cfg.tle_cache_ttl) {
            return json_bytes_response(StatusCode::OK, cached);
        }
    }

    let req = state.client.get(&state.cfg.celestrak_url);
    let bytes = match fetch_bounded_bytes(&state.client, req, 100_000).await {
        Ok(b) => b,
        Err(_) => return json_error(StatusCode::BAD_GATEWAY, "Upstream data unavailable"),
    };

    let Ok(text) = std::str::from_utf8(&bytes) else {
        return json_error(StatusCode::BAD_GATEWAY, "Upstream data unavailable");
    };

    let has_tle_line_1 = text.lines().any(|line| line.starts_with("1 "));
    if !has_tle_line_1 {
        return json_error(StatusCode::BAD_GATEWAY, "Upstream data unavailable");
    }

    let Ok(vec) = serde_json::to_vec(&json!({ "tle": text })) else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
    };
    let out = Bytes::from(vec);

    if let Ok(mut cache) = state.tle_cache.lock() {
        cache.insert((), out.clone(), state.cfg.clock.now_instant());
    }

    json_bytes_response(StatusCode::OK, out)
}

// ---------------------------------------------------------------------------
// 7) /api/news
// ---------------------------------------------------------------------------

#[derive(Debug, Serialize, Deserialize, PartialEq)]
pub struct NewsItem {
    pub title: String,
    pub link: String,
    pub date: String,
}

async fn handle_news(State(state): State<Arc<AppState>>) -> Response {
    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.news_cache.lock() {
        if let Some(cached) = cache.get(&(), now, state.cfg.news_cache_ttl) {
            return json_bytes_response(StatusCode::OK, cached);
        }
    }

    let req = state.client.get(&state.cfg.bbc_rss_url);
    let bytes = match fetch_bounded_bytes(&state.client, req, 1_000_000).await {
        Ok(b) => b,
        Err(_) => return json_error(StatusCode::BAD_GATEWAY, "Upstream feed unavailable"),
    };

    let Ok(xml_str) = std::str::from_utf8(&bytes) else {
        return json_error(StatusCode::BAD_GATEWAY, "Upstream feed unavailable");
    };

    let Some(items) = parse_rss_items(xml_str) else {
        return json_error(StatusCode::BAD_GATEWAY, "Upstream feed unavailable");
    };

    let Ok(vec) = serde_json::to_vec(&json!({ "items": items })) else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
    };
    let out = Bytes::from(vec);

    if let Ok(mut cache) = state.news_cache.lock() {
        cache.insert((), out.clone(), state.cfg.clock.now_instant());
    }

    json_bytes_response(StatusCode::OK, out)
}

/// Parse RSS XML extracting up to 25 items from `./channel/item`.
pub fn parse_rss_items(xml: &str) -> Option<Vec<NewsItem>> {
    let doc = roxmltree::Document::parse(xml).ok()?;
    let root = doc.root_element();
    let channel = root
        .children()
        .find(|n| n.is_element() && n.tag_name().name() == "channel")?;

    let mut items = Vec::new();
    for item_node in channel
        .children()
        .filter(|n| n.is_element() && n.tag_name().name() == "item")
        .take(25)
    {
        let mut title = String::new();
        let mut link = String::new();
        let mut date = String::new();

        for child in item_node.children().filter(|n| n.is_element()) {
            match child.tag_name().name() {
                "title" => {
                    title = child.text().unwrap_or("").trim().to_string();
                }
                "link" => {
                    link = child.text().unwrap_or("").trim().to_string();
                }
                "pubDate" => {
                    date = child.text().unwrap_or("").trim().to_string();
                }
                _ => {}
            }
        }

        items.push(NewsItem { title, link, date });
    }

    Some(items)
}

// ---------------------------------------------------------------------------
// 8) /api/ais
// ---------------------------------------------------------------------------

async fn handle_ais(State(state): State<Arc<AppState>>) -> Response {
    let Some(ref api_key) = state.cfg.aishub_key else {
        return json_error(
            StatusCode::FORBIDDEN,
            "AISHub membership key not configured",
        );
    };

    let now = state.cfg.clock.now_instant();
    if let Ok(mut cache) = state.ais_cache.lock() {
        if let Some(cached) = cache.get(&(), now, state.cfg.ais_cache_ttl) {
            return json_bytes_response(StatusCode::OK, cached);
        }
    }

    let url = format!(
        "{}?username={}&format=1&output=json&compress=0",
        state.cfg.aishub_url,
        percent_encode_query_component(api_key)
    );
    let req = state.client.get(&url);

    let bytes = match fetch_bounded_bytes(&state.client, req, 30_000_000).await {
        Ok(b) => b,
        Err(_) => return json_error(StatusCode::BAD_GATEWAY, "AIS provider rejected request"),
    };

    let retrieved = state.cfg.clock.now_unix_secs();
    let Some(geojson) = parse_aishub_geojson(&bytes, retrieved) else {
        return json_error(StatusCode::BAD_GATEWAY, "AIS provider rejected request");
    };

    let Ok(vec) = serde_json::to_vec(&geojson) else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
    };
    let out = Bytes::from(vec);

    if let Ok(mut cache) = state.ais_cache.lock() {
        cache.insert((), out.clone(), state.cfg.clock.now_instant());
    }

    json_bytes_response(StatusCode::OK, out)
}

fn percent_encode_query_component(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || b == b'-' || b == b'_' || b == b'.' || b == b'~' {
            out.push(b as char);
        } else {
            let _ = write!(out, "%{b:02X}");
        }
    }
    out
}

fn parse_aishub_geojson(raw: &[u8], retrieved_unix: u64) -> Option<Value> {
    let root: Value = serde_json::from_slice(raw).ok()?;
    let arr = root.as_array()?;
    if arr.len() < 2 {
        return None;
    }

    let meta = arr[0].as_object()?;
    if let Some(err_val) = meta.get("ERROR") {
        let is_err = match err_val {
            Value::Bool(b) => *b,
            Value::Number(n) => n.as_i64().unwrap_or(0) != 0,
            Value::String(s) => {
                let t = s.trim();
                !t.is_empty() && !t.eq_ignore_ascii_case("false") && t != "0"
            }
            Value::Null => false,
            _ => true,
        };
        if is_err {
            return None;
        }
    }

    let rows = arr[1].as_array()?;
    let mut features = Vec::with_capacity(rows.len());

    for row in rows {
        let Some(obj) = row.as_object() else {
            continue;
        };

        let lat = obj.get("LATITUDE").and_then(value_as_f64);
        let lon = obj.get("LONGITUDE").and_then(value_as_f64);
        let (Some(lat), Some(lon)) = (lat, lon) else {
            continue;
        };

        if !lat.is_finite()
            || !lon.is_finite()
            || !(-90.0..=90.0).contains(&lat)
            || !(-180.0..=180.0).contains(&lon)
            || (lat == 0.0 && lon == 0.0)
        {
            continue;
        }

        let name: String = obj
            .get("NAME")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .chars()
            .take(80)
            .collect();

        let destination: String = obj
            .get("DESTINATION")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .chars()
            .take(100)
            .collect();

        let mmsi = obj.get("MMSI").cloned().unwrap_or(Value::Null);
        let speed = obj.get("SOG").cloned().unwrap_or(Value::Null);
        let course = obj.get("COG").cloned().unwrap_or(Value::Null);
        let reported = obj.get("TIME").cloned().unwrap_or(Value::Null);

        features.push(json!({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [lon, lat]
            },
            "properties": {
                "name": name,
                "mmsi": mmsi,
                "destination": destination,
                "speed": speed,
                "course": course,
                "reported": reported
            }
        }));
    }

    Some(json!({
        "type": "FeatureCollection",
        "features": features,
        "source": "AISHub",
        "retrieved": retrieved_unix
    }))
}

fn value_as_f64(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// 9) /api/system
// ---------------------------------------------------------------------------

async fn handle_system() -> Response {
    let metrics = collect_system_metrics().await;
    let Ok(vec) = serde_json::to_vec(&json!({ "metrics": metrics })) else {
        return json_error(StatusCode::INTERNAL_SERVER_ERROR, "Serialization error");
    };
    json_bytes_response(StatusCode::OK, Bytes::from(vec))
}

async fn collect_system_metrics() -> serde_json::Map<String, Value> {
    let mut map = serde_json::Map::new();

    let host_os = detect_host_os().await;
    map.insert("Host OS".to_string(), Value::String(host_os));

    let arch = std::env::consts::ARCH.to_string();
    map.insert("Host architecture".to_string(), Value::String(arch));

    let cpus = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);
    map.insert("Host logical CPUs".to_string(), json!(cpus));

    // Always present, on every OS: the five keys are the contract this row is
    // about, and Windows has no load average at all (the syscall is Unix-only), so
    // the honest value there is the word, not a missing row or a fabricated 0.00.
    // The old code only inserted the key when the probe succeeded, which is why
    // `system_metrics_always_carry_the_five_keys` passed on Linux and exited 101 on
    // the Windows runner.
    map.insert(
        "Load average (1 min)".to_string(),
        load_average_value(detect_load_average_1m().await),
    );

    let ram_str = detect_ram_usage().await;
    map.insert("Host RAM used".to_string(), Value::String(ram_str));

    map
}

#[cfg(target_os = "linux")]
async fn detect_host_os() -> String {
    if let Ok(rel) = tokio::fs::read_to_string("/proc/sys/kernel/osrelease").await {
        let trimmed = rel.trim();
        if !trimmed.is_empty() {
            return format!("Linux {trimmed}");
        }
    }
    "Linux".to_string()
}

#[cfg(windows)]
async fn detect_host_os() -> String {
    use windows_sys::Win32::System::SystemInformation::{GetVersionExW, OSVERSIONINFOW};
    let mut info: OSVERSIONINFOW = unsafe { std::mem::zeroed() };
    info.dwOSVersionInfoSize = std::mem::size_of::<OSVERSIONINFOW>() as u32;
    let ok = unsafe { GetVersionExW(&mut info) };
    if ok != 0 {
        if info.dwMajorVersion >= 10 && info.dwBuildNumber >= 22000 {
            return "Windows 11".to_string();
        }
        return format!("Windows {}", info.dwMajorVersion);
    }
    "Windows".to_string()
}

#[cfg(all(not(target_os = "linux"), not(windows)))]
async fn detect_host_os() -> String {
    std::env::consts::OS.to_string()
}

/// The value for the load-average row, present even when the OS has no such thing.
///
/// Split out so the "missing probe still produces a key" case is testable on Linux,
/// where the probe always succeeds and the Windows failure would otherwise never be
/// exercised until the MSI run.
fn load_average_value(load1: Option<f64>) -> Value {
    match load1 {
        Some(load1) => json!(load1),
        None => Value::String("Unavailable".to_string()),
    }
}

#[cfg(unix)]
async fn detect_load_average_1m() -> Option<f64> {
    let content = tokio::fs::read_to_string("/proc/loadavg").await.ok()?;
    let first = content.split_whitespace().next()?;
    let val: f64 = first.parse().ok()?;
    if val.is_finite() {
        Some((val * 100.0).round() / 100.0)
    } else {
        None
    }
}

#[cfg(not(unix))]
async fn detect_load_average_1m() -> Option<f64> {
    None
}

#[cfg(target_os = "linux")]
async fn detect_ram_usage() -> String {
    if let Ok(meminfo) = tokio::fs::read_to_string("/proc/meminfo").await {
        let mut total_kb: Option<u64> = None;
        let mut avail_kb: Option<u64> = None;

        for line in meminfo.lines() {
            if let Some(rest) = line.strip_prefix("MemTotal:") {
                total_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse::<u64>().ok());
            } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
                avail_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse::<u64>().ok());
            }
            if total_kb.is_some() && avail_kb.is_some() {
                break;
            }
        }

        if let (Some(total), Some(avail)) = (total_kb, avail_kb) {
            let used_kb = total.saturating_sub(avail);
            let total_gb = (total as f64) / (1024.0 * 1024.0);
            let used_gb = (used_kb as f64) / (1024.0 * 1024.0);
            return format!("{used_gb:.1} / {total_gb:.1} GB");
        }
    }
    "0.0 / 0.0 GB".to_string()
}

#[cfg(windows)]
async fn detect_ram_usage() -> String {
    use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
    let mut mem: MEMORYSTATUSEX = unsafe { std::mem::zeroed() };
    mem.dwLength = std::mem::size_of::<MEMORYSTATUSEX>() as u32;
    let ok = unsafe { GlobalMemoryStatusEx(&mut mem) };
    if ok != 0 {
        let total = mem.ullTotalPhys as f64;
        let avail = mem.ullAvailPhys as f64;
        let used = (total - avail).max(0.0);
        let gb = 1024.0 * 1024.0 * 1024.0;
        return format!("{:.1} / {:.1} GB", used / gb, total / gb);
    }
    "0.0 / 0.0 GB".to_string()
}

#[cfg(all(not(target_os = "linux"), not(windows)))]
async fn detect_ram_usage() -> String {
    "0.0 / 0.0 GB".to_string()
}

// ---------------------------------------------------------------------------
// Tests (Linux runnable, zero network)

// ---------------------------------------------------------------------------
// Tests: the parsers and validators, plus the HTTP guard. No network: every
// case here is a pure function or a router call that fails before any fetch.
// Behaviour against the live Python bridge is checked separately by
// app/scripts/bridge-parity.py, which is the stronger test.
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::Request;
    use tower::ServiceExt;

    fn test_cfg() -> Config {
        Config { port: 8901, ..Config::default() }
    }

    fn geo(lat: &str, lon: &str, radius: &str) -> FlightsQuery {
        FlightsQuery {
            lat: Some(lat.into()),
            lon: Some(lon.into()),
            radius: Some(radius.into()),
            fresh: None,
        }
    }

    #[tokio::test]
    async fn host_guard_rejects_a_foreign_host_header_and_allows_loopback() {
        let app = router_with(test_cfg()).expect("router");
        let bad = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/system")
                    .header("host", "evil.example")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(bad.status(), StatusCode::FORBIDDEN);

        let good = app
            .oneshot(
                Request::builder()
                    .uri("/api/system")
                    .header("host", "127.0.0.1:8901")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(good.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn cors_echoes_an_allowed_origin_and_answers_preflight() {
        let app = router_with(test_cfg()).expect("router");

        // A real request from the webview origin must carry the echo, or the page
        // cannot read the body even when the status is 200.
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/system")
                    .header("host", "127.0.0.1:8901")
                    .header("origin", "https://tauri.localhost")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(
            resp.headers().get(ACCESS_CONTROL_ALLOW_ORIGIN).unwrap(),
            "https://tauri.localhost"
        );
        assert_eq!(resp.headers().get(VARY).unwrap(), "Origin");

        // Preflight is answered here, with no body, and never reaches a route.
        let preflight = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("OPTIONS")
                    .uri("/api/flights")
                    .header("host", "127.0.0.1:8901")
                    .header("origin", "http://tauri.localhost")
                    .header("access-control-request-method", "GET")
                    .header("access-control-request-headers", "content-type")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(preflight.status(), StatusCode::NO_CONTENT);
        assert_eq!(
            preflight.headers().get(ACCESS_CONTROL_ALLOW_ORIGIN).unwrap(),
            "http://tauri.localhost"
        );
        assert!(preflight
            .headers()
            .get(ACCESS_CONTROL_ALLOW_METHODS)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("OPTIONS"));
    }

    #[tokio::test]
    async fn cors_refuses_a_foreign_origin_and_stays_quiet_without_one() {
        let app = router_with(test_cfg()).expect("router");
        let bad = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/system")
                    .header("host", "127.0.0.1:8901")
                    .header("origin", "https://evil.example")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(bad.status(), StatusCode::FORBIDDEN);

        let none = app
            .oneshot(
                Request::builder()
                    .uri("/api/system")
                    .header("host", "127.0.0.1:8901")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(none.status(), StatusCode::OK);
        assert!(none.headers().get(ACCESS_CONTROL_ALLOW_ORIGIN).is_none());
    }

    #[test]
    fn geo_params_validate_ranges() {
        assert!(parse_geo_params(&geo("52.1", "4.3", "100")).is_some());
        for (lat, lon, radius) in [
            ("91", "4", "100"),
            ("52", "181", "100"),
            ("52", "4", "10"),
            ("52", "4", "500"),
            ("abc", "4", "100"),
            ("NaN", "4", "100"),
            ("-90", "-180", "25"),
        ] {
            let got = parse_geo_params(&geo(lat, lon, radius));
            if lat == "-90" && lon == "-180" && radius == "25" {
                assert!(got.is_some(), "the edge of the valid box must pass");
            } else {
                assert!(got.is_none(), "must reject lat={lat} lon={lon} r={radius}");
            }
        }
    }

    #[test]
    fn callsign_and_icao_validation_match_the_python_rules() {
        assert!(validate_callsign(Some("KL1234")).is_some());
        assert!(validate_callsign(Some("kl1234")).is_none(), "lower case is rejected");
        assert!(validate_callsign(Some("A")).is_none());
        assert!(validate_icao_code(Some("eham")).is_some());
        assert!(validate_icao_code(Some("EHAM1")).is_none());
        assert!(validate_icao_code(None).is_none());
    }

    #[test]
    fn history_rows_keep_the_latest_leg_and_map_ground_altitude() {
        let raw = serde_json::json!({
            "timestamp": 1_700_000_000.0,
            "trace": [
                [0.0, 50.0, 4.0, 10000, 0, 0, 0, null, null, null, 10010],
                [1.0, 51.0, 5.0, "ground", 0, 0, 0, null, null, null, null],
                [2.0, 52.0, 6.0, 9000, 0, 0, 2, null, null, null, 9100],
                [3.0, 52.5, 6.5, 8000, 0, 0, 0, null, null, null, null],
                [4.0, 95.0, 6.5, 8000, 0, 0, 0, null, null, null, null],
                [5.0, 52.6, 6.6, 7000, 0, 0, 1, null, null, null, null]
            ]
        });
        let points = parse_history_trace(raw.to_string().as_bytes()).expect("trace parses");
        // flags bit 1 on the third row clears the two earlier points, the
        // out-of-range row is dropped, and bit 0 on the last row skips it.
        assert_eq!(points.len(), 2, "latest leg only: {points:?}");
        assert_eq!(points[0].lat, 52.0);
        assert_eq!(points[0].alt, Some(9000.0));
        assert_eq!(points[0].geom_alt, Some(9100.0));
        assert_eq!(points[0].fix, 1_700_000_002_000);
        assert_eq!(points[1].lat, 52.5);
        assert_eq!(points[1].alt, Some(8000.0));

        let ground = serde_json::json!({
            "timestamp": 1_700_000_000.0,
            "trace": [[1.0, 51.0, 5.0, "ground", 0, 0, 0, null, null, null, null]]
        });
        let ground_points = parse_history_trace(ground.to_string().as_bytes()).expect("ground row");
        assert_eq!(ground_points[0].alt, Some(0.0));

        assert!(parse_history_trace(b"not json").is_none());
    }

    #[test]
    fn routeset_accepts_only_two_plausible_airports() {
        let good = serde_json::json!([{
            "_airports": [
                {"iata": "AMS", "icao": "EHAM", "location": "Amsterdam", "name": "Schiphol", "lat": 52.3, "lon": 4.7},
                {"iata": "JFK", "icao": "KJFK", "location": "New York", "name": "Kennedy", "lat": 40.6, "lon": -73.7}
            ],
            "plausible": 1
        }]);
        let route = extract_adsb_lol_routeset(&good).expect("plausible route");
        assert_eq!(route["origin"]["icao_code"], "EHAM");
        assert_eq!(route["destination"]["iata_code"], "JFK");
        assert_eq!(route["source"], "adsb.lol");

        assert!(extract_adsb_lol_routeset(&serde_json::json!([{"_airports": [{}, {}], "plausible": 0}])).is_none());
        assert!(extract_adsb_lol_routeset(&serde_json::json!([{"_airports": [{}], "plausible": 1}])).is_none());
        assert!(extract_adsb_lol_routeset(&serde_json::json!([])).is_none());
    }

    #[test]
    fn rss_parsing_keeps_order_and_caps_at_25() {
        let mut items = String::new();
        for i in 0..30 {
            items.push_str(&format!(
                "<item><title>T{i}</title><link>https://example.com/{i}</link><pubDate>D{i}</pubDate></item>"
            ));
        }
        let xml = format!("<rss><channel>{items}</channel></rss>");
        let parsed = parse_rss_items(&xml).expect("rss parses");
        assert_eq!(parsed.len(), 25);
        assert_eq!(parsed[0].title, "T0");
        assert_eq!(parsed[24].link, "https://example.com/24");
        assert!(parse_rss_items("<not-rss/>").is_none() || parse_rss_items("<not-rss/>").unwrap().is_empty());
    }

    #[test]
    fn system_metrics_always_carry_the_five_keys() {
        let metrics = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(collect_system_metrics());
        for key in [
            "Host OS",
            "Host architecture",
            "Host logical CPUs",
            "Load average (1 min)",
            "Host RAM used",
        ] {
            assert!(metrics.contains_key(key), "missing {key} in {metrics:?}");
        }
    }

    #[test]
    fn a_missing_load_average_still_produces_the_key() {
        // Windows has no load average and the probe returns None there; dropping
        // the key in that case is what made the five-key test exit 101 on the MSI.
        assert_eq!(
            load_average_value(None),
            Value::String("Unavailable".to_string())
        );
        assert_eq!(load_average_value(Some(0.75)), json!(0.75));
    }
}
