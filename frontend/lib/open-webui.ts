// "Open UI" routing. In a browser these buttons open a new tab as always.
// Inside the AppImage's native window (pywebview), the GUI exposes a js_api
// bridge (window.pywebview.api.open_webui) that shows the URL as an extra
// window of the app itself — no external browser involved. pywebview injects
// the api asynchronously; anything clicked before 'pywebviewready' just gets
// the browser fallback, which pywebview also turns into a window.
type PyBridge = {
  open_webui?: (url: string, title?: string) => Promise<unknown> | unknown;
};
declare global {
  interface Window {
    pywebview?: { api?: PyBridge };
  }
}

export function isInApp(): boolean {
  return typeof window !== 'undefined' && !!window.pywebview?.api?.open_webui;
}

export function openWebUI(url: string, title = ''): void {
  if (isInApp()) {
    void window.pywebview!.api!.open_webui!(url, title);
    return;
  }
  window.open(url, '_blank', 'noopener');
}
