//! One HTTP client for the whole app.
//!
//! Every network call goes through here so that the TLS stack, the system proxy,
//! the timeouts, the retries, the host fallback and the error text are decided in
//! exactly one place. The 7.0.x bug was five different behaviours: a 15 s
//! timeout with no retry, no system proxy, one host, a token cache that was
//! ignored, and an error string cut to 120 characters before anyone saw it.

use std::sync::{OnceLock, RwLock};
use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use serde::Serialize;

/// Tried in this order, starting with whichever one worked last.
///
/// Baked in at compile time: set JARVIS_API_HOST (and optionally
/// JARVIS_API_HOST_FALLBACK, e.g. the bare IP so DNS is not a single point of
/// failure) before building. The example.com defaults only exist so the crate
/// compiles out of the box.
pub const API_HOSTS: [&str; 2] = [
    match option_env!("JARVIS_API_HOST") {
        Some(host) => host,
        None => "https://jarvis.example.com",
    },
    match option_env!("JARVIS_API_HOST_FALLBACK") {
        Some(host) => host,
        None => "https://jarvis-fallback.example.com",
    },
];

static HOSTS: OnceLock<Vec<String>> = OnceLock::new();

/// The hosts this process talks to, which is not always the shipped pair.
///
/// A QA run against a staging backend sets `JARVIS_API_BASE`, and then that one
/// base is the whole list: a router in front of a different database has no
/// sibling to fall back to, and a second entry would spend the run measuring a
/// server the row is not about. Run 48962256728 did exactly that — the page was
/// pointed at the staging tunnel while the health, auth and socket loops kept
/// asking the live host, so `ONLINE` was whatever the live box said.
///
/// Unset, this is byte-for-byte the shipped behaviour: the named host, then the
/// bare IP that needs no DNS.
pub fn hosts() -> &'static [String] {
    HOSTS.get_or_init(|| {
        let base = std::env::var("JARVIS_API_BASE").ok();
        hosts_from(base.as_deref())
    })
}

/// The list `hosts()` caches, as a pure function so the mapping is testable
/// without racing the process-wide cache or the real environment.
fn hosts_from(base: Option<&str>) -> Vec<String> {
    match base.map(str::trim) {
        Some(base) if !base.is_empty() => vec![base.trim_end_matches('/').to_string()],
        _ => API_HOSTS.iter().map(|host| host.to_string()).collect(),
    }
}

static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
static LAST_GOOD: RwLock<usize> = RwLock::new(0);
static LAST_HOST: RwLock<usize> = RwLock::new(0);

#[derive(Debug, Serialize, Clone)]
pub struct ApiResponse {
    pub status: u16,
    pub body: Vec<u8>,
    pub content_type: Option<String>,
    pub host: String,
}

impl ApiResponse {
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).to_string()
    }

    pub fn json<T: serde::de::DeserializeOwned>(&self) -> Result<T> {
        serde_json::from_slice(&self.body)
            .with_context(|| format!("{} answered {} but not the expected JSON", self.host, self.status))
    }
}

/// Environment proxy first, then the WinINET settings the user actually set.
/// reqwest only understands environment variables, and on a school or locked-down
/// network the proxy lives in the registry, not the environment.
fn system_proxy() -> Option<reqwest::Proxy> {
    if let Ok(all) = std::env::var("HTTPS_PROXY").or_else(|_| std::env::var("https_proxy")) {
        if !all.trim().is_empty() {
            return reqwest::Proxy::all(all.trim()).ok();
        }
    }
    #[cfg(windows)]
    {
        if let Some(proxy) = windows_proxy_from_registry() {
            return reqwest::Proxy::all(proxy).ok();
        }
    }
    None
}

#[cfg(windows)]
fn windows_proxy_from_registry() -> Option<String> {
    // HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings
    //   ProxyEnable = 1, ProxyServer = "host:port" or "http=host:port;https=host:port"
    let key = winreg::RegKey::predef(winreg::enums::HKEY_CURRENT_USER)
        .open_subkey("Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings")
        .ok()?;
    let enabled: u32 = key.get_value("ProxyEnable").unwrap_or(0);
    if enabled == 0 {
        return None;
    }
    let server: String = key.get_value("ProxyServer").ok()?;
    if server.trim().is_empty() {
        return None;
    }
    // Per-protocol form: prefer the https entry, else the first one.
    let mut https = None;
    let mut first = None;
    for part in server.split(';') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        first.get_or_insert_with(|| part.to_string());
        if let Some(rest) = part.strip_prefix("https=") {
            https = Some(rest.to_string());
        }
    }
    let raw = https.or(first)?;
    if raw.contains("://") {
        Some(raw)
    } else {
        Some(format!("http://{raw}"))
    }
}

