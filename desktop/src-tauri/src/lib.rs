mod auth;
mod capture;
mod doctor;
mod net;
mod operator;

use serde::Serialize;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{Emitter, Manager};

/// The bridge tries these ports in order and reports the one it got. A stale
/// copy holding 8790 used to leave the new instance with no bridge at all while
/// its logs said nothing but "AddrInUse".
const BRIDGE_PORTS: std::ops::RangeInclusive<u16> = 8790..=8799;
static BRIDGE_PORT: std::sync::atomic::AtomicU16 = std::sync::atomic::AtomicU16::new(0);

fn bridge_port() -> u16 {
    BRIDGE_PORT.load(std::sync::atomic::Ordering::SeqCst)
}

/// Find a free loopback port by binding and dropping; the small race between
/// this and the server's own bind is acceptable because we retry in the caller.
fn pick_bridge_port() -> u16 {
    for port in BRIDGE_PORTS {
        if std::net::TcpListener::bind(("127.0.0.1", port)).is_ok() {
            return port;
        }
    }
    *BRIDGE_PORTS.start()
}

#[derive(Serialize)]
pub struct AppConfig {
    api_base: String,
    has_device_token: bool,
    version: String,
}

#[tauri::command]
fn app_config(app: tauri::AppHandle) -> AppConfig {
    AppConfig {
        api_base: net::host_name(0).to_string(),
        has_device_token: device_token(&app).is_some(),
        version: app.package_info().version.to_string(),
    }
}

#[tauri::command]
fn bridge_base() -> String {
    format!("http://127.0.0.1:{}", bridge_port())
}

/// The primary monitor's physical size, so the PC widget can turn a normalised
/// click into a physical pixel. `capture_screen` downscales its frame, so the
/// frame's own width is the wrong denominator for pointer coordinates.
#[derive(serde::Serialize)]
struct ScreenInfo {
    width: f64,
    height: f64,
    scale: f64,
}

/// CPU, memory and load on the machine the client runs on, for `system.stats`.
///
/// The server delegates `system.stats` to the client (capability `system`), so
/// "how busy is my PC" is answered by the PC and not by the server's own load.
/// `sysinfo` samples CPU usage as a delta between two reads, so the first call
/// takes one short interval rather than reporting a meaningless instant figure.
/// GPU load has no portable source here: it comes back `null` with a note, which
/// is honest, instead of a made-up number.
#[derive(serde::Serialize)]
struct SystemStats {
    cpu_percent: f64,
    mem_used_mb: u64,
    mem_total_mb: u64,
    swap_used_mb: u64,
    load1: Option<f64>,
    host: Option<String>,
    os: String,
    gpu: Option<String>,
    gpu_note: Option<String>,
    sampled_ms: u128,
}

