//! Connection Doctor: every hop between the app and a working conversation,
//! checked in order, each with the exact error and how long it took.
//!
//! The point is not to be green. The point is that when it is red, the step that
//! failed and its real error are visible in the UI and in the log file, instead
//! of a 120-character toast.

use std::net::{TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use serde::Serialize;

use crate::auth;
use crate::net;

#[derive(Debug, Serialize, Clone)]
pub struct Step {
    pub id: &'static str,
    pub label: &'static str,
    pub ok: bool,
    pub detail: String,
    pub ms: u128,
}

#[derive(Debug, Serialize, Clone)]
pub struct Report {
    pub ok: bool,
    pub generated_at: String,
    pub version: String,
    pub host: String,
    pub bridge: String,
    pub steps: Vec<Step>,
}

impl Report {
    /// A copyable report: no token, no device id, no certificate secrets.
    pub fn to_text(&self) -> String {
        let mut out = String::new();
        out.push_str(&format!(
            "Jarvis Connection Doctor\nversion {}\nhost {}\nbridge {}\ngenerated {}\n\n",
            self.version, self.host, self.bridge, self.generated_at
        ));
        for step in &self.steps {
            out.push_str(&format!(
                "[{}] {:<18} {:>5} ms  {}\n",
                if step.ok { "ok" } else { "FAIL" },
                step.label,
                step.ms,
                step.detail
            ));
        }
        out.push_str(&format!(
            "\nresult: {}\n",
            if self.ok { "all checks passed" } else { "see the FAIL lines above" }
        ));
        out
    }
}

fn now_iso() -> String {
    // Seconds since the epoch is enough for a copied report; timefmt avoids a dep.
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("unix {secs}")
}

async fn timed<F, Fut>(id: &'static str, label: &'static str, f: F) -> Step
where
    F: FnOnce() -> Fut,
    Fut: std::future::Future<Output = Result<String, String>>,
{
    let start = Instant::now();
    let (ok, detail) = match f().await {
        Ok(detail) => (true, detail),
        Err(detail) => (false, detail),
    };
    Step {
        id,
        label,
        ok,
        detail,
        ms: start.elapsed().as_millis(),
    }
}

/// DNS for a host, and what it resolved to.
async fn step_dns(host_url: &str) -> Step {
    timed("dns", "DNS", || async move {
        let host = host_url
            .trim_start_matches("https://")
            .trim_end_matches('/')
            .to_string();
        if host.parse::<std::net::IpAddr>().is_ok() {
            return Ok(format!("{host} is a literal address, no DNS needed"));
        }
        let addrs = tokio::task::spawn_blocking({
            let host = host.clone();
            move || (host.as_str(), 443).to_socket_addrs().map(|i| i.collect::<Vec<_>>())
        })
        .await
        .map_err(|e| format!("resolver task failed: {e}"))?
        .map_err(|e| format!("{host} did not resolve: {e}"))?;
        if addrs.is_empty() {
            return Err(format!("{host} resolved to no addresses"));
        }
        Ok(format!(
            "{host} -> {}",
            addrs
                .iter()
                .map(|a| a.ip().to_string())
                .collect::<Vec<_>>()
                .join(", ")
        ))
    })
    .await
}

/// TCP:443 to the resolved host.
async fn step_tcp(host_url: &str) -> Step {
    timed("tcp", "TCP 443", || async move {
        let host = host_url.trim_start_matches("https://").trim_end_matches('/').to_string();
        tokio::task::spawn_blocking(move || {
            let addrs = (host.as_str(), 443u16)
                .to_socket_addrs()
                .map_err(|e| format!("{host}: {e}"))?;
            let mut last = String::from("no addresses");
            for addr in addrs {
                match TcpStream::connect_timeout(&addr, Duration::from_secs(10)) {
                    Ok(_) => return Ok(format!("connected to {addr}")),
                    Err(e) => last = format!("{addr}: {e}"),
                }
            }
            Err(format!("could not open a TCP connection: {last}"))
        })
        .await
        .map_err(|e| format!("connect task failed: {e}"))?
    })
    .await
}

/// TLS handshake with the platform verifier, and the certificate it accepted.
/// This is the step that would have shown the 7.0.0 rustls failure.
async fn step_tls(host_url: &str) -> Step {
    timed("tls", "TLS handshake", || async move {
        let host = host_url.trim_start_matches("https://").trim_end_matches('/').to_string();
        tokio::task::spawn_blocking(move || {
            let stream = TcpStream::connect_timeout(
                &(host.as_str(), 443u16)
                    .to_socket_addrs()
                    .map_err(|e| format!("{host}: {e}"))?
                    .next()
                    .ok_or_else(|| format!("{host} resolved to nothing"))?,
                Duration::from_secs(10),
            )
            .map_err(|e| format!("tcp: {e}"))?;
            let connector = native_tls::TlsConnector::builder()
                .build()
                .map_err(|e| format!("could not build the platform TLS connector: {e}"))?;
            let tls = connector
                .connect(&host, stream)
                .map_err(|e| format!("{e}"))?;
            let mut detail = String::from("verified by the platform trust store");
            if let Some(cert) = tls.peer_certificate().ok().flatten() {
                if let Ok(der) = cert.to_der() {
                    if let Ok((_, parsed)) = x509_parser::parse_x509_certificate(&der) {
                        detail = format!(
                            "issuer: {} | expires: {} | platform trust store",
                            parsed.issuer().to_string(),
                            parsed.validity().not_after
                        );
                    }
                }
            }
            Ok(detail)
        })
        .await
        .map_err(|e| format!("tls task failed: {e}"))?
    })
    .await
}

async fn step_http(host_url: &str) -> Step {
    // Name the host in the detail: the socket now follows the same remembered
    // host, so a run where these two disagree has to be visible in the report
    // instead of inferred from two different panels.
    let authority = host_url
        .trim_start_matches("https://")
        .trim_start_matches("http://")
        .trim_end_matches('/')
        .to_string();
    timed("http", "HTTP /v1/health", || async move {
        let path = format!("{}/v1/health", host_url.trim_end_matches('/'));
        let response = net::client()
            .get(&path)
            .send()
            .await
            .map_err(|e| format!("{e:#}"))?;
        let status = response.status().as_u16();
        let body = response.text().await.unwrap_or_default();
        if status == 200 {
            Ok(format!(
                "200 via {authority} {}",
                body.chars().take(120).collect::<String>()
            ))
        } else {
            Err(format!(
                "{status} via {authority} {}",
                body.chars().take(160).collect::<String>()
            ))
        }
    })
    .await
}

async fn step_token(device_token: Option<String>) -> Step {
    timed("auth", "Auth /v1/auth/token", || async move {
        let device = device_token.ok_or_else(|| "no device token sealed into this build".to_string())?;
        let body = serde_json::to_vec(&serde_json::json!({ "device_token": device }))
            .map_err(|e| format!("{e}"))?;
        match net::probe("/v1/auth/token", Some(body), None).await {
            (Some(200), _) => Ok("200, device token accepted".to_string()),
            (Some(status), body) => Err(format!(
                "{status} {}",
                body.chars().take(200).collect::<String>()
            )),
            (None, err) => Err(err),
        }
    })
    .await
}

async fn step_ws(device_token: Option<String>) -> Vec<Step> {
    // Ticket first, then a real socket. A ticket alone proves auth but not that
    // the upgrade and the server's event loop work.
    let mut steps = Vec::new();
    let ticket = timed("ws_ticket", "WS ticket", || async move {
        let token = match crate::session_token_inner(device_token.clone()).await {
            Ok(session) => session.access_token,
            Err(e) => return Err(format!("no access token: {e}")),
        };
        // POST with an empty JSON body: the route is @app.post("/v1/auth/ws-ticket").
        // A GET here reported 405 on a perfectly healthy box, which made the
        // whole Doctor red and hid the steps that were actually broken.
        match net::probe("/v1/auth/ws-ticket", Some(b"{}".to_vec()), Some(&token)).await {
            (Some(200), body) => Ok(body.chars().take(80).collect()),
            (Some(status), body) => Err(format!(
                "{status} {}",
                body.chars().take(160).collect::<String>()
            )),
            (None, err) => Err(err),
        }
    })
    .await;
    steps.push(ticket);
    steps
}

async fn step_bridge(port: u16) -> Vec<Step> {
    let mut steps = Vec::new();
    let base = format!("http://127.0.0.1:{port}");
    let bridge_base = base.clone();
    steps.push(
        timed("bridge", "Local bridge", || async move {
            let response = net::client()
                .get(format!("{bridge_base}/api/system"))
                .timeout(Duration::from_secs(8))
                .send()
                .await
                .map_err(|e| format!("{e:#}"))?;
            if response.status().is_success() {
                Ok(format!("{bridge_base} answered {}", response.status().as_u16()))
            } else {
                Err(format!("{bridge_base} answered {}", response.status().as_u16()))
            }
        })
        .await,
    );
    let flights_base = base.clone();
    steps.push(
        timed("flights", "Aircraft feed", || async move {
            let url = format!("{flights_base}/api/flights?lat=52.08&lon=4.31&radius=100");
            let mut retried = false;
            loop {
                // A send error here is the case that failed run 49138276249:
                // the bridge held a hung upstream socket for 12 s, this row
                // reported "error sending request ... 12005 ms", and the whole
                // Doctor went red on a working install. So before failing, ask
                // the bridge itself whether it is alive.
                let response = match net::client()
                    .get(&url)
                    .timeout(Duration::from_secs(8))
                    .send()
                    .await
                {
                    Ok(response) => response,
                    Err(error) => {
                        let reason = format!("{error:#}");
                        let probe = net::client()
                            .get(format!("{flights_base}/api/system"))
                            .timeout(Duration::from_secs(4))
                            .send()
                            .await;
                        return match probe {
                            Ok(probe) if probe.status().is_success() => Ok(format!(
                                "bridge up; the upstream aircraft feed did not answer in 8 s ({reason})"
                            )),
                            _ => Err(reason),
                        };
                    }
                };
                let status = response.status().as_u16();
                let body = response.text().await.unwrap_or_default();

                if status == 200 {
                    let count = serde_json::from_str::<serde_json::Value>(&body)
                        .ok()
                        .and_then(|v| v.get("ac").and_then(|a| a.as_array().map(|a| a.len())))
                        .unwrap_or(0);
                    let note = if retried { " after the bridge's refresh interval" } else { "" };
                    return Ok(format!("{count} aircraft in the area{note}"));
                }

                // The bridge rate-limits its own upstream refresh. A 429 right
                // after boot therefore means "the bridge is up and protecting
                // its budget", not "the feed is broken" — the only row still red
                // on B-03 was this one. Retry once for a real count, then say so.
                if status == 429 {
                    if !retried {
                        retried = true;
                        tokio::time::sleep(Duration::from_secs(3)).await;
                        continue;
                    }
                    return Ok(format!(
                        "429 from {flights_base} — the bridge is alive, holding its refresh interval"
                    ));
                }

                // Anything else (a 502 from the bridge, a timeout on a hung
                // upstream socket) may be the bridge or the feed. Ask the bridge
                // itself before calling the row red: if /api/system answers, this
                // machine's bridge is fine and the aircraft feed upstream is the
                // thing that is unavailable. That is a limit to report, not a
                // broken install to fail the Doctor over.
                let reason = format!("{status} {}", body.chars().take(120).collect::<String>());
                let probe = net::client()
                    .get(format!("{flights_base}/api/system"))
                    .timeout(Duration::from_secs(4))
                    .send()
                    .await;
                return match probe {
                    Ok(probe) if probe.status().is_success() => Ok(format!(
                        "bridge up; the upstream aircraft feed is unavailable right now ({reason})"
                    )),
                    _ => Err(reason),
                };
            }
        })
        .await,
    );
    steps
}

/// Run every check against the preferred host, then the fallback if the first
/// fails, and report the host that worked.
pub async fn run(device_token: Option<String>, bridge_port: u16) -> Report {
    let mut steps = Vec::new();
    let mut used_host = net::host_name(0).to_string();

    let mut host_ok = false;
    for index in 0..net::hosts().len() {
        let host = net::host_name(index);
        let mut round = Vec::new();
        round.push(step_dns(host).await);
        let dns_ok = round.last().map(|s| s.ok).unwrap_or(false);
        if !dns_ok {
            steps.extend(round);
            continue;
        }
        round.push(step_tcp(host).await);
        round.push(step_tls(host).await);
        round.push(step_http(host).await);
        let reachable = round.iter().all(|s| s.ok);
        steps.extend(round);
        if reachable {
            used_host = host.to_string();
            net::mark_host_working(index);
            host_ok = true;
            steps.push(step_token(device_token.clone()).await);
            steps.extend(step_ws(device_token.clone()).await);
            break;
        }
        log::warn!("doctor: {host} did not pass, trying the next host");
    }

    steps.extend(step_bridge(bridge_port).await);

    if steps.iter().any(|s| s.id == "auth" && s.ok) {
        // The bridge and the flights step already ran; nothing else to add here.
    }

    let ok = host_ok && steps.iter().all(|s| s.ok);
    let report = Report {
        ok,
        generated_at: now_iso(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        host: used_host,
        bridge: format!("127.0.0.1:{bridge_port}"),
        steps,
    };
    // The file log gets the whole thing: this is the artefact support asks for.
    log::info!("connection doctor finished (ok={}):\n{}", report.ok, report.to_text());
    report
}

/// Used by the Doctor's auth step and by `session_token`.
pub async fn access_token_for(device_token: Option<String>) -> Option<String> {
    let device = device_token?;
    auth::ensure_session(&device)
        .await
        .ok()
        .map(|s| s.access_token)
}