fn build_client() -> reqwest::Client {
    let mut builder = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(30))
        .user_agent(format!(
            "JarvisDesktop/{} ({})",
            env!("CARGO_PKG_VERSION"),
            std::env::consts::OS
        ))
        // A stale pooled connection on a network that just changed is a classic
        // "works after restart" bug; keep the pool short-lived instead.
        .pool_idle_timeout(Duration::from_secs(30))
        .pool_max_idle_per_host(4);
    if let Some(proxy) = system_proxy() {
        log::info!("using a system proxy from the environment or the registry");
        builder = builder.proxy(proxy);
    }
    builder.build().unwrap_or_else(|err| {
        log::error!("could not build the shared HTTP client: {err:#}");
        reqwest::Client::new()
    })
}

pub fn client() -> &'static reqwest::Client {
    CLIENT.get_or_init(build_client)
}

/// Hosts in the order to try, preferring the one that last worked.
fn host_order() -> Vec<usize> {
    let preferred = *LAST_GOOD.read().unwrap_or_else(|e| e.into_inner());
    let mut order: Vec<usize> = (0..hosts().len()).collect();
    if let Some(pos) = order.iter().position(|h| *h == preferred) {
        order.swap(0, pos);
    }
    order
}

pub fn mark_host_working(index: usize) {
    if index < hosts().len() {
        *LAST_GOOD.write().unwrap_or_else(|e| e.into_inner()) = index;
    }
}

/// The host index that answered most recently, for the Doctor and the UI.
pub fn last_host() -> usize {
    *LAST_HOST.read().unwrap_or_else(|e| e.into_inner())
}

pub fn host_name(index: usize) -> &'static str {
    let hosts = hosts();
    hosts.get(index).map(String::as_str).unwrap_or_else(|| hosts[0].as_str())
}

/// The host the client prefers right now: the one that last answered, else the
/// first one. The WebSocket endpoint and the Doctor both read this, so REST and
/// the socket cannot end up on different hosts — which is exactly what happened
/// when the socket kept deriving its URL from the configured base name.
pub fn resolved_host() -> &'static str {
    let index = *LAST_GOOD.read().unwrap_or_else(|e| e.into_inner());
    host_name(index)
}

/// Ask each host whether it answers and return the one that does.
///
/// The socket needs a host that works *now*. Two rules matter here, both learned
/// from run 47935839311, where the socket was handed the configured name while
/// HTTP was already on the bare IP:
///
///  * the host used last is probed first, so the common case costs nothing;
///  * if nothing answers, the bare IP wins, not the configured name. The IP needs
///    no DNS, so it is the better choice to keep retrying, and the name is exactly
///    what fails when DNS is the problem.
pub async fn ensure_reachable_host() -> usize {
    let mut order = host_order();
    let last = *LAST_HOST.read().unwrap_or_else(|e| e.into_inner());
    if let Some(pos) = order.iter().position(|h| *h == last) {
        order.swap(0, pos);
    }

    for index in order {
        let host = host_name(index);
        let url = format!("{}/v1/health", host.trim_end_matches('/'));
        match client().get(&url).timeout(Duration::from_secs(3)).send().await {
            Ok(_) => {
                mark_host_working(index);
                *LAST_HOST.write().unwrap_or_else(|e| e.into_inner()) = index;
                log::info!("ws host: {} answered /v1/health", host);
                return index;
            }
            Err(err) => log::warn!("ws host: {} did not answer: {err:#}", host),
        }
    }

    let fallback = hosts().len() - 1;
    log::warn!(
        "ws host: nothing answered, using {} (no DNS needed)",
        host_name(fallback)
    );
    fallback
}

/// `wss://host` for the resolved host, with no path and no ticket.
pub fn ws_origin() -> String {
    ws_origin_of(*LAST_GOOD.read().unwrap_or_else(|e| e.into_inner()))
}

/// `wss://host` for a specific host index. Used by `ws_url`, which has just
/// measured which host answers and must not fall back to the remembered one.
pub fn ws_origin_of(index: usize) -> String {
    let host = host_name(index).trim_end_matches('/');
    let authority = host
        .strip_prefix("https://")
        .or_else(|| host.strip_prefix("http://"))
        .unwrap_or(host);
    format!("wss://{authority}")
}

pub struct ApiRequest<'a> {
    pub method: reqwest::Method,
    pub path: String,
    pub body: Option<Vec<u8>>,
    pub content_type: Option<&'a str>,
    pub bearer: Option<&'a str>,
    /// Retries only apply to transport failures, never to a real 4xx/5xx answer.
    pub attempts: usize,
}

impl<'a> ApiRequest<'a> {
    pub fn get(path: impl Into<String>) -> Self {
        Self {
            method: reqwest::Method::GET,
            path: path.into(),
            body: None,
            content_type: None,
            bearer: None,
            attempts: 3,
        }
    }

    pub fn post_json(path: impl Into<String>, body: &impl Serialize) -> Self {
        Self {
            method: reqwest::Method::POST,
            path: path.into(),
            body: serde_json::to_vec(body).ok(),
            content_type: Some("application/json"),
            bearer: None,
            attempts: 3,
        }
    }

    pub fn bearer(mut self, token: Option<&'a str>) -> Self {
        self.bearer = token;
        self
    }

