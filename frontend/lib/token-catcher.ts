// Manager token catcher — import once from the dashboard page.
//
// LAN access to a Manager that has MANAGER_TOKEN set: open the dashboard
// once as http://<host>:3000/?token=<token>. The token is kept in
// localStorage and stamped on every /api fetch afterwards, so normal use
// (and the proxy's X-Manager-Proxy stamp on the backend side) authenticates
// without ever putting the token in a URL again.

if (typeof window !== 'undefined') {
  try {
    const u = new URL(window.location.href);
    const tk = u.searchParams.get('token');
    if (tk) {
      localStorage.setItem('manager_token', tk);
      u.searchParams.delete('token');
      window.history.replaceState(null, '', u.toString());
    }
    const tok = localStorage.getItem('manager_token');
    if (tok && !(window as unknown as { __mgrFetchPatched?: boolean }).__mgrFetchPatched) {
      (window as unknown as { __mgrFetchPatched?: boolean }).__mgrFetchPatched = true;
      const orig = window.fetch.bind(window);
      window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
        try {
          const url = typeof input === 'string' ? input
            : input instanceof URL ? input.toString() : (input as Request)?.url ?? '';
          if (url.includes('/api/')) {
            const req = init instanceof Request ? init : { ...(init || {}) };
            const base = (input as Request)?.headers
              ?? (req as RequestInit).headers
              ?? {};
            const h = new Headers(base as HeadersInit);
            h.set('X-Manager-Token', tok);
            (req as RequestInit).headers = h;
            return orig(input as RequestInfo, req as RequestInit);
          }
        } catch { /* never break the caller over the token */ }
        return orig(input as RequestInfo, init as RequestInit);
      };
    }
  } catch { /* private mode, etc. */ }
}

export {};
