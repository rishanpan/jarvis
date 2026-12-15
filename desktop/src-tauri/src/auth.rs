//! Token lifecycle: device token → access token, cached in the Windows
//! Credential Manager, reused until it is about to expire, refreshed on 401.
//!
//! The 7.0.x version ignored its own cache, so every launch hit the network and
//! any network hiccup looked like "sign-in refused".

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

use crate::net;

const KEYRING_SERVICE: &str = "nl.rishanpancham.jarvis";
const KEYRING_USER: &str = "access_token";

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct Session {
    pub access_token: String,
    pub expires_in_s: u64,
    /// Unix seconds; 0 means "unknown, treat as valid for this run".
    #[serde(default)]
    pub expires_at: u64,
    #[serde(default)]
    pub host: String,
}

#[derive(Debug, Deserialize)]
struct TokenResponse {
    access_token: String,
    #[serde(default)]
    expires_in: u64,
}

fn keyring_entry() -> Result<keyring::Entry> {
    keyring::Entry::new(KEYRING_SERVICE, KEYRING_USER)
        .context("could not open the Credential Manager entry")
}

fn now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Cached access token, if one is stored.
pub fn cached_token() -> Option<String> {
    let entry = keyring_entry().ok()?;
    match entry.get_password() {
        Ok(v) if !v.trim().is_empty() => Some(v),
        _ => None,
    }
}

fn store_token(token: &str) -> Result<()> {
    keyring_entry()?
        .set_password(token)
        .context("could not write the access token to the Credential Manager")
}

pub fn forget_token() -> Result<()> {
    if let Ok(entry) = keyring_entry() {
        let _ = entry.delete_credential();
    }
    Ok(())
}

/// Exchange the sealed device token for an access token on whichever host answers.
pub async fn exchange(device_token: &str) -> Result<Session> {
    let body = serde_json::to_vec(&serde_json::json!({ "device_token": device_token }))?;
    let response = net::send(net::ApiRequest {
        method: reqwest::Method::POST,
        path: "/v1/auth/token".into(),
        body: Some(body),
        content_type: Some("application/json"),
        bearer: None,
        attempts: 3,
    })
    .await?;

    if response.status == 401 || response.status == 403 {
        // A revoked or wrong device token: say so, do not retry forever.
        anyhow::bail!(
            "the server refused this device token ({}): {}",
            response.status,
            response.text()
        );
    }
    if !(200..300).contains(&response.status) {
        anyhow::bail!(
            "{} answered {} to /v1/auth/token: {}",
            response.host,
            response.status,
            response.text()
        );
    }

    let parsed: TokenResponse = response.json().context("token response")?;
    let session = Session {
        access_token: parsed.access_token,
        expires_in_s: parsed.expires_in,
        expires_at: now() + parsed.expires_in.saturating_sub(30),
        host: response.host,
    };
    store_token(&session.access_token)?;
    log::info!(
        "access token issued by {} ({} s)",
        session.host,
        session.expires_in_s
    );
    Ok(session)
}

/// Use the cached token, else exchange once. No network call when the cache is
/// good, which is the whole point of having one.
pub async fn ensure_session(device_token: &str) -> Result<Session> {
    if let Some(token) = cached_token() {
        return Ok(Session {
            access_token: token,
            expires_in_s: 0,
            expires_at: 0,
            host: net::host_name(net::last_host()).to_string(),
        });
    }
    exchange(device_token).await
}

/// A 401 means the token is gone (revoked), not merely expired: clear it and
/// exchange again once. Callers use this when a request comes back 401.
pub async fn refresh(device_token: &str) -> Result<Session> {
    forget_token()?;
    exchange(device_token).await
}
