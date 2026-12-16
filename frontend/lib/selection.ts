// True while the user is mid-text-selection inside any <pre> (the log
// panes). Polling components must skip their next text update in that
// window: React replaces the <pre> children and the browser drops the
// half-finished highlight — which read as "logs can't be copied".
export function selectionInPre(): boolean {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return false;
  const n = sel.anchorNode;
  if (!n) return false;
  const el = n.nodeType === 1 ? (n as Element) : n.parentElement;
  return !!el && !!el.closest('pre');
}
