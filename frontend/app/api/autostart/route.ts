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

export async function GET() {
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