    pub fn attempts(mut self, attempts: usize) -> Self {
        self.attempts = attempts.max(1);
        self
    }
}

/// Send a request, trying each host and retrying transport failures with
/// 1 s / 3 s backoff. The error returned carries every host's full failure.
pub async fn send(req: ApiRequest<'_>) -> Result<ApiResponse> {
    let mut failures: Vec<String> = Vec::new();
    let attempts = req.attempts.clamp(1, 5);

    for host_index in host_order() {
        let host = host_name(host_index);
        let url = format!("{}{}", host.trim_end_matches('/'), req.path);

        for attempt in 0..attempts {
            if attempt > 0 {
                let backoff = Duration::from_secs(match attempt {
                    1 => 1,
                    2 => 3,
                    _ => 9,
                });
                log::warn!(
                    "retrying {} in {:?} (attempt {}/{})",
                    url,
                    backoff,
                    attempt + 1,
                    attempts
                );
                tokio::time::sleep(backoff).await;
            }

            let mut builder = client().request(req.method.clone(), &url);
            if let Some(token) = req.bearer {
                builder = builder.bearer_auth(token);
            }
            if let Some(body) = &req.body {
                builder = builder.header(
                    reqwest::header::CONTENT_TYPE,
                    req.content_type.unwrap_or("application/octet-stream"),
                );
                builder = builder.body(body.clone());
            }

            match builder.send().await {
                Ok(response) => {
                    let status = response.status();
                    let content_type = response
                        .headers()
                        .get(reqwest::header::CONTENT_TYPE)
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_string);
                    let body = response.bytes().await?.to_vec();
                    mark_host_working(host_index);
                    *LAST_HOST.write().unwrap_or_else(|e| e.into_inner()) = host_index;
                    log::info!("{} {} -> {} ({} B)", req.method, url, status.as_u16(), body.len());
                    return Ok(ApiResponse {
                        status: status.as_u16(),
                        body,
                        content_type,
                        host: host.to_string(),
                    });
                }
                Err(err) => {
                    // The full chain, not a 120-character slice: this line is what
                    // ends up in the log file and in the Doctor report.
                    let detail = format!("{err:#}");
                    log::warn!("{} {} failed: {}", req.method, url, detail);
                    failures.push(format!("{url}: {detail}"));
                    if !is_transport_failure(&err) {
                        // A protocol error will not improve by trying again.
                        break;
                    }
                }
            }
        }
    }

    Err(anyhow!(
        "no API host answered. Tried:\n  {}",
        failures.join("\n  ")
    ))
}

fn is_transport_failure(err: &reqwest::Error) -> bool {
    err.is_connect() || err.is_timeout() || err.is_request()
}

/// POST /v1/auth/token-style helper for the Doctor: returns the status code and
/// the body without any retry, so the report shows the first honest attempt.
pub async fn probe(
    path: &str,
    body: Option<Vec<u8>>,
    bearer: Option<&str>,
) -> (Option<u16>, String) {
    let mut req = ApiRequest::get(path).attempts(1);
    if body.is_some() {
        req.method = reqwest::Method::POST;
        req.body = body;
        req.content_type = Some("application/json");
    }
    req.bearer = bearer;
    match send(req).await {
        Ok(response) => (Some(response.status), response.text()),
        Err(err) => (None, format!("{err:#}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A staging run gets exactly the base it was given: the whole connection
    /// path (health, auth, socket) has to agree with the page's `apiBase`, or a
    /// staging run measures the live backend and calls it a pass. Run 48962256728
    /// did that with a healthy tunnel in front of a different database.
    #[test]
    fn one_base_replaces_the_shipped_pair() {
        assert_eq!(
            hosts_from(Some("https://example.test/")),
            vec!["https://example.test".to_string()]
        );
        assert_eq!(hosts_from(Some("   ")), API_HOSTS.to_vec());
        assert_eq!(hosts_from(None), API_HOSTS.to_vec());
        assert_eq!(
            hosts_from(Some("  https://staging.test  ")),
            vec!["https://staging.test".to_string()]
        );
    }

    /// The socket must follow the host HTTP remembered, not the configured name:
    /// that mismatch is what kept the UI offline while REST answered.
    #[test]
    fn ws_origin_follows_the_remembered_host() {
        mark_host_working(1);
        assert_eq!(resolved_host(), API_HOSTS[1]);
        assert_eq!(ws_origin(), API_HOSTS[1].replacen("https://", "wss://", 1));

        mark_host_working(0);
        assert_eq!(resolved_host(), API_HOSTS[0]);
        assert_eq!(ws_origin(), API_HOSTS[0].replacen("https://", "wss://", 1));
    }

    #[test]
    fn ws_origin_has_no_path_and_no_ticket() {
        mark_host_working(0);
        let url = ws_origin();
        assert!(!url.contains("/v1/ws"), "the path belongs to the caller: {url}");
        assert!(!url.contains("ticket"), "a ticket is single use: {url}");
        assert!(url.starts_with("wss://"), "{url}");
    }
}
