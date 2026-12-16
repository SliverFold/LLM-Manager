// "Open UI" routing. In a browser these buttons open a new tab as always.
// Inside the AppImage's native window (pywebview), the GUI exposes a js_api
// bridge (window.pywebview.api.open_webui) that opens the URL as a TAB at
// the top of the app window (Qt views, not iframes — Hermes webapp sends
// frame-ancestors 'none'). pywebview injects
// the api asynchronously; anything clicked before 'pywebviewready' just gets
// the browser fallback, which pywebview also turns into a window.
type PyBridge = {
  open_webui?: (url: string, title?: string) => Promise<unknown> | unknown;
  open_external?: (url: string) => Promise<unknown> | unknown;
};
declare global {
  interface Window {
    pywebview?: { api?: PyBridge };
  }
}

export function isInApp(): boolean {
  return typeof window !== 'undefined' && !!window.pywebview?.api?.open_webui;
}

// Theme follow-through: the dashboard's dark/light choice is carried into the
// opened UI (0.5.431). Webapp launch links smuggle the final URL's query in a
// fragment param (`...launch#ticket=X&query=%3Fprofile%3D...` -> decoded and
// appended as `?profile=...`), and the WebUI honors a `theme` query param
// (verified: it persists to its own theme store). Plain service URLs (e.g.
// ComfyUI) take `?theme=dark` directly; unknown params are inert.
// Per-frontend override (0.5.455, Settings -> Appearance): the Appearance
// picker stores `lm-fe-tone-<feId>` = 'dark' | 'light' in localStorage; when
// present it wins over following the Manager's own tone.
export const FE_TONE_PREFIX = 'lm-fe-tone-';
export function feTone(feId?: string): 'dark' | 'light' {
  const follow = () =>
    document.documentElement.classList.contains('dark') ? 'dark' : 'light';
  if (typeof document === 'undefined' || !feId) return follow();
  try {
    const v = localStorage.getItem(FE_TONE_PREFIX + feId);
    if (v === 'dark' || v === 'light') return v;
  } catch { /* ignore */ }
  return follow();
}

export function themedUrl(url: string, feId?: string): string {
  if (typeof document === 'undefined') return url;
  const theme = feTone(feId);
  if (url.includes('query=%3F')) {
    return url.replace('query=%3F', `query=%3Ftheme%3D${theme}%26`);
  }
  if (url.includes('/webapp/launch#')) {
    return `${url}&query=%3Ftheme%3D${theme}`;
  }
  return `${url}${url.includes('?') ? '&' : '?'}theme=${theme}`;
}

export function openWebUI(url: string, title = '', feId?: string): void {
  const themed = themedUrl(url, feId);
  if (isInApp()) {
    void window.pywebview!.api!.open_webui!(themed, title);
    return;
  }
  window.open(themed, '_blank', 'noopener');
}

// Always-external navigation (brand click -> GitHub repo). In the AppImage
// the GUI opens it in the SYSTEM browser via the bridge; in a real browser
// it is just a new tab. (0.5.524 also routes target=_blank away from stray
// in-app windows, but bridge-first keeps intent explicit.)
export function openExternal(url: string): void {
  if (isInApp() && window.pywebview?.api?.open_external) {
    void window.pywebview.api.open_external(url);
    return;
  }
  window.open(url, '_blank', 'noopener');
}
