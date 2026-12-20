// Manager token catcher + sign-in overlay — import once from the dashboard page.
//
// LAN/tailnet access to a Manager whose network password is on: every /api
// call carries the stored token (localStorage 'manager_token'), stamped by a
// patched window.fetch. Pairing: open the dashboard once as
// http://<host>:3000/?token=<password> — the token is caught here, the URL is
// scrubbed, and every later fetch authenticates without a token in the URL.
//
// 0.5.549: when the gate answers 403 (no token stored, or a stale one), the
// dashboard no longer crashes into the generic "page couldn't load" wall —
// an in-page sign-in card appears instead. The password it takes is any
// credential the backend gate accepts: MANAGER_TOKEN, the UI-set network
// password, or the Hermes chat sign-in password (the gate checks all three).

if (typeof window !== 'undefined') {
  // Wall cookie for media tags. fetch() gets the X-Manager-Token header from
  // the patched fetch below, but <img>/<video>/<audio>/<a download> src loads
  // cannot carry headers — on a paired-but-remote browser (phone via Tailscale)
  // the gate 403s them and the media curation grid renders blank boxes. The
  // same token therefore rides a SameSite=Strict cookie the browser attaches
  // to every same-site request; the backend gate accepts it (mgr_wall) for
  // admission but never counts it as a wrong-token guess.
  const setWallCookie = (tok: string) => {
    try {
      document.cookie = `mgr_wall=${encodeURIComponent(tok)}; path=/; SameSite=Strict; max-age=315360000`;
    } catch { /* private mode, etc. */ }
  };

  try {
    const u = new URL(window.location.href);
    const tk = u.searchParams.get('token');
    if (tk) {
      localStorage.setItem('manager_token', tk);
      setWallCookie(tk);
      u.searchParams.delete('token');
      window.history.replaceState(null, '', u.toString());
    }
    // Browsers paired before this release: the token already sits in
    // localStorage — one reload arms the cookie, no re-pairing needed.
    const held = localStorage.getItem('manager_token');
    if (held && !document.cookie.includes('mgr_wall=')) setWallCookie(held);
  } catch { /* private mode, etc. */ }

  const orig = window.fetch.bind(window);

  // --- 403 -> sign-in overlay ----------------------------------------------
  let lastOverlayAt = 0;

  const showSignIn = (force = false) => {
    // one instance; the dashboard's first render fires a burst of parallel
    // 403s — later ones are ignored until a minute passes (a reload loop).
    // If an error boundary wiped an earlier overlay from the DOM, it is
    // rebuilt (global-error.tsx calls this with force=true).
    if (document.getElementById('mgr-signin')) return;
    const now = Date.now();
    if (!force && now - lastOverlayAt < 60_000) return;
    lastOverlayAt = now;

    const el = document.createElement('div');
    el.id = 'mgr-signin';
    el.setAttribute('style', [
      'position:fixed', 'inset:0', 'z-index:2147483000',
      'display:flex', 'align-items:center', 'justify-content:center',
      'background:var(--background,#0b0d12)',
      'color:var(--foreground,#e6e8ee)',
      'font-family:ui-sans-serif,system-ui,sans-serif',
    ].join(';'));
    el.innerHTML = [
      '<form id="mgr-signin-form" style="display:flex;flex-direction:column;gap:10px;',
      'padding:24px;border-radius:12px;border:1px solid var(--border,#2a2f3a);',
      'background:var(--card,#12151c);min-width:280px;max-width:90vw">',
      '<div style="font-weight:600;font-size:16px">Manager</div>',
      '<div style="font-size:13px;opacity:.75;line-height:1.45">',
      'This Manager is password-protected over the network. Enter its network',
      'password, or the Hermes chat sign-in password you created in Settings —',
      'the Manager accepts both.</div>',
      '<input id="mgr-signin-pw" type="password" autocomplete="current-password"',
      'autofocus placeholder="password" style="padding:8px 10px;border-radius:8px;',
      'border:1px solid var(--border,#2a2f3a);background:var(--input,#0d1017);',
      'color:inherit;font-size:14px">',
      '<div id="mgr-signin-msg" style="font-size:13px;color:#f87171;min-height:1em"></div>',
      '<button type="submit" style="padding:8px 12px;border-radius:8px;border:none;',
      'background:var(--primary,#3b82f6);color:var(--primary-foreground,#fff);',
      'font-size:14px;cursor:pointer">Unlock</button>',
      '</form>',
    ].join(' ');
    document.body.appendChild(el);

    const pw = el.querySelector('#mgr-signin-pw') as HTMLInputElement;
    const msg = el.querySelector('#mgr-signin-msg') as HTMLDivElement;
    // 'Desktop dashboards must unlock too' (0.5.602) can put this overlay on
    // the owner's own screen, where the switch that caused it sits behind the
    // overlay itself. Ask the gate-exempt status route (booleans only) and say
    // what to delete on this machine, so the setting can never be a trap.
    orig('/api/auth/status')
      .then(r => r.json())
      .then(d => {
        if (!d || !d.wall_local_browser) return;
        const note = document.createElement('div');
        note.id = 'mgr-signin-note';
        note.setAttribute('style', 'font-size:11px;opacity:.6;line-height:1.45;max-width:38ch');
        note.textContent =
          "This dashboard runs on the Manager's own machine — you turned on " +
          '"Desktop dashboards must unlock too". To undo it without the ' +
          'password: delete the MANAGER_WALL_LOCAL_BROWSER line from ' +
          'config/security.env on this machine and restart the Manager.';
        const form = el.querySelector('#mgr-signin-form');
        if (form) form.appendChild(note);
      })
      .catch(() => { /* status unreachable: the two-password note above stands */ });
    el.querySelector('#mgr-signin-form')!.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const guess = pw.value;
      if (!guess) return;
      msg.textContent = '';
      try {
        // probe a gated endpoint with the candidate as header — the exact
        // check every later request goes through; no new backend endpoint
        const r = await orig('/api/system', {
          headers: { 'X-Manager-Token': guess },
        });
        if (r.status === 401 || r.status === 403) {
          msg.textContent = 'Wrong password.';
          pw.select();
          return;
        }
        if (r.status === 429) {
          msg.textContent = 'Too many attempts — wait a minute, then retry.';
          return;
        }
        localStorage.setItem('manager_token', guess);
        setWallCookie(guess);
        window.location.reload();
      } catch {
        msg.textContent = 'Could not reach the Manager.';
      }
    });
    setTimeout(() => { try { pw.focus(); } catch { /* ignore */ } }, 50);
  };

  if (!(window as unknown as { __mgrFetchPatched?: boolean }).__mgrFetchPatched) {
    (window as unknown as { __mgrFetchPatched?: boolean }).__mgrFetchPatched = true;
    // Witness an actual auth wall so global-error.tsx can tell a gated Manager
    // from an unrelated crash (see note there).
    const note403 = () => {
      (window as unknown as { __mgrSaw403?: boolean }).__mgrSaw403 = true;
      showSignIn();
    };
    window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
      let url = '';
      try {
        url = typeof input === 'string' ? input
          : input instanceof URL ? input.toString() : (input as Request)?.url ?? '';
      } catch { /* ignore */ }
      const tok = localStorage.getItem('manager_token');
      if (url.includes('/api/')) {
        try {
          if (tok) {
            const req = init instanceof Request ? init : { ...(init || {}) };
            const base = (input as Request)?.headers
              ?? (req as RequestInit).headers
              ?? {};
            const h = new Headers(base as HeadersInit);
            h.set('X-Manager-Token', tok);
            (req as RequestInit).headers = h;
            return orig(input as RequestInfo, req as RequestInit)
              .then((r) => { if (r.status === 403) note403(); return r; });
          }
        } catch { /* never break the caller over the token */ }
        // unpaired (or header stamping failed): still watch for the gate
        return orig(input as RequestInfo, init as RequestInit)
          .then((r) => { if (r.status === 403) note403(); return r; });
      }
      return orig(input as RequestInfo, init as RequestInit);
    };
  }

  // bridge for global-error.tsx (module scope can't reach inside the
  // typeof-window guard's closure)
  (window as unknown as { __mgrEnsureSignIn?: (f?: boolean) => void })
    .__mgrEnsureSignIn = showSignIn;
}

export const ensureSignInOverlay = (force = false) => {
  if (typeof window === 'undefined') return;
  (window as unknown as { __mgrEnsureSignIn?: (f?: boolean) => void })
    .__mgrEnsureSignIn?.(force);
};
