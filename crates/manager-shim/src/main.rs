fn main() -> anyhow::Result<()> {
    // Kept for dev/rehearsal (`cargo run -p manager-shim`); the unified
    // `manager` binary embeds the same logic via the library.
    let rt = tokio::runtime::Runtime::new().expect("runtime");
    rt.block_on(manager_shim::cli::run_cli_from(
        std::env::args().skip(1),
    ))
}
