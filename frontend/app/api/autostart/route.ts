// Local API route — answered by the Next server itself, NOT the Flask
// backend (the /api rewrite only proxies what has no filesystem route).
//
// Login autostart for the AppImage version. AppImage installs have no
// systemd unit; their login entry point is the XDG autostart .desktop file
// AppRun's do_autostart() writes, pointing at $APPIMAGE. The backend often
// isn't the AppImage's own (the AppImage attaches to a running installed
// Manager on :9000), but the AppImage's NEXT SERVER always carries
// APPIMAGE/APPDIR in its process env — so this route answers here and the
// row shows only when APPIMAGE is present. Repo/service installs get
// supported:false and hide the control entirely ("only for the AppImage").
import { NextRequest, NextResponse } from 'next/server';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const runtime = 'nodejs';

const ENTRY_NAME = 'llm-manager.desktop';

function appImagePath(): string {
  const p = process.env.APPIMAGE;
  return p && fs.existsSync(p) ? p : '';
}

function autostartFile(): string {
  return path.join(os.homedir(), '.config', 'autostart', ENTRY_NAME);
}

function menuFile(): string {
  return path.join(os.homedir(), '.local', 'share', 'applications', ENTRY_NAME);
}

// Same entry do_autostart() in AppRun writes (plus an explicit
// enabled flag so DEs that soft-disable can be revived by the toggle).
function desktopEntry(appImage: string): string {
  const dataHome = process.env.LLM_MANAGER_CONFIG_DIR
    ? path.dirname(process.env.LLM_MANAGER_CONFIG_DIR)
    : path.join(os.homedir(), '.local', 'share', 'llm-manager');
  return [
    '[Desktop Entry]',
    'Type=Application',
    'Name=LLM Manager',
    'Comment=Local LLM model manager',
    `Exec="${appImage}"`,
    `Icon=${dataHome}/app/assets/favicon.svg`,
    'Terminal=false',
    'Categories=Utility;',
    'X-GNOME-Autostart-enabled=true',
    '',
  ].join('\n');
}

function readEnabled(): boolean {
  try {
    const txt = fs.readFileSync(autostartFile(), 'utf8');
    return !/X-GNOME-Autostart-enabled\s*=\s*false/i.test(txt);
  } catch {
    return false;
  }
}

const NOT_APPIMAGE =
  'Autostart is AppImage-only — a service install starts at boot via systemctl --user enable instead.';

// Who may touch this? The Flask security gate cannot see routes the Next server
// answers itself, so this route asks the gate through its probe endpoint
// (/api/authorize), forwarding the headers the browser sent: the stored pairing
// token and the proxy's real-client stamp. Until now any device that could reach
// the dashboard port read the AppImage path and flipped the owner's login
// autostart with no credential at all — the row is hidden in the UI, but the
// route answered. Failing closed when the backend is unreachable is deliberate:
// an auth check that errors must not turn into a pass.
function gateHeaders(req: NextRequest): Record<string, string> {
  const headers: Record<string, string> = { 'X-Manager-Proxy': '1' };
  const tk = req.headers.get('x-manager-token');
  if (tk) headers['X-Manager-Token'] = tk;
  const remote = req.headers.get('x-manager-remote');
  if (remote) headers['X-Manager-Remote'] = remote;
  return headers;
}

function backendBase(): string {
  return process.env.API_URL
    || process.env.NEXT_PUBLIC_API_URL || 'http://localhost:9000';
}

async function refusal(req: NextRequest): Promise<string> {
  try {
    const r = await fetch(`${backendBase()}/api/authorize`,
      { headers: gateHeaders(req), cache: 'no-store' });
    if (r.ok) return '';
    return r.status === 403
      ? 'Sign in first: open the dashboard once as http://<host>:<port>/?token=<password> '
        + 'before changing autostart.'
      : `The Manager refused the sign-in check (HTTP ${r.status}).`;
  } catch {
    return 'Cannot reach the Manager backend, so autostart cannot be checked or changed.';
  }
}