#[tauri::command]
async fn system_stats() -> Result<SystemStats, String> {
    tauri::async_runtime::spawn_blocking(|| {
        use sysinfo::System;
        let started = std::time::Instant::now();
        let mut sys = System::new();
        sys.refresh_memory();
        sys.refresh_cpu_usage();
        // One MINIMUM_CPU_UPDATE_INTERVAL (200 ms) so the second sample is a real
        // delta. Still well inside the 3.5 s the server gives this tool.
        std::thread::sleep(std::time::Duration::from_millis(220));
        sys.refresh_cpu_usage();
        let load = System::load_average();
        Ok(SystemStats {
            cpu_percent: f64::from(sys.global_cpu_usage()).round(),
            mem_used_mb: sys.used_memory() / (1024 * 1024),
            mem_total_mb: sys.total_memory() / (1024 * 1024),
            swap_used_mb: sys.used_swap() / (1024 * 1024),
            load1: Some(load.one),
            host: System::host_name(),
            os: format!("{} {}", System::name().unwrap_or_default(), System::os_version().unwrap_or_default()),
            gpu: None,
            gpu_note: Some("no portable GPU load source in this build; CPU and memory only".into()),
            sampled_ms: started.elapsed().as_millis(),
        })
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
fn screen_info(window: tauri::Window) -> Result<ScreenInfo, String> {
    let monitor = window
        .current_monitor()
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "no monitor is attached to this window".to_string())?;
    let size = monitor.size();
    Ok(ScreenInfo {
        width: size.width as f64,
        height: size.height as f64,
        scale: monitor.scale_factor(),
    })
}

/// Screen capture for vision: JPEG, downscaled to <=1600 px, base64.
#[tauri::command]
async fn capture_screen(monitor: Option<usize>) -> Result<capture::Capture, String> {
    capture::capture_screen_async(monitor)
        .await
        .map_err(|e| format!("{e:#}"))
}

#[tauri::command]
fn win_minimize(window: tauri::Window) -> Result<(), String> {
    window.minimize().map_err(|e| e.to_string())
}

#[tauri::command]
fn win_toggle_maximize(window: tauri::Window) -> Result<(), String> {
    if window.is_maximized().unwrap_or(false) {
        window.unmaximize().map_err(|e| e.to_string())
    } else {
        window.maximize().map_err(|e| e.to_string())
    }
}

/// The size the window really has after a resize request, in CSS pixels.
#[derive(serde::Serialize)]
struct WinSize {
    width: f64,
    height: f64,
    scale: f64,
    physical_width: f64,
    physical_height: f64,
    /// The monitor's physical size, so a request that cannot fit is visible as
    /// such in the QA log instead of looking like a window-manager bug.
    screen_width: f64,
    screen_height: f64,
}

/// The QA device scale factor, when the harness forced one.
///
/// Unset in production, so a normal install keeps its real display scale. `browser_args`
/// turns the same variable into `--force-device-scale-factor`, and this is the
/// number the webview then reports as `devicePixelRatio`.
fn qa_scale() -> Option<f64> {
    let raw = std::env::var("JARVIS_QA_SCALE").ok()?;
    let scale: f64 = raw.trim().parse().ok()?;
    (scale > 0.5 && scale <= 4.0).then_some(scale)
}

/// Set a specific CSS size, un-maximizing first, and report what the OS did.
///
/// WebDriver's Set Window Rect is answered but not applied to this window: the
/// MSI run measured 2560x1380 CSS px when it asked for 1000x640, even after an
/// explicit un-maximize through the app, so the layout row could never measure
/// the size it was titled with. The app's own window API is not ignored, and it
/// returns the size after the request so a caller can check instead of assume.
///
/// `dpr` is the page's `devicePixelRatio`, and the size is a **CSS viewport**
/// size, not a logical window size. Those differ whenever the QA harness forces
/// a device scale factor: on a 125 % display a forced 1.0 means 1000 CSS px are
/// 1000 physical px (800 logical), while `LogicalSize` would deliver 1250. The
/// old signature was the `LogicalSize` one, which is why a request for 1000x640
/// was measured as exactly 1250x800, 1440x900 as 1800x1125 and 1920x1080 as
/// 2400x1350: each exactly the display scale too large.
#[tauri::command]
fn win_set_size(
    window: tauri::Window,
    width: f64,
    height: f64,
    dpr: Option<f64>,
) -> Result<WinSize, String> {
    if !(200.0..=8000.0).contains(&width) || !(200.0..=8000.0).contains(&height) {
        return Err("window size must be between 200 and 8000 CSS pixels".into());
    }
    // The page's own ratio is the only one that maps CSS px to physical px: a
    // forced JARVIS_QA_SCALE can disagree with the display's scale factor, and
    // then `LogicalSize` is the wrong unit. Fall back to the display scale for a
    // caller that does not pass one, which is the normal (unforced) case.
    let os_scale = window.scale_factor().map_err(|e| e.to_string())?;
    // A caller that omits dpr while the harness forced a scale must not get the
    // display's ratio: that is the same two-units bug this command exists to fix.
    let page_dpr = dpr
        .filter(|value| value.is_finite() && *value > 0.25 && *value <= 8.0)
        .unwrap_or_else(|| qa_scale().unwrap_or(os_scale));
    let target_width = (width * page_dpr).round();
    let target_height = (height * page_dpr).round();
    // Un-maximize is asynchronous: SW_RESTORE can land *after* the set_size below
    // and overwrite it with the restored bounds. Wait for the maximized state to
    // clear before asking for the size, rather than racing the restore.
    window.unmaximize().map_err(|e| e.to_string())?;
    let restore_deadline = std::time::Instant::now() + std::time::Duration::from_millis(600);
    while window.is_maximized().unwrap_or(false) {
        if std::time::Instant::now() >= restore_deadline {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    window
        .set_size(tauri::PhysicalSize::new(target_width, target_height))
        .map_err(|e| e.to_string())?;
    // set_size is also a request to the window manager, not a completed operation:
    // reading inner_size on the next line can report the old size. Wait briefly for
    // the reported size to match the request (2 physical px of slack for DPI
    // rounding) and return what the OS says either way, so the caller can check
    // instead of trusting a stale number.
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(600);
    let mut physical = window.inner_size().map_err(|e| e.to_string())?;
    loop {
        if (f64::from(physical.width) - target_width).abs() <= 2.0
            && (f64::from(physical.height) - target_height).abs() <= 2.0
        {
            break;
        }
        if std::time::Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
        physical = window.inner_size().map_err(|e| e.to_string())?;
    }
    let screen = window
        .current_monitor()
        .ok()
        .flatten()
        .map(|monitor| *monitor.size())
        .unwrap_or(tauri::PhysicalSize::new(0, 0));
    Ok(WinSize {
        width: f64::from(physical.width) / page_dpr,
        height: f64::from(physical.height) / page_dpr,
        scale: page_dpr,
        physical_width: f64::from(physical.width),
        physical_height: f64::from(physical.height),
        screen_width: f64::from(screen.width),
        screen_height: f64::from(screen.height),
    })
}

#[tauri::command]
fn win_close(window: tauri::Window) -> Result<(), String> {
    window.close().map_err(|e| e.to_string())
}

#[tauri::command]
fn set_always_on_top(window: tauri::Window, on: bool) -> Result<(), String> {
    window.set_always_on_top(on).map_err(|e| e.to_string())
}

#[tauri::command]
fn open_external(app: tauri::AppHandle, url: String) -> Result<(), String> {
    use tauri_plugin_opener::OpenerExt;
    if !(url.starts_with("http://") || url.starts_with("https://") || url.starts_with("mailto:")) {
        return Err("only http(s) and mailto links can be opened".into());
    }
    app.opener().open_url(url, None::<&str>).map_err(|e| e.to_string())
}

#[tauri::command]
fn notify(app: tauri::AppHandle, title: String, body: String) -> Result<(), String> {
    use tauri_plugin_notification::NotificationExt;
    app.notification()
        .builder()
        .title(title)
        .body(body)
        .show()
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn clipboard_write(app: tauri::AppHandle, text: String) -> Result<(), String> {
    use tauri_plugin_clipboard_manager::ClipboardExt;
    app.clipboard().write_text(text).map_err(|e| e.to_string())
}

/// Exchanges the sealed device token for a short-lived access token and keeps
/// it in the Windows Credential Manager. Returns the token to the UI, which is
/// the only place that needs it.
/// Shared by the command and the Doctor: cached token if we have one, else an
/// exchange over the shared client with its host fallback and retries.
pub async fn session_token_inner(device: Option<String>) -> Result<auth::Session, String> {
    let device = device.ok_or("no device token sealed into this build")?;
    auth::ensure_session(&device)
        .await
        .map_err(|e| format!("{e:#}"))
}

#[tauri::command]
async fn session_token(app: tauri::AppHandle) -> Result<auth::Session, String> {
    session_token_inner(device_token(&app)).await
}

/// WebSocket endpoint on the host the HTTP client is actually using.
///
/// The page asks for this on every connect instead of deriving it from
/// `apiBase`: `apiBase` is configuration, while the remembered host is the one
/// that answered, and the fallback has to cover the socket as well as REST or
/// the two transports disagree the moment the name stops resolving. No ticket is
/// included — it is single use, so the caller fetches one per connection.
#[tauri::command]
async fn ws_url() -> String {
    // Measure before answering: the remembered host is only set after a request
    // has succeeded, and the page can connect before its first one. Probing
    // costs one health call per connection and beats a socket dialling a name
    // that stopped resolving (B-02 AT2).
    let index = net::ensure_reachable_host().await;
    format!("{}/v1/ws", net::ws_origin_of(index))
}

#[tauri::command]
async fn connection_doctor(app: tauri::AppHandle) -> Result<doctor::Report, String> {
    let report = doctor::run(device_token(&app), bridge_port()).await;
    Ok(report)
}

#[tauri::command]
async fn copy_connection_report(app: tauri::AppHandle) -> Result<String, String> {
    use tauri_plugin_clipboard_manager::ClipboardExt;
    let report = doctor::run(device_token(&app), bridge_port()).await;
    let text = report.to_text();
    app.clipboard().write_text(text.clone()).map_err(|e| e.to_string())?;
    Ok(text)
}

#[tauri::command]
fn log_file_path(app: tauri::AppHandle) -> Result<String, String> {
    use tauri::Manager;
    let dir = app.path().app_log_dir().map_err(|e| e.to_string())?;
    Ok(dir.join("jarvis.log").to_string_lossy().to_string())
}

/// The updater, pointed at a test server when the test-only override is set.
///
/// `JARVIS_UPDATE_ENDPOINT` exists so CI can prove rc1 → rc2 without writing a
/// byte to the live update channel: the runner serves `latest.json` and the signed
/// package from 127.0.0.1 and launches the app with this set. With the variable
/// unset the endpoints come from `tauri.conf.json`, which is what ships, so this
/// can never move a real user's updates.
fn update_builder(app: &tauri::AppHandle) -> Result<tauri_plugin_updater::Updater, String> {
    use tauri_plugin_updater::UpdaterExt;
    let builder = app.updater_builder();
    let endpoint = std::env::var("JARVIS_UPDATE_ENDPOINT").unwrap_or_default();
    let endpoint = endpoint.trim();
    if endpoint.is_empty() {
        return builder.build().map_err(|e| format!("{e:#}"));
    }
    let url: tauri::Url = endpoint
        .parse()
        .map_err(|e| format!("JARVIS_UPDATE_ENDPOINT is not a URL ({endpoint}): {e}"))?;
    log::info!("updater: test endpoint override -> {url}");
    let builder = builder.endpoints(vec![url]).map_err(|e| format!("{e:#}"))?;

    // Test-only trust anchor. CI serves the update channel from 127.0.0.1 with a
    // certificate it generated, and importing that into the Windows root store hangs
    // on the runner (two runs lost their whole step to it), so the certificate is
    // trusted by this client and nothing else. The OS store and the shipped
    // endpoints are untouched, and with the variable unset nothing here runs.
    let builder = match std::env::var("JARVIS_UPDATE_CA") {
        Ok(ca) if !ca.trim().is_empty() => {
            let ca = ca.trim().to_string();
            let pem = std::fs::read(&ca).map_err(|e| format!("JARVIS_UPDATE_CA {ca}: {e}"))?;
            let cert = updater_reqwest::Certificate::from_pem(&pem)
                .map_err(|e| format!("JARVIS_UPDATE_CA {ca} is not a PEM certificate: {e}"))?;
            log::info!("updater: trusting the test certificate in {ca}");
            builder.configure_client(move |client| client.add_root_certificate(cert.clone()))
        }
        _ => builder,
    };

    builder.build().map_err(|e| format!("{e:#}"))
}

#[tauri::command]
async fn check_update(app: tauri::AppHandle) -> Result<serde_json::Value, String> {
    let updater = update_builder(&app)?;
    match updater.check().await {
        Ok(Some(update)) => Ok(serde_json::json!({
            "available": true,
            "version": update.version,
            "current": update.current_version,
            "notes": update.body,
        })),
        Ok(None) => Ok(serde_json::json!({ "available": false,
            "current": env!("CARGO_PKG_VERSION") })),
        Err(e) => Err(format!("{e:#}")),
    }
}

#[tauri::command]
async fn install_update(app: tauri::AppHandle) -> Result<(), String> {
    let updater = update_builder(&app)?;
    let update = updater
        .check()
        .await
        .map_err(|e| format!("{e:#}"))?
        .ok_or("no update available")?;
    update
        .download_and_install(|_chunk, _total| {}, || {})
        .await
        .map_err(|e| format!("{e:#}"))?;
    // The process plugin restarts into the new build; the updater's own
    // installer mode leaves the old process running otherwise.
    // Restart into the new build: the plugin's own installer mode leaves the
    // process running, and an app that says "updated" while the old code runs is
    // the exact confusion this round is fixing.
    if let Ok(exe) = std::env::current_exe() {
        let _ = std::process::Command::new(exe).spawn();
    }
    app.exit(0);
    Ok(())
}

#[tauri::command]
fn forget_session() -> Result<(), String> {
    auth::forget_token().map_err(|e| format!("{e:#}"))
}

fn device_token(app: &tauri::AppHandle) -> Option<String> {
    // An installed resource wins when present (a deployment can rotate it
    // without a rebuild), then the token compiled in at build time.
    let from_resource = {
        let mut found = None;
        if let Ok(path) = app
            .path()
            .resolve("device.json", tauri::path::BaseDirectory::Resource)
        {
            if let Ok(raw) = std::fs::read_to_string(path) {
                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw) {
                    found = v
                        .get("device_token")
                        .and_then(|t| t.as_str())
                        .filter(|t| !t.is_empty())
                        .map(|t| t.to_string());
                }
            }
        }
        found
    };
    from_resource.or_else(sealed_device_token)
}

/// The device token sealed at build time. It is compiled into the binary rather
/// than shipped only as a loose file: that makes "is this build paired?"
/// answerable by inspecting the exe instead of trusting the installer payload.
const SEALED_DEVICE_JSON: &str = include_str!("../resources/device.json");

fn sealed_device_token() -> Option<String> {
    let v: serde_json::Value = serde_json::from_str(SEALED_DEVICE_JSON).ok()?;
    v.get("device_token")
        .and_then(|t| t.as_str())
        .filter(|t| !t.is_empty())
        .map(|t| t.to_string())
}

fn show_main(app: &tauri::AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

/// What the UI reads at boot from `window.__JARVIS_CONFIG__`. The device token
/// only appears when the build sealed one; it is the installer-provisioned token
/// and the server can revoke it.
/// WebView2 arguments for the main window: our own flags appended to whatever
/// the environment already asks for.
///
/// WebView2 gives `AdditionalBrowserArguments` precedence over
/// `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`, and msedgedriver (the WebDriver for
/// WebView2) puts `--remote-debugging-port` in that variable. Setting our flags
/// outright therefore removed the automation port and no WebDriver session could
/// attach. Appending keeps both: a normal launch sees exactly the same arguments
/// as before, and an automated launch stays drivable.
fn browser_args() -> String {
    const OURS: &str = "--use-fake-ui-for-media-stream --autoplay-policy=no-user-gesture-required";
    // A spoken reply lives in page timers and animation frames: the caption reveals on a
    // frame and re-checks itself on a 300 ms timer, and the sentence loop used to poll the
    // audio queue every 80 ms. Chromium throttles page timers to about one a minute and
    // stops frames while the window is occluded, which Windows does during a long QA run.
    // B-15 measured the result (run 49027087576): sentence 3's audio ended but the poll
    // never ran again, so the loop sat in `play 2` for 25 s and the caption never settled.
    // The audio graph is exempt from that throttling; a voice assistant that is speaking
    // behind another window must be too. This is a product setting, not a QA one.
    const NO_THROTTLE: &str = "--disable-background-timer-throttling \
--disable-backgrounding-occluded-windows --disable-renderer-backgrounding";
    let base = format!("{OURS} {NO_THROTTLE}");
    // QA only: msedgedriver owns WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS and replaces
    // it with its own automation flags, so the acceptance suite cannot smuggle the
    // fake camera/mic through that variable. JARVIS_QA_FAKE_MEDIA is ours, survives
    // the driver, and adds the device the Windows runner does not have.
    let mut qa = String::new();
    if matches!(std::env::var("JARVIS_QA_FAKE_MEDIA").as_deref(), Ok("1")) {
        qa.push_str(" --use-fake-device-for-media-stream --use-fake-ui-for-media-stream");
        if let Ok(wav) = std::env::var("JARVIS_QA_FAKE_MIC") {
            if !wav.trim().is_empty() {
                qa.push_str(&format!(" --use-file-for-fake-audio-capture={}", wav.trim()));
            }
        }
    }
    // QA only: the acceptance test asks for the layout at three DPI scales. Windows
    // display scaling is a per-session setting the runner cannot change without a
    // sign-out, so the same effect is applied to the WebView's device scale factor.
    if let Ok(scale) = std::env::var("JARVIS_QA_SCALE") {
        let scale = scale.trim();
        if scale.parse::<f64>().map(|value| value > 0.5).unwrap_or(false) {
            qa.push_str(&format!(" --force-device-scale-factor={scale}"));
        }
    }
    match std::env::var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS") {
        Ok(existing) if !existing.trim().is_empty() => format!("{} {base}{qa}", existing.trim()),
        _ => format!("{base}{qa}"),
    }
}

fn boot_config(app: &tauri::AppHandle) -> serde_json::Value {
    let api_base = net::host_name(0).to_string();
    let mut cfg = serde_json::json!({
        "apiBase": api_base,
        "deviceName": "desktop",
        "pushToTalk": "Ctrl+Space",
        "bridgeBase": format!("http://127.0.0.1:{}", bridge_port()),
        "bridgePort": bridge_port(),
        "version": env!("CARGO_PKG_VERSION"),
        // Chosen in Settings; empty means "system default", which is what
        // getUserMedia does when no deviceId is passed.
        "deskCameraId": "",
        "monitorId": "",
    });
    if let Some(tok) = device_token(app) {
        cfg["deviceToken"] = serde_json::Value::String(tok);
    }
    cfg
}

#[derive(serde::Deserialize)]
pub struct HttpRequest {
    method: String,
    /// Path on the API, e.g. "/v1/turns". Must start with /v1/ or be /v1/health.
    path: String,
    body: Option<String>,
    /// Raw bytes for endpoints that take binary bodies (e.g. /v1/utterance WAV).
    /// Wins over `body`.
    body_b64: Option<String>,
    headers: Option<std::collections::HashMap<String, String>>,
    timeout_ms: Option<u64>,
}

#[derive(Serialize)]
pub struct HttpResponse {
    status: u16,
    body_b64: String,
    content_type: Option<String>,
}

/// REST calls for the webview. Chromium refuses a cross-origin fetch when the
/// API sends no CORS headers, and the v6 API does not; this command makes the
/// request from Rust instead, so the UI never needs a CORS exemption. It also
/// attaches the access token, so the UI never holds the device token.
#[tauri::command]
async fn jarvis_http(app: tauri::AppHandle, req: HttpRequest) -> Result<HttpResponse, String> {
    if !(req.path.starts_with("/v1/") || req.path == "/v1/health") {
        return Err("only /v1/* paths can be requested".into());
    }

    let (body, content_type, body_is_octet) = prepare_body(req.body, req.body_b64, req.headers.as_ref())?;

    let mut bearer: Option<String> = None;
    if let Some(session) = auth::ensure_session(
        &device_token(&app).ok_or("this build has no device token sealed into it")?,
    )
    .await
    .ok()
    {
        bearer = Some(session.access_token);
    }

    let method = reqwest::Method::from_bytes(req.method.to_uppercase().as_bytes())
        .map_err(|_| "invalid method".to_string())?;

    let mut response = send_api(
        method.clone(),
        req.path.clone(),
        body.clone(),
        content_type.clone(),
        bearer.clone(),
    )
    .await?;
    if response.status == 401 {
        // A 401 is a revoked token, not a transient failure: clear and retry once.
        log::warn!("API answered 401, refreshing the access token once");
        let device = device_token(&app);
        if let Some(device) = device {
            if let Ok(session) = auth::refresh(&device).await {
                bearer = Some(session.access_token.clone());
                response = send_api(
                    method.clone(),
                    req.path.clone(),
                    body.clone(),
                    content_type.clone(),
                    Some(session.access_token),
                )
                .await?;
            }
        }
    }

    use base64::{engine::general_purpose::STANDARD, Engine as _};
    let _ = body_is_octet;
    Ok(HttpResponse {
        status: response.status,
        body_b64: STANDARD.encode(&response.body),
        content_type: response.content_type,
    })
}

async fn send_api(
    method: reqwest::Method,
    path: String,
    body: Option<Vec<u8>>,
    content_type: String,
    bearer: Option<String>,
) -> Result<net::ApiResponse, String> {
    net::send(net::ApiRequest {
        method,
        path,
        body,
        content_type: Some(content_type.as_str()),
        bearer: bearer.as_deref(),
        attempts: 3,
    })
    .await
    .map_err(|e| format!("{e:#}"))
}

/// Split the string/base64 body and work out the content type. Kept separate so
/// the JSON and binary paths are readable in one place.
fn prepare_body(
    body: Option<String>,
    body_b64: Option<String>,
    headers: Option<&std::collections::HashMap<String, String>>,
) -> Result<(Option<Vec<u8>>, String, bool), String> {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    let mut content_type = "application/json".to_string();
    let mut base64_flag = false;
    if let Some(headers) = headers {
        for (k, v) in headers {
            if k.eq_ignore_ascii_case("x-body-encoding") {
                base64_flag = v.eq_ignore_ascii_case("base64");
            } else if k.eq_ignore_ascii_case("content-type") {
                content_type = v.clone();
            }
        }
    }
    let raw = if let Some(b64) = body_b64 {
        Some(STANDARD.decode(b64).map_err(|e| format!("body_b64 is not base64: {e}"))?)
    } else if let Some(text) = body {
        if base64_flag {
            Some(STANDARD.decode(text.trim()).map_err(|e| format!("body is not base64: {e}"))?)
        } else {
            Some(text.into_bytes())
        }
    } else {
        None
    };
    let is_octet = content_type.contains("octet-stream") || content_type.contains("audio/");
    Ok((raw, content_type, is_octet))
}

#[tauri::command]
async fn capture_app_window(app: tauri::AppHandle) -> Result<serde_json::Value, String> {
    use tauri::Manager;
    let window = app.get_webview_window("main").ok_or("no main window")?;
    let pos = window.outer_position().map_err(|e| e.to_string())?;
    let size = window.outer_size().map_err(|e| e.to_string())?;
    let shot = capture::capture_screen_async(None)
        .await
        .map_err(|e| format!("{e:#}"))?;

    use base64::{engine::general_purpose::STANDARD, Engine as _};
    let raw = STANDARD.decode(&shot.base64).map_err(|e| e.to_string())?;
    let img = image::load_from_memory(&raw).map_err(|e| e.to_string())?;
    // Screen pixels vs captured pixels differ: the capture is downscaled to
    // <=1600 px, so crop with the same ratio rather than raw coordinates.
    let monitor_width = window
        .current_monitor()
        .ok()
        .flatten()
        .map(|m| m.size().width as f64)
        .unwrap_or(shot.width as f64);
    let scale = if monitor_width > 0.0 {
        shot.width as f64 / monitor_width
    } else {
        1.0
    };
    let x = (pos.x as f64 * scale).round().max(0.0) as u32;
    let y = (pos.y as f64 * scale).round().max(0.0) as u32;
    let w = ((size.width as f64 * scale).round() as u32).min(img.width().saturating_sub(x)).max(1);
    let h = ((size.height as f64 * scale).round() as u32).min(img.height().saturating_sub(y)).max(1);
    let crop = img.crop_imm(x, y, w, h);

    let dir = app.path().app_cache_dir().map_err(|e| e.to_string())?;
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let path = dir.join(format!(
        "app-{}.jpg",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis())
            .unwrap_or(0)
    ));
    crop.save_with_format(&path, image::ImageFormat::Jpeg)
        .map_err(|e| e.to_string())?;
    // Both a path (for tools that take one) and the bytes (JS cannot read a
    // path). The crop is re-encoded from the in-memory image, so the base64 is
    // the same pixels the file holds.
    let mut jpeg = std::io::Cursor::new(Vec::new());
    crop.write_to(&mut jpeg, image::ImageFormat::Jpeg)
        .map_err(|e| e.to_string())?;
    Ok(serde_json::json!({
        "path": path.to_string_lossy(),
        "jpegBase64": STANDARD.encode(jpeg.into_inner()),
        "width": w,
        "height": h
    }))
}

#[tauri::command]
fn mic_permission_state() -> &'static str {
    // The shell auto-accepts the app's own media permission requests (Chromium's
    // --use-fake-ui-for-media-stream), so there is never a pending web permission
    // prompt. Windows itself can still refuse at Settings > Privacy > Microphone,
    // in which case getUserMedia rejects at call time — this command must not
    // claim more than the web layer.
    "auto_granted"
}

#[tauri::command]
fn set_autostart(app: tauri::AppHandle, enabled: bool) -> Result<(), String> {
    use tauri_plugin_autostart::ManagerExt;
    let manager = app.autolaunch();
    if enabled { manager.enable() } else { manager.disable() }.map_err(|e| e.to_string())
}

fn build_tray(app: &tauri::AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "Open Jarvis", true, None::<&str>)?;
    let mute = MenuItem::with_id(app, "mute", "Mute microphone", true, None::<&str>)?;
    let screen = MenuItem::with_id(app, "screen", "Screen sharing", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, "quit", "Quit Jarvis", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &mute, &screen, &sep, &quit])?;

    let mut builder = TrayIconBuilder::with_id("main")
        .tooltip("Jarvis")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open" => show_main(app),
            "mute" => {
                let _ = app.emit("tray://toggle-mic", ());
            }
            "screen" => {
                let _ = app.emit("tray://toggle-screen-share", ());
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

/// Where a launch records its version and exe path, so a running copy can tell
/// whether the thing the user just double-clicked is newer than itself.
fn beacon_path() -> std::path::PathBuf {
    let base = std::env::var("LOCALAPPDATA")
        .map(std::path::PathBuf::from)
        .or_else(|_| std::env::var("HOME").map(|h| std::path::PathBuf::from(h).join(".local/share")))
        .unwrap_or_else(|_| std::env::temp_dir());
    base.join("nl.rishanpancham.jarvis")
}

#[derive(serde::Serialize, serde::Deserialize)]
struct Beacon {
    version: String,
    exe: String,
}

fn write_beacon() {
    let dir = beacon_path();
    let _ = std::fs::create_dir_all(&dir);
    let exe = std::env::current_exe()
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_default();
    let beacon = Beacon {
        version: env!("CARGO_PKG_VERSION").to_string(),
        exe,
    };
    if let Ok(text) = serde_json::to_string(&beacon) {
        let _ = std::fs::write(dir.join("instance.json"), text);
    }
}

fn read_beacon() -> Option<Beacon> {
    let text = std::fs::read_to_string(beacon_path().join("instance.json")).ok()?;
    serde_json::from_str(&text).ok()
}

fn version_is_newer(candidate: &str, running: &str) -> bool {
    let parse = |v: &str| {
        v.split('.')
            .map(|p| p.parse::<u64>().unwrap_or(0))
            .collect::<Vec<_>>()
    };
    let (a, b) = (parse(candidate), parse(running));
    for i in 0..3 {
        let x = a.get(i).copied().unwrap_or(0);
        let y = b.get(i).copied().unwrap_or(0);
        if x != y {
            return x > y;
        }
    }
    false
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let mut builder = tauri::Builder::default();

    // A launch records what it is before the single-instance plugin can hand
    // over to an older running copy. Without this, installing 7.2.0 over 7.0.1
    // left the user looking at the old process and calling it "still broken".
    write_beacon();

    builder = builder
        .plugin(
            // Builder::new() already carries Stdout and LogDir, so adding them
            // again wrote every line twice into the same file — two handles on
            // one file, and the second one truncated the startup lines (which is
            // why the bridge's "listening" line never appeared).
            tauri_plugin_log::Builder::new()
                .clear_targets()
                .target(tauri_plugin_log::Target::new(
                    tauri_plugin_log::TargetKind::LogDir {
                        file_name: Some("jarvis".into()),
                    },
                ))
                .target(tauri_plugin_log::Target::new(
                    tauri_plugin_log::TargetKind::Stdout,
                ))
                .level(log::LevelFilter::Info)
                .max_file_size(5_000_000)
                .rotation_strategy(tauri_plugin_log::RotationStrategy::KeepAll)
                .build(),
        )
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            let running = env!("CARGO_PKG_VERSION");
            if let Some(beacon) = read_beacon() {
                if version_is_newer(&beacon.version, running) {
                    log::warn!(
                        "a newer Jarvis ({}) was launched while {} is running: handing over",
                        beacon.version,
                        running
                    );
                    let exe = beacon.exe.clone();
                    app.exit(0);
                    // Start the newer build once this process is gone.
                    std::thread::spawn(move || {
                        std::thread::sleep(std::time::Duration::from_millis(600));
                        if !exe.is_empty() {
                            let _ = std::process::Command::new(exe).spawn();
                        }
                    });
                    return;
                }
            }
            show_main(app);
        }))
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .app_name("Jarvis")
                .build(),
        );

    builder
        .setup(|app| {
            let handle = app.handle().clone();

            // The window is created here rather than in tauri.conf.json so the
            // config script is injected before index.html's modules execute:
            // The config.js reads window.__JARVIS_CONFIG__ first.
            // Reserve and publish the bridge port BEFORE the page exists: the
            // injected __JARVIS_CONFIG__ carries it, and picking the port later
            // handed the UI `http://127.0.0.1:0` — every feed call failed while
            // the bridge itself was up and answering on 8790 (run 47917267547).
            let port = pick_bridge_port();
            BRIDGE_PORT.store(port, std::sync::atomic::Ordering::SeqCst);

            let script = format!("window.__JARVIS_CONFIG__ = {};", boot_config(&handle));
            let window = tauri::WebviewWindowBuilder::new(
                &handle,
                "main",
                tauri::WebviewUrl::App("index.html".into()),
            )
            .title("Jarvis")
            .inner_size(1440.0, 900.0)
            .min_inner_size(1000.0, 640.0)
            .decorations(false)
            .maximized(true)
            .visible(true)
            // Auto-accept the app's own camera/mic permission requests instead of
            // showing a WebView2 prompt on every launch; the UI still shows its
            // own indicator, and nothing else is granted. Chromium also stops
            // gating audio playback on a user gesture.
            //
            // These MUST be merged with WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS, not
            // written over it: WebView2 gives AdditionalBrowserArguments
            // precedence, and msedgedriver puts `--remote-debugging-port` in that
            // environment variable. Replacing it made the app undrivable under
            // WebDriver — every session died with "DevToolsActivePort file
            // doesn't exist" on the Windows runner.
            .additional_browser_args(&browser_args())
            .initialization_script(&script)
            .build()?;

            // The minimum is 1000x640 *logical* px, but the QA layout row's
            // assertion is a 1000x640 *CSS* viewport. When the harness forces a
            // device scale factor that disagrees with the display's, those are two
            // different windows: on the runner's 125 % display a forced 1.0 asked
            // for 1000 CSS px and the 1000-logical-px floor silently answered
            // 1250x800, which is the exact 1.25x the last run measured. Scale the
            // floor by the same ratio so the CSS floor stays the one the product
            // promises. Unset in production, where the ratio is 1.
            if let Some(scale) = qa_scale() {
                let os_scale = window.scale_factor().unwrap_or(scale);
                if (scale - os_scale).abs() > 0.01 {
                    let ratio = scale / os_scale;
                    let floor = tauri::LogicalSize::new(1000.0 * ratio, 640.0 * ratio);
                    if let Err(error) = window.set_min_size(Some(tauri::Size::Logical(floor))) {
                        // QA-only and not worth refusing to start over; the layout
                        // row will still fail honestly if the floor did not move.
                        eprintln!("could not scale the window floor for QA: {error}");
                    }
                }
            }

            build_tray(&handle)?;

            // Push-to-talk: Ctrl+Space by default. The UI owns the recording; we
            // only forward the press and the release.
            {
                use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut};
                let ptt = Shortcut::new(Some(Modifiers::CONTROL), Code::Space);
                let gs = tauri_plugin_global_shortcut::Builder::new()
                    .with_handler(move |app, shortcut, event| {
                        if *shortcut == ptt {
                            use tauri_plugin_global_shortcut::ShortcutState::*;
                            let topic = match event.state() {
                                Pressed => "hotkey://ptt-down",
                                Released => "hotkey://ptt-up",
                            };
                            let _ = app.emit(topic, ());
                        }
                    })
                    .build();
                app.handle().plugin(gs)?;
                if let Err(e) = app.global_shortcut().register(ptt) {
                    log::warn!("could not register Ctrl+Space: {e}");
                }
            }

            // The flight bridge is local and cheap: start it with the app so the
            // map, aircraft and satellites work the moment the window opens. The
            // port was chosen above, before the window, and is exposed through
            // both `bridge_base` and the injected config, so a stale copy on 8790
            // cannot leave this instance without a feed.
            tauri::async_runtime::spawn(async move {
                if let Err(e) = jarvis_bridge::serve(port).await {
                    log::error!("flight bridge failed to start on {port}: {e:#}");
                    return;
                }
                log::info!("flight bridge listening on 127.0.0.1:{port}");
            });

            // Test-only auto-update (B-12). With JARVIS_UPDATE_ENDPOINT set, the
            // app checks that endpoint shortly after launch and installs whatever
            // it offers, which is how CI proves rc1 → rc2 with no clicks. Unset in
            // every shipped build, so a real user's app never checks on its own.
            if std::env::var("JARVIS_UPDATE_ENDPOINT")
                .map(|v| !v.trim().is_empty())
                .unwrap_or(false)
            {
                let update_handle = handle.clone();
                std::thread::spawn(move || {
                    // Let the window and the log file exist first: the evidence for
                    // this row is the app's own log, and a check that runs before
                    // the logger is up proves nothing to the report.
                    std::thread::sleep(std::time::Duration::from_secs(10));
                    tauri::async_runtime::block_on(async move {
                        let updater = match update_builder(&update_handle) {
                            Ok(updater) => updater,
                            Err(e) => {
                                log::error!("updater: {e}");
                                return;
                            }
                        };
                        match updater.check().await {
                            Ok(Some(update)) => {
                                log::info!(
                                    "updater: {} -> {} offered by the test endpoint",
                                    update.current_version,
                                    update.version
                                );
                                match update.download_and_install(|_, _| {}, || {}).await {
                                    Ok(()) => {
                                        log::info!("updater: installed {}", update.version);
                                        if let Ok(exe) = std::env::current_exe() {
                                            let _ = std::process::Command::new(exe).spawn();
                                        }
                                        update_handle.exit(0);
                                    }
                                    Err(e) => log::error!("updater: install failed: {e:#}"),
                                }
                            }
                            Ok(None) => log::info!("updater: the test endpoint offers nothing newer"),
                            Err(e) => log::error!("updater: check failed: {e:#}"),
                        }
                    });
                });
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            app_config,
            bridge_base,
            capture_screen,
            screen_info,
            system_stats,
            win_minimize,
            win_toggle_maximize,
            win_set_size,
            win_close,
            set_always_on_top,
            open_external,
            notify,
            clipboard_write,
            session_token,
            ws_url,
            forget_session,
            set_autostart,
            jarvis_http,
            capture_app_window,
            mic_permission_state,
            connection_doctor,
            copy_connection_report,
            log_file_path,
            check_update,
            install_update,
            operator::op_fs_list,
            operator::op_fs_read,
            operator::op_process_list,
            operator::op_process_launch,
            operator::op_window_list,
            operator::op_window_focus,
            operator::op_approve,
            operator::op_pointer_click,
            operator::op_key_type
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
