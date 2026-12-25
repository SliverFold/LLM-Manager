//! Unified manager binary: one artifact, two modes — busybox-style.
//!
//!   manager shell            (aka manager-server / manager-shell via argv[0])
//!   manager shim --config …  (aka manager-shim via argv[0])
//!
//! Packaging ships ONE binary; the systemd unit and _ensure_shim each get the
//! subcommand they need (or a symlink name). Processes stay separate — the
//! shim is on the chat hot path and restarts with every service change; the
//! shell owns the dashboard port and must never take chat down with it.

fn usage() -> ! {
    eprintln!(
        "usage:\n  manager shell                 # dashboard shell on :3000 (SHELL_PORT, BACKEND_ORIGIN, STATIC_DIR)\n  manager shim --config X.json [--admin PORT] [--pidfile PATH]"
    );
    std::process::exit(2);
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let mut argv: Vec<String> = std::env::args().collect();

    // argv[0] wins (symlink/hardlink deployments: manager-shell, manager-shim
    // behave exactly like the standalone binaries); otherwise the first
    // argument is the subcommand.
    let name = argv
        .first()
        .map(|p| {
            std::path::Path::new(p)
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default()
        })
        .unwrap_or_default();

    let mode = if name.contains("shim") {
        "shim"
    } else if name.contains("shell") || name.contains("server") {
        "shell"
    } else if argv.get(1).map(String::as_str) == Some("shim") {
        argv.remove(1);
        "shim"
    } else if argv.get(1).map(String::as_str) == Some("shell") {
        argv.remove(1);
        "shell"
    } else {
        usage();
    };

    match mode {
        "shim" => manager_shim::cli::run_cli_from(argv.into_iter().skip(1)).await,
        _ => {
            manager_server::run().await;
            Ok(())
        }
    }
}
