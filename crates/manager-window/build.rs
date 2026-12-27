fn main() {
    // Tauri embeds `frontendDist` at COMPILE time: the tauri_build proc macro
    // dies with a bare "proc macro panicked" if the directory isn't there, and a
    // fresh clone has none (`dist/` is gitignored, and this window has no real
    // frontend of its own — the dashboard is served by the shell). Guarantee a
    // placeholder so fresh clones and CI runners build, and leave a real built
    // dashboard in place when someone has put one there.
    let dist = std::path::Path::new("dist");
    if let Err(e) = std::fs::create_dir_all(dist) {
        println!("cargo:warning=could not create {}: {e}", dist.display());
    }
    let index = dist.join("index.html");
    if !index.exists() {
        if let Err(e) = std::fs::write(
            &index,
            "<!doctype html><meta charset=utf-8>\
             <title>LLM Manager</title>\
             <p>The Manager window is loaded from the dashboard; this page is a\
             build placeholder.</p>",
        ) {
            println!("cargo:warning=could not write {}: {e}", index.display());
        }
    }

    // AppManifest::commands autogenerates allow-$command ACL entries so the
    // bridge commands can be listed in capabilities (required for IPC from
    // remote-origin windows — the dashboard is served by the backend, not
    // embedded assets).
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(
            tauri_build::AppManifest::new().commands(&[
                "app_kind",
                "copy_text",
                "open_external",
                "set_theme",
                "open_webui",
            ]),
        ),
    )
    .unwrap();
}
