# Preview macOS login jobs for a local Manager checkout

Use this experimental generator to inspect the two per-user LaunchAgent definitions for a local Python backend and a standalone Next.js dashboard. It prints one XML file to standard output. It never calls launchctl, installs dependencies, or changes Settings.

## Before generating

Use a trusted checkout and runtimes that only you or an administrator can modify. Verify both services manually first. The backend needs `.venv/bin/python` and `app.py`. The frontend needs an absolute Node executable path and a complete build under `frontend/.next/standalone`, including the static assets. Checking the entry points does not verify the build.

This preview targets the default checkout-local `config/` and loopback ports 9000 and 3000. The generator refuses an existing `config/security.env`, a nonempty `MANAGER_TOKEN`, or a nonempty `LLM_MANAGER_CONFIG_DIR`. It cannot infer settings used by another installation. If you depend on a token, a shared configuration directory, custom ports or LAN access, keep your existing setup. Do not remove security settings to generate these files.

## Generate and inspect

Run from the repository root in a macOS shell. The temporary directory is outside the LaunchAgents search path.

```sh
preview="$(mktemp -d)" || exit 1
python3 -I scripts/macos_launchd.py backend > "$preview/backend.plist" &&
  plutil -lint "$preview/backend.plist"
python3 -I scripts/macos_launchd.py frontend --node "$(command -v node)" > "$preview/frontend.plist" &&
  plutil -lint "$preview/frontend.plist"
```

Inspect each successful result with `plutil -p`. Check the executable, working directory, environment and label. Paths are absolute. Regenerate after moving the checkout or changing runtimes.

## Lifecycle

Loading a definition would run its process as the logged-in user. Neither job retries on exit or guarantees startup order. These are login jobs, so they cannot provide a dashboard before login. Avoid loading them alongside another Manager listening on the same ports.

The preview does not register jobs or connect the dashboard's boot toggle. Discard the two temporary files after review. A successful plist check confirms syntax only. It does not verify a login session, the application, or the availability of the ports.
