'use client';

// The header's top-right corner holds five popouts (update-all, theme x2,
// language, updater dialog, models menu) plus the toast stack. They each keep
// their own open state and can absolutely be open at the same time (keyboard
// Tab+Enter, a second dialog auto-opening on progress, a dropdown toggled
// while another lingers) — and then they visually pile up on each other.
// One tiny broadcast protocol: whoever opens announces itself, everyone else
// closes. The last popout touched owns the corner.
export const MENU_OPEN_EVENT = 'mgr:menu-open';

// Optional channel: popouts embedded inside another dialog (e.g. the theme
// picker inside the Settings dialog) coordinate on their own channel so the
// parent dialog and child popouts can be open at once, while still never
// stacking sibling popouts on each other.
function evtName(channel?: string) {
  return channel && channel !== 'default' ? `${MENU_OPEN_EVENT}:${channel}` : MENU_OPEN_EVENT;
}

export function announceMenuOpen(id: string, channel?: string) {
  window.dispatchEvent(new CustomEvent(evtName(channel), { detail: id }));
}

// Closes this popout whenever a DIFFERENT one announces itself. Returns the
// unsubscribe fn for useEffect cleanup.
export function onCloseOtherMenus(self: string, close: () => void, channel?: string) {
  const onOpen = (e: Event) => {
    if ((e as CustomEvent).detail !== self) close();
  };
  const name = evtName(channel);
  window.addEventListener(name, onOpen);
  return () => window.removeEventListener(name, onOpen);
}
