fn main() {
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