// The OTHER half of autostart: does the Manager answer its own dashboard ports
// after a reboot (systemd user units on Linux, the two scheduled tasks on
// Windows)? That belongs to the Flask backend, which is the only side that
// knows the service manager — and, for an AppImage install that has no units at
// all, can install them (`install-service enable-only`) so the window becomes
// the service instead of promising a boot start nothing performs. This route
// only relays: one browser-facing path, and the caller travels with the same
// token and real-client stamp, so the gate judges the same identity here as it
// would if the browser had reached the backend directly.
async function relayServiceAutostart(req: NextRequest, body?: unknown) {
  const init: RequestInit = {
    headers: body === undefined ? gateHeaders(req)
      : { ...gateHeaders(req), 'Content-Type': 'application/json' },
    cache: 'no-store',
  };
  if (body !== undefined) {
    init.method = 'POST';
    init.body = JSON.stringify(body);
  }
  try {
    return await (await fetch(`${backendBase()}/api/autostart`, init)).json();
  } catch {
    return { success: false, message:
      'Cannot reach the Manager backend, so start-at-boot cannot be read or changed.' };
  }
}

export async function GET(req: NextRequest) {
  const denied = await refusal(req);
  if (denied) {
    return NextResponse.json(
      { success: false, supported: false, enabled: false, appimage: '', path: '',
        service: null, message: denied },
      { status: 403 });
  }
  const app = appImagePath();
  // 'window' = the XDG login entry (AppImage only). 'service' = start-at-boot,
  // which works on every install type and is answered by the backend.
  const service = await relayServiceAutostart(req);
  return NextResponse.json({
    success: true,
    supported: !!app,
    enabled: !!app && readEnabled(),
    appimage: app,
    path: autostartFile(),
    service: service?.success ? service : null,
    message: app ? '' : NOT_APPIMAGE,
  });
}

export async function POST(req: NextRequest) {
  const denied = await refusal(req);
  if (denied) {
    return NextResponse.json({ success: false, message: denied }, { status: 403 });
  }
  const app = appImagePath();
  let want = false;
  let target = 'window';
  try {
    const body = (await req.json()) || {};
    want = !!body.enabled;
    if (body.target === 'service') target = 'service';
  } catch {
    /* body-less POST counts as "off" only if we were brave; refuse instead */
    return NextResponse.json({ success: false, message: 'Expected JSON body {enabled}.' }, { status: 400 });
  }
  if (target === 'service') {
    const r = await relayServiceAutostart(req, { enabled: want });
    return NextResponse.json(r, { status: r?.success ? 200 : 409 });
  }
  if (!app) {
    return NextResponse.json({ success: false, message: NOT_APPIMAGE }, { status: 400 });
  }
  try {
    if (want) {
      // Mirror do_autostart(): refresh the app-menu entry AND (re)write
      // the autostart copy, always pointing at the CURRENT AppImage path.
      fs.mkdirSync(path.dirname(menuFile()), { recursive: true });
      fs.mkdirSync(path.dirname(autostartFile()), { recursive: true });
      const entry = desktopEntry(app);
      fs.writeFileSync(menuFile(), entry);
      fs.writeFileSync(autostartFile(), entry);
      return NextResponse.json({
        success: true, enabled: true, appimage: app, path: autostartFile(),
        message: `Autostart on — the Manager opens at login from ${app}.`,
      });
    }
    // Turning off removes ONLY the login entry; the app-menu shortcut stays.
    try {
      fs.unlinkSync(autostartFile());
    } catch (e: unknown) {
      if ((e as NodeJS.ErrnoException).code !== 'ENOENT') throw e;
    }
    return NextResponse.json({
      success: true, enabled: false, appimage: app, path: autostartFile(),
      message: 'Autostart off — the login entry was removed; the app-menu entry stays.',
    });
  } catch (err) {
    return NextResponse.json({
      success: false,
      message: `Autostart change failed: ${(err as Error).message}`,
    }, { status: 500 });
  }
}
