'use client';

// The header's top-right corner holds five popouts (update-all, theme x2,
// language, updater dialog, models menu) plus the toast stack. They each keep
// their own open state and can absolutely be open at the same time (keyboard
// Tab+Enter, a second dialog auto-opening on progress, a dropdown toggled
// while another lingers) — and then they visually pile up on each other.
// One tiny broadcast protocol: whoever opens announces itself, everyone else
// closes. The last popout touched owns the corner.
export const MENU_OPEN_EVENT = 'mgr:menu-open';

export function announceMenuOpen(id: string) {
  window.dispatchEvent(new CustomEvent(MENU_OPEN_EVENT, { detail: id }));
}

// Closes this popout whenever a DIFFERENT one announces itself. Returns the
// unsubscribe fn for useEffect cleanup.
export function onCloseOtherMenus(self: string, close: () => void) {
  const onOpen = (e: Event) => {
    if ((e as CustomEvent).detail !== self) close();
  };
  window.addEventListener(MENU_OPEN_EVENT, onOpen);
  return () => window.removeEventListener(MENU_OPEN_EVENT, onOpen);
}
