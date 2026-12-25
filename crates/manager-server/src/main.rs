fn main() {
    // Kept for dev/rehearsal (`cargo run -p manager-server`); the unified
    // `manager` binary embeds the same logic via the library.
    let rt = tokio::runtime::Runtime::new().expect("runtime");
    rt.block_on(manager_server::run());
}
