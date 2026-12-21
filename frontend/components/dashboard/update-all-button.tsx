'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { DownloadCloud, Loader2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

// Update All (header button, left of the style pickers): one click updates
// every INSTALLED tool — each through its own card's Update path, one at a
// time — and the dialog keeps a live per-tool summary with the outcome
// (updated / up to date / failed / skipped; the backend's 'done' — the script
//  ran with no change marker — also reads as up to date). The sweep runs in
// the backend, so closing the dialog or reloading the page never stops it;
// the button re-attaches to the running sweep on mount.
export function UpdateAllButton() {
  const { t } = useLang();

  interface UaResult { kind: string; name: string; status: string; note?: string }
  interface UaState {
    success: boolean;
    status: 'idle' | 'running' | 'done' | 'cancelled';
    current?: string | null;
    current_name?: string | null;
    results: UaResult[];
  }
  const [state, setState] = useState<UaState | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  // Only one top-right popout at a time (this dialog also auto-opens on
  // progress events, which could otherwise land on top of the updater dialog).
  useEffect(() => { if (open) { announceMenuOpen('update-all-dialog'); announceMenuOpen('update-all-dialog', 'settings'); } }, [open]);
  useEffect(() => onCloseOtherMenus('update-all-dialog', () => setOpen(false)), []);

  const fetchState = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/installer/update-all'));
      const data: UaState = await res.json();
      if (data.success) setState(data);
      return data;
    } catch {
      return null;
    }
  }, []);

  // Re-attach to a sweep that survives page reloads.
  useEffect(() => { void fetchState(); }, [fetchState]);

  // Poll while the sweep runs or the dialog is open.
  const running = state?.status === 'running';
  useEffect(() => {
    if (!running && !open) return;
    const id = setInterval(() => { void fetchState(); }, 3000);
    return () => clearInterval(id);
  }, [running, open, fetchState]);

  const start = async () => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/update-all'), { method: 'POST' });
      if (res.status === 409) {
        // Already sweeping — just watch it.
        setOpen(true);
        void fetchState();
      } else {
        const data: { success: boolean; message?: string } = await res.json();
        if (data.success) {
          setOpen(true);
          toast.success(t('page.uaStarted'));
          void fetchState();
        } else {
          toast.error(data.message || t('page.uaStartFailed', { msg: '?' }));
        }
      }
    } catch (e: any) {
      toast.error(t('page.uaStartFailed', { msg: e?.message || String(e) }));
    } finally {
      setBusy(false);
    }
  };

  const stop = async () => {
    try {
      await fetch(getApiUrl('/api/installer/update-all/cancel'), { method: 'POST' });
      void fetchState();
    } catch {
      /* the next poll re-syncs either way */
    }
  };

  const results = state?.results || [];
  const updatedCount = results.filter((r) => r.status === 'updated').length;
  /* 'done' is the backend's "the update ran, but the script printed no change
     marker" — in practice the tool was current, or its updater re-fetched the
     version it already had. It used to show as 'Reinstalled', which both scared
     users and described something Update All tries not to do, so it reads as up
     to date, the same as an explicit 'current'. */
  const statusLabel = (s: string) =>
    s === 'updated' ? t('page.uaUpdated')
    : (s === 'current' || s === 'done') ? t('page.uaCurrent')
    : s === 'failed' ? t('page.uaFailed')
    : s === 'skipped' ? t('page.uaSkipped')
    : t('page.uaDone');

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={start}
        disabled={busy}
        title={running ? t('page.uaRunningTip') : t('page.updateAllTip')}
        className="h-6 gap-1 px-1.5 text-[10px]"
      >
        {running ? <Loader2 className="h-3 w-3 animate-spin" /> : <DownloadCloud className="h-3 w-3" />}
        {/* Label collapses below xl like the other header controls. */}
        <span className="hidden xl:inline">
          {running ? t('page.updateAllRunning') : t('page.updateAll')}
        </span>
      </Button>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-md bg-background/95 backdrop-blur-xl border-border shadow-2xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-sm">
              {t('page.uaTitle')}
              {(state?.status === 'done' || state?.status === 'cancelled') && (
                <span className="text-xs font-normal text-muted-foreground">
                  {state.status === 'cancelled'
                    ? t('page.uaStopped', { n: results.length })
                    : updatedCount > 0
                      ? t('page.uaSummary', { updated: updatedCount, total: results.length })
                      : t('page.uaAllCurrent')}
                </span>
              )}
            </DialogTitle>
          </DialogHeader>
          {results.length === 0 ? (
            <div className="py-2 text-xs text-muted-foreground">
              {state?.status === 'running'
                ? t('page.uaDetecting')
                : state?.status === 'done'
                  ? t('page.updateAllNothing')
                  : t('page.updateAllTip')}
            </div>
          ) : (
            /* scrollbar-gutter reserves the scrollbar's slot whether or not the
               list overflows. Without it, the gutter appearing narrows the rows
               by a few px, a long install-log note unwraps a line, the list
               fits, the gutter disappears, and the scrollbar flickers in and out
               several times a second right above the badges. The padding keeps
               the badges clear of the gutter itself. */
            <div className="max-h-[50vh] space-y-1.5 overflow-y-auto pr-3 [scrollbar-gutter:stable]">
              {results.map((r) => (
                <div key={r.kind} className="flex items-start justify-between gap-2 border-b border-border/40 pb-1.5 text-xs">
                  <div className="min-w-0">
                    <div className="font-medium">{r.name}</div>
                    {r.note ? <div className="break-all font-mono text-[10px] text-muted-foreground">{r.note}</div> : null}
                  </div>
                  <Badge
                    variant={r.status === 'updated' ? 'default' : r.status === 'failed' ? 'destructive' : 'outline'}
                    className="shrink-0 text-[10px]"
                  >
                    {statusLabel(r.status)}
                  </Badge>
                </div>
              ))}
              {state?.status === 'running' && state.current_name && (
                <div className="flex items-center gap-2 pt-1 text-xs text-muted-foreground">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  {t('page.uaProgress', { name: state.current_name })}
                </div>
              )}
            </div>
          )}
          {state?.status === 'running' && (
            <div className="flex justify-end pt-1">
              <Button size="sm" variant="outline" onClick={stop} className="h-7 text-[11px]">
                {t('page.uaStop')}
              </Button>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
