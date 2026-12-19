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
async function refusal(req: NextRequest): Promise<string> {
  const base = process.env.API_URL
    || process.env.NEXT_PUBLIC_API_URL || 'http://localhost:9000';
  const headers: Record<string, string> = { 'X-Manager-Proxy': '1' };
  const tk = req.headers.get('x-manager-token');
  if (tk) headers['X-Manager-Token'] = tk;
  const remote = req.headers.get('x-manager-remote');
  if (remote) headers['X-Manager-Remote'] = remote;
  try {
    const r = await fetch(`${base}/api/authorize`, { headers, cache: 'no-store' });
    if (r.ok) return '';
    return r.status === 403
      ? 'Sign in first: open the dashboard once as http://<host>:<port>/?token=<password> '
        + 'before changing autostart.'
      : `The Manager refused the sign-in check (HTTP ${r.status}).`;
  } catch {
    return 'Cannot reach the Manager backend, so autostart cannot be checked or changed.';
  }
}

export async function GET(req: NextRequest) {
  const denied = await refusal(req);
  if (denied) {
    return NextResponse.json(
      { success: false, supported: false, enabled: false, appimage: '', path: '', message: denied },
      { status: 403 });
  }
  const app = appImagePath();
  return NextResponse.json({
    success: true,
    supported: !!app,
    enabled: !!app && readEnabled(),
    appimage: app,
    path: autostartFile(),
    message: app ? '' : NOT_APPIMAGE,
  });
}

export async function POST(req: NextRequest) {
  const denied = await refusal(req);
  if (denied) {
    return NextResponse.json({ success: false, message: denied }, { status: 403 });
  }
  const app = appImagePath();
  if (!app) {
    return NextResponse.json({ success: false, message: NOT_APPIMAGE }, { status: 400 });
  }
  let want = false;
  try {
    want = !!(await req.json())?.enabled;
  } catch {
    /* body-less POST counts as "off" only if we were brave; refuse instead */
    return NextResponse.json({ success: false, message: 'Expected JSON body {enabled}.' }, { status: 400 });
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
