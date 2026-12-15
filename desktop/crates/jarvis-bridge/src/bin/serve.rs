//! Standalone bridge runner, for parity testing against the Python original.
use std::env;

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    env_logger::init();
    let port: u16 = env::args()
        .nth(1)
        .unwrap_or_else(|| "8899".to_string())
        .parse()?;
    println!("jarvis-bridge listening on http://127.0.0.1:{port}");
    jarvis_bridge::serve(port).await
}
