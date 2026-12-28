//! manager-shim CLI — same surface as shim.py so the manager's
//! _ensure_shim can swap it in unchanged:
//!   manager-shim --config X.json [--admin 9010] [--pidfile ~/LLM-Manager/shim.pid]
//!
//! Lifecycle rules ported from shim.py main() (all incident-derived):
//! - every public port failed to bind -> exit 1 WITHOUT writing a pidfile
//!   (a pid-holding process that serves nothing steers clients at a dead
//!   upstream and gets reaped as the wrong process),
//! - admin /stats must be answering within 7 s or the public ports are
//!   given back and the process exits 1,
//! - SIGTERM/SIGINT -> clean shutdown.

use crate::{admin, load_config, Shim, ADMIN_PORT_DEFAULT};
use std::sync::Arc;
use std::time::Duration;

fn usage() -> ! {
    eprintln!("usage: manager-shim --config CONFIG.json [--admin PORT] [--pidfile PATH]");
    std::process::exit(2);
}

/// shim.py's `default=os.path.expanduser('~/LLM-Manager/shim.pid')`. The rule is
/// `manager_net::home` — on Windows that is %USERPROFILE%, never $HOME, and the
/// pidfile is what `manager stop` matches, so an expansion the backend would not
/// make means a shim the stopper cannot find.
fn expand_home(p: &str) -> String {
    manager_net::home::expand_user(p)
}

/// Run the shim; `args` is argv *after* the program (and any subcommand).
pub async fn run_cli_from<I: Iterator<Item = String>>(args: I) -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .init();

    // Same three flags as the python shim (drop-in under the manager).
    let mut config: Option<String> = None;
    let mut admin_port: u16 = ADMIN_PORT_DEFAULT;
    let mut pidfile = expand_home("~/LLM-Manager/shim.pid");
    let mut args = args;
    while let Some(a) = args.next() {
        match a.as_str() {
            "--config" => config = args.next(),
            "--admin" => {
                admin_port = args
                    .next()
                    .and_then(|v| v.parse().ok())
                    .unwrap_or_else(|| usage())
            }
            "--pidfile" => pidfile = expand_home(&args.next().unwrap_or_else(|| usage())),
            "-h" | "--help" => usage(),
            other => {
                eprintln!("manager-shim: unknown argument {other}");
                usage();
            }
        }
    }
    let config = config.unwrap_or_else(|| usage());
    let cfgs = load_config(&config)?;

    let shim = Arc::new(Shim::start(&cfgs, 4, Duration::from_millis(500)).await);
    if shim.services.is_empty() {
        // shim.py: "A process that serves nothing but writes its own pid
        // into shim.pid is worse than no process."
        eprintln!("shim: no listener bound (ports already held), exiting");
        std::process::exit(1);
    }

    // Admin port: the old shim may still hold it briefly during a restart —
    // 20 tries / 300 ms, exactly like shim.py's _admin_serve.
    let admin_listener = {
        let mut bound = None;
        for _ in 0..20 {
            match manager_net::bind_owned("127.0.0.1", admin_port) {
                Ok(l) => {
                    bound = Some(l);
                    break;
                }
                Err(_) => tokio::time::sleep(Duration::from_millis(300)).await,
            }
        }
        bound
    };
    let Some(admin_listener) = admin_listener else {
        // shim.py: /stats answering is what makes this shim visible to the
        // manager's restart/reap paths. Invisible-but-holding-ports is the
        // Dec 7 half-dead state; refuse to exist instead.
        eprintln!("shim: admin port {admin_port} never bound, giving up public ports");
        std::process::exit(1);
    };
    let admin_router = axum::Router::new()
        .route("/stats", axum::routing::get(admin::admin_handler))
        .route("/health", axum::routing::get(admin::admin_handler))
        .fallback(admin::admin_handler)
        .with_state(shim.clone());
    tokio::spawn(async move {
        let _ = axum::serve(admin_listener, admin_router).await;
    });

    // Give /stats a moment to actually answer before claiming life
    // (shim.py waits up to 7 s on an event; a local bind is instant, so a
    // quick probe covers the same contract).
    let probe = format!("http://127.0.0.1:{admin_port}/health");
    let admin_up = tokio::time::timeout(Duration::from_secs(7), async {
        let client = reqwest::Client::new();
        loop {
            if let Ok(r) = client.get(&probe).send().await {
                if r.status().is_success() {
                    return true;
                }
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .unwrap_or(false);
    if !admin_up {
        eprintln!("shim: admin /stats never answered, giving up public ports");
        std::process::exit(1);
    }

    std::fs::write(&pidfile, std::process::id().to_string())?;
    tracing::info!(
        "manager-shim up: {} listener(s) {}, admin :{admin_port}",
        shim.services.len(),
        shim.services
            .values()
            .map(|s| s.public_port.to_string())
            .collect::<Vec<_>>()
            .join(",")
    );

    // SIGTERM/SIGINT -> exit(0), same as shim.py's _stop.
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};
        let mut term = signal(SignalKind::terminate())?;
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {}
            _ = term.recv() => {}
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
    Ok(())
}
