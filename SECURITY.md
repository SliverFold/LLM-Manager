# Security policy

LLM-Manager is an **operator tool for a machine you own**. It runs a local web
dashboard that can start containers, install packages and stop services, so the
threat model here is "who can reach the dashboard, and what they can make it do" —
not a public multi-tenant service.

## Supported versions

| Version | Supported |
| ------- | --------- |
| The latest release (see [Releases](https://github.com/SliverFold/LLM-Manager/releases)) | ✅ |
| `main` (what the CI shards test on every push) | ✅ |
| Anything older | best effort — please update first and check whether it still reproduces |

Report against the current release. A fix ships in the next release; the
changelog says which one.

## Reporting a vulnerability

Use **private vulnerability reporting**: open
[Security → Report a vulnerability](https://github.com/SliverFold/LLM-Manager/security/advisories/new)
on this repository. Do not open a public issue, PR or Discussion for a live
vulnerability — this project's dashboard can start privileged containers and the
fix usually needs to ship before the details are public.

Please include:

- the version (`Settings` shows it; or the release tag of the asset you installed),
- how the dashboard is reached (loopback, LAN, the phone-access toggle, Tailscale),
- whether you were already signed in as the admin,
- the exact request or click path, and what privilege you gained.

We aim to acknowledge within 7 days and ship a fix or an explicit decision within
30. We will credit you in the release notes unless you ask us not to.

## What the default install already assumes

Understood as **intended behaviour**, not findings, unless you can show it breaks
in a different way:

- **The backend binds `127.0.0.1` by default.** Nothing is reachable from the LAN
  unless you deliberately set `HOST=0.0.0.0`, enable *Phone access* in Settings, or
  publish the machine over Tailscale.
- **Exposing the dashboard is a choice you make in Settings**, and it is paired
  with a token wall: unpaired browsers get 403, and pairing uses a one-time
  `?token=` link / QR. A report that "the dashboard is reachable when I turned on
  phone access" is configuration, not a bug — one that says *"I never turned it on
  and it is still reachable"* is.
- **Secrets stay in files with owner-only modes** (`config/keys/*.key`, the gateway
  master key, the key-store `db.key` are `0600`, and the container reads them as a
  mounted secret file). A finding that these leak *into* a log, a URL or the
  diagnostics bundle is a real bug — the diagnostics bundle is written to redact
  them.
- **The model-access gateway binds loopback** (`HOST=127.0.0.1`) and requires its
  master key; it is not meant to be an open relay.
- **Tailscale is the intended remote path.** If the app leaks tokens, keys or full
  prompt bodies into logs, the diagnostics bundle, the browser URL or the query
  string, that is a bug worth reporting.

## Out of scope

- Attacking a machine that is already compromised, or a dashboard you reached with
  someone else's admin token.
- Vulnerabilities in upstream components (vLLM, llama.cpp, LiteLLM, ComfyUI,
  Tailscale, container images) unless LLM-Manager installs or configures them in a
  way that makes the problem worse — in that case report it here too and we will
  take it upstream.
- Prompt-injection or jailbreaks against the models themselves.
- Dependency CVEs with no reachable path in this app; a private note is still
  welcome.
