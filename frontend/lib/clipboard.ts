// Clipboard helper — one path for every "Copy" button.
// Inside the AppImage window (QtWebEngine) BOTH page-side clipboard APIs are
// dead: navigator.clipboard.writeText rejects (NotAllowedError) or hangs
// forever, and document.execCommand('copy') returns false. Verified
// end-to-end against the shipped engine. The window therefore exposes a
// native bridge (gui.py js_api -> QApplication.clipboard), which we prefer
// when running inside it. Real browsers use the modern API, with a timeout
// race so a hung writeText can never wedge the button, and the legacy copy
// command as a last resort.
// Returns true only when a path verifiably reported success.

type PywebviewApi = { copy_text?: (text: string) => unknown };

export async function copyText(text: string): Promise<boolean> {
  const api: PywebviewApi | undefined =
    (window as unknown as { pywebview?: { api?: PywebviewApi } }).pywebview?.api;
  if (api && typeof api.copy_text === 'function') {
    try {
      await api.copy_text(text);
      return true;
    } catch {
      // bridge failed — fall through to the web paths
    }
  }
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await Promise.race([
        navigator.clipboard.writeText(text),
        new Promise<never>((_, reject) =>
          setTimeout(() => reject(new Error('clipboard-timeout')), 800)),
      ]);
      return true;
    }
  } catch {
    // rejected, denied or hung — fall through to the legacy path
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}
