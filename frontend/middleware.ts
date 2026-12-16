import { NextRequest, NextResponse } from 'next/server';

// Stamp every /api request that passes through this dashboard proxy so the
// Flask backend can tell "traffic via the dashboard" from "direct call".
// The backend refuses non-local /api access unless MANAGER_TOKEN is set,
// and when it is set, proxied traffic must carry the browser's
// X-Manager-Token (seeded once via http://<host>:3000/?token=<token>).
export function middleware(request: NextRequest) {
  const headers = new Headers(request.headers);
  headers.set('X-Manager-Proxy', '1');
  // Stamp the REAL client socket. The gateway wrapper (manager-server.js,
  // installed as standalone server.js by build.sh) overwrites
  // x-manager-remote with the socket peer before Next runs; middleware
  // re-sets it here so a client-supplied value can never pass through.
  // The backend gate treats proxy+loopback-client as the user's own
  // browser on the Manager machine — MANAGER_TOKEN must not lock the
  // local dashboard out. Safe to believe because the backend only reads
  // this stamp when the socket peer is itself loopback (the proxy).
  headers.set('X-Manager-Remote',
    request.headers.get('x-manager-remote') || 'unknown');
  return NextResponse.next({ request: { headers } });
}

export const config = {
  matcher: '/api/:path*',
};
