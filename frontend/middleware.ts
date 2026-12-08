import { NextRequest, NextResponse } from 'next/server';

// Stamp every /api request that passes through this dashboard proxy so the
// Flask backend can tell "traffic via the dashboard" from "direct call".
// The backend refuses non-local /api access unless MANAGER_TOKEN is set,
// and when it is set, proxied traffic must carry the browser's
// X-Manager-Token (seeded once via http://<host>:3000/?token=<token>).
export function middleware(request: NextRequest) {
  const headers = new Headers(request.headers);
  headers.set('X-Manager-Proxy', '1');
  return NextResponse.next({ request: { headers } });
}

export const config = {
  matcher: '/api/:path*',
};
