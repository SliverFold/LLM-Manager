'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { DownloadCloud, Loader2, RefreshCw } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

// Update All (header button, left of the style pickers): one click detects what
// is installed and updates every installed tool AT THE SAME TIME (tools that
// share a venv, the docker daemon or the dpkg lock keep one lane, so the
// parallelism can never corrupt an install).
//
// The list the dialog draws is the backend's CATALOG, not this component's
// memory: the backend keeps it in config/update_all.json, so the card shows
// every tool — installed or not, with its last verdict — the moment it opens,
// after a page reload, or after the AppImage restarts its backend. Closing the
// dialog, reloading, or a backend restart no longer costs the user the summary
// of what already ran. The sweep itself also runs in the backend, so it keeps
// going while the dialog is closed and the button re-attaches on mount.
export function UpdateAllButton() {
  const { t } = useLang();

  interface UaResult { kind: string; name: string; status: string; note?: string }
  interface UaTool {
    kind: string; name: string; installed: boolean; version?: string;
    status: string; note?: string; ts?: string | null;
  }
  interface UaState {
    success: boolean;
    status: 'idle' | 'running' | 'done' | 'cancelled';
    current?: string | null;
    current_name?: string | null;
    running?: [string, string][];
    results: UaResult[];
    tools?: UaTool[];
    scanned_at?: string | null;
    scanning?: boolean;
  }
  const [state, setState] = useState<UaState | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  // Only one top-right popout at a time (this dialog also auto-opens on
  // progress events, which could otherwise land on top of the updater dialog).
  useEffect(() => { if (open) { announceMenuOpen('update-all-dialog'); announceMenuOpen('update-all-dialog', 'settings'); } }, [open]);
  useEffect(() => onCloseOtherMenus('update-all-dialog', () => setOpen(false)), []);

  // A sweep that finishes while the dialog is CLOSED still has to tell the user
  // what it changed — losing that summary was the old card's worst failure.
  // Only a real running -> finished transition toasts, so opening a page that
  // still holds an old 'done' catalog stays quiet.
  const lastStatus = useRef<string | null>(null);
  const noticeFinish = useCallback((data: UaState) => {
    const prev = lastStatus.current;
    lastStatus.current = data.status;
    if (prev !== 'running' || data.status === 'running') return;
    const tools = data.tools || [];
    const names = (list: UaTool[]) => list.map((x) => x.name).join(', ');
    const updated = tools.filter((x) => x.status === 'updated');
    const failed = tools.filter((x) => x.status === 'failed');
    if (data.status === 'cancelled') {
      toast.info(t('page.uaStopped', { n: (data.results || []).length }));
    } else if (failed.length) {
      toast.error(t('page.uaFinishedFailed', { n: failed.length, names: names(failed) }));
    } else if (updated.length) {
      toast.success(t('page.uaFinished', { n: updated.length, names: names(updated) }));
    } else {
      toast.info(t('page.uaAllCurrent'));
    }
  }, [t]);

  const fetchState = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/installer/update-all'));
      const data: UaState = await res.json();
      if (data.success) {
        setState(data);
        noticeFinish(data);
      }
      return data;
    } catch {
      return null;
    }
  }, [noticeFinish]);

  // Re-attach to a sweep (and a catalog) that survive page reloads AND backend
  // restarts — the first GET already carries the last known state.
  useEffect(() => { void fetchState(); }, [fetchState]);

  // Poll while the sweep or a scan is running, or while the dialog is open.
  const running = state?.status === 'running';
  const scanning = !!state?.scanning;
  useEffect(() => {
    if (!running && !scanning && !open) return;
    const id = setInterval(() => { void fetchState(); }, 2000);
    return () => clearInterval(id);
  }, [running, scanning, open, fetchState]);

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

  // Detect what is installed without touching anything. Cheap (the detectors
  // run side by side), so the card offers it as its own control.
  const rescan = async () => {
    setBusy(true);
    try {
      await fetch(getApiUrl('/api/installer/update-all/scan'), { method: 'POST' });
      void fetchState();
    } catch {
      /* the next poll re-syncs either way */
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
  // The catalog is the source of truth when the backend has one; the results
  // list is the fallback for an older backend that has never scanned.
  const rows: UaTool[] = (state?.tools && state.tools.length)
    ? state.tools
    : results.map((r) => ({ kind: r.kind, name: r.name, installed: true, status: r.status, note: r.note }));
  const runningKinds = new Set((state?.running || []).map((r) => r[0]));
  // Tools moving now go to the top, not-installed tools to the bottom, and the
  // rest keep the backend's order so rows do not jump around mid-sweep.
  const ordered = rows
    .map((row, i) => ({ row, i }))
    .sort((a, b) => {
      const rank = (x: UaTool) => runningKinds.has(x.kind) ? 0 : x.installed ? 1 : 2;
      return rank(a.row) - rank(b.row) || a.i - b.i;
    })
    .map((x) => x.row);
  const installedCount = rows.filter((r) => r.installed).length;
  const updatedCount = rows.filter((r) => r.status === 'updated').length;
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
    : s === 'running' ? t('page.uaRunning')
    : s === 'not_installed' ? t('page.uaNotInstalled')
    : s === 'installed' ? t('page.uaInstalled')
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
              <span className="text-xs font-normal text-muted-foreground">
                {running
                  ? t('page.uaProgress', { name: state?.current_name || '' })
                  : state?.status === 'cancelled'
                    ? t('page.uaStopped', { n: results.length })
                    : updatedCount > 0
                      ? t('page.uaSummary', { updated: updatedCount, total: installedCount })
                      : installedCount > 0
                        ? t('page.uaAllCurrent')
                        : t('page.updateAllNothing')}
              </span>
            </DialogTitle>
          </DialogHeader>
          {ordered.length === 0 ? (
            <div className="py-2 text-xs text-muted-foreground">
              {running || scanning ? t('page.uaDetecting') : t('page.updateAllTip')}
            </div>
          ) : (
            /* scrollbar-gutter reserves the scrollbar's slot whether or not the
               list overflows. Without it, the gutter appearing narrows the rows
               by a few px, a long install-log note unwraps a line, the list
               fits, the gutter disappears, and the scrollbar flickers in and out
               several times a second right above the badges. The padding keeps
               the badges clear of the gutter itself. */
            <div className="max-h-[50vh] space-y-1.5 overflow-y-auto pr-3 [scrollbar-gutter:stable]">
              {ordered.map((r) => {
                const isRunning = runningKinds.has(r.kind) || r.status === 'running';
                return (
                  <div key={r.kind} className="flex items-start justify-between gap-2 border-b border-border/40 pb-1.5 text-xs">
                    <div className="min-w-0">
                      <div className={r.installed ? 'font-medium' : 'font-medium text-muted-foreground'}>
                        {r.name}
                      </div>
                      {r.note ? <div className="break-all font-mono text-[10px] text-muted-foreground">{r.note}</div> : null}
                      {!r.note && r.installed && r.version ? (
                        <div className="break-all font-mono text-[10px] text-muted-foreground">{r.version}</div>
                      ) : null}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {isRunning ? <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" /> : null}
                      <Badge
                        variant={r.status === 'updated' ? 'default'
                          : r.status === 'failed' ? 'destructive'
                          : r.status === 'not_installed' ? 'outline'
                          : 'outline'}
                        className={`shrink-0 text-[10px] ${r.status === 'not_installed' ? 'opacity-60' : ''}`}
                      >
                        {statusLabel(r.status)}
                      </Badge>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
          <div className="flex items-center justify-between gap-2 pt-1">
            <div className="flex items-center gap-2">
              <Button size="sm" variant="ghost" onClick={rescan} disabled={busy || scanning}
                      className="h-7 gap-1 text-[11px]" title={t('page.uaCheckTip')}>
                {scanning ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
                {scanning ? t('page.uaChecking') : t('page.uaCheck')}
              </Button>
              {/* Where the list came from: the count is from the last scan, not
                  from this sweep, so it does not change when a sweep starts. */}
              <span className="text-[10px] text-muted-foreground">
                {t('page.uaInstalledOf', { installed: installedCount, total: rows.length })}
              </span>
            </div>
            {running ? (
              <Button size="sm" variant="outline" onClick={stop} className="h-7 text-[11px]">
                {t('page.uaStop')}
              </Button>
            ) : (
              <Button size="sm" onClick={start} disabled={busy} className="h-7 text-[11px]">
                {t('page.updateAll')}
              </Button>
            )}
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}
