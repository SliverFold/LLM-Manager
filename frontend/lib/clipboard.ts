// Clipboard helper — one path for every "Copy" button.
// navigator.clipboard.writeText works in real browsers on a secure context,
// but QtWebEngine (the AppImage window) denies clipboard-write: the promise
// rejects and nothing lands in the clipboard. Its older execCommand('copy')
// path DOES work there, so try the modern API first and fall back.
// Returns true only when the text verifiably went through the copy command.
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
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
