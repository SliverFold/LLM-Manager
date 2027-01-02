# LLM Manager menu for macOS

The optional **LLM** menu opens an existing dashboard and shows local hardware information. It works independently of the server. It doesn't install the backend, launch models, request a token, register a login item or make background network requests.

## Build and run

Use a trusted local checkout in a logged-in macOS desktop session with Swift 6 and the macOS SDK. Check `swiftc --version` and `xcrun --show-sdk-path`. From the repository root, run the following command.

```sh
sh macos/build-menu.sh
```

This runs the menu tests, builds a local app in a fresh temporary directory, signs it ad hoc, verifies its signature, then prints a hardware check and the app path. No package manager is required. The signature is for local use and provides no publisher identity or notarization.

In Finder, use **Go → Go to Folder** to visit the printed path's parent folder. Move **LLM Manager Menu.app** to your own Applications folder if you want to keep it, then open it. Click **LLM** in the menu bar. **Open dashboard** asks your default browser to open `http://127.0.0.1:3000/`. Only use it when your own trusted dashboard is listening there.

For a different local frontend port, quit the menu app and run its executable from the folder containing the app.

```sh
"./LLM Manager Menu.app/Contents/MacOS/ManagerMenu" --port 3100
```

Use **Quit menu bar app** to exit. This leaves the server alone. To uninstall, quit and move the app to the Trash.

## Reading the menu

- Apple silicon detection uses the hardware's arm64 capability. The CPU label is separate from the default Metal device name.
- The recommended GPU working set is Metal's guidance for allocations. On unified-memory hardware it shares physical memory. Never add the two figures when sizing a model.
- GPU activity is a device-wide driver reading for the default Metal device. The menu samples on opening and every two seconds while open. Other applications contribute to this reading. It cannot tell how busy a specific model is.
- The optional IOKit performance counter can be unavailable or change across releases. An unavailable reading means unknown, even when the GPU is working. No elevated access is needed.

## Troubleshooting

- **No dashboard** — Check the running frontend port. Port 9000 is normally the Python API. Opening the menu does not start either service.
- **Missing GPU activity** — Run the executable with `--check` for a single sample without starting the menu. A Metal device can be present even if its driver exposes no usable counter.
- **Build fails** — Verify the selected developer tools and SDK. Build on the destination Mac. The tests use AppKit and need a desktop session.
- **Menu not visible** — Check the menu bar for **LLM**, including behind the camera housing on narrower screens. This accessory has no Dock window.

The smoke tests inject a dashboard opener, exercise the menu actions, and check missing GPU data and invalid ports. They do not open a browser or require a running server.
