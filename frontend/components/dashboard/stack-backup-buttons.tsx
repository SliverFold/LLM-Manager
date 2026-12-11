'use client';

// Combined Backup & Restore control, mounted in the dashboard header next to
// Update All. One button opens a dialog that does both jobs:
//   - Create backup: downloads a fresh tar.gz snapshot (config + generated
//     service scripts + VERSION) so the user keeps an off-machine copy.
//   - Restore: lists the snapshots saved on disk (config/backups/, incl. the
//     daily auto ones) and re-applies one, or takes an uploaded .tar.gz from
//     another machine.
// The backend snapshots the current state as a 'pre-restore' guard before
// extracting and restarts itself, so the flow reuses the same
// wait-for-backend-then-reload pattern as the updater's rollback.
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { DatabaseBackup, Download, Loader2, Undo2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

interface Snapshot { name: string; size: number; created: number; }

// stack-20261208T213130-pre-update.tar.gz -> '2026-12-08 21:31 · pre-update'
function prettySnapshot(name: string): string {
  const m = name.match(/^stack-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})-(.+)\.tar\.gz$/);
  if (!m) return name;
  return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]} · ${m[7]}`;
}

export function StackBackupButtons({ menuChannel }: { menuChannel?: string } = {}) {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const [backingUp, setBackingUp] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const fileRef = useRef<HTMLInputElement>(null);

  const loadSnapshots = async () => {
    try {
      const res = await fetch(getApiUrl('/api/backups'));
      const data = await res.json();
      setSnapshots(data.backups || []);
    } catch {
      setSnapshots([]);
    }
  };

  // Only one top-right popout at a time; opening this closes the others.
  useEffect(() => {
    if (open) {
      announceMenuOpen('backup-dialog', menuChannel); if (!menuChannel) announceMenuOpen('backup-dialog', 'settings');
      loadSnapshots();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
  useEffect(() => onCloseOtherMenus('backup-dialog', () => setOpen(false), menuChannel), [menuChannel]);

  // Fetch as a blob so success/failure can be toasted, then a throwaway <a>
  // saves it under the server-provided filename.
  const backupStack = async () => {
    if (backingUp) return;
    setBackingUp(true);
    try {
      const res = await fetch(getApiUrl('/api/backup'));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = (res.headers.get('content-disposition') || '')
        .match(/filename="?([^";]+)"?/)?.[1] || 'stack-backup.tar.gz';
      a.click();
      URL.revokeObjectURL(url);
      toast.success(t('page.backupSaved'));
      loadSnapshots();
    } catch (e) {
      toast.error(t('page.backupFailed'));
    } finally {
      setBackingUp(false);
    }
  };

  const getBootTime = async (): Promise<number | undefined> => {
    try {
      const res = await fetch(getApiUrl('/api/system'), { signal: AbortSignal.timeout(2000) });
      if (res.ok) return (await res.json()).boot_time;
    } catch {
      // backend down
    }
    return undefined;
  };

  // The backend restarts itself after a restore (services.json is read only at
  // import) — decide by "backend came back", not by this POST's outcome, then
  // reload so the UI shows the restored state.
  const finishRestore = async (prevBoot?: number) => {
    // The backend restarts ~1s after responding — the OLD process keeps
    // answering in that window, so 'any 200' can reload us right before it
    // dies. Wait for a process with a NEW boot_time instead.
    const start = Date.now();
    while (Date.now() - start < 30000) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const res = await fetch(getApiUrl('/api/system'), { signal: AbortSignal.timeout(2000) });
        if (res.ok) {
          const d = await res.json().catch(() => ({}));
          if (d.boot_time === undefined || prevBoot === undefined || d.boot_time !== prevBoot) break;
        }
      } catch {
        // backend still down
      }
    }
    setRestoring(false);
    setOpen(false);
    window.location.reload();
  };

  const restoreSnapshot = async (name: string) => {
    if (restoring) return;
    if (!window.confirm(t('page.restoreConfirm', { name: prettySnapshot(name) }))) return;
    const prevBoot = await getBootTime();
    setRestoring(true);
    try {
      const res = await fetch(getApiUrl('/api/backup/restore'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.success === false) {
        toast.error(data.message || t('page.backupFailed'));
        setRestoring(false);
        return;
      }
    } catch {
      // the self-restart may race the reply — the wait loop decides
    }
    await finishRestore(prevBoot);
  };

  const onRestoreFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file || restoring) return;
    if (!window.confirm(t('page.restoreConfirm', { name: file.name }))) return;
    const prevBoot = await getBootTime();
    setRestoring(true);
    try {
      const fd = new FormData();
      fd.append('file', file);
      const res = await fetch(getApiUrl('/api/backup/restore'), { method: 'POST', body: fd });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.success === false) {
        toast.error(data.message || t('page.backupFailed'));
        setRestoring(false);
        return;
      }
    } catch {
      // the self-restart may race the reply — the wait loop decides
    }
    await finishRestore(prevBoot);
  };

  const busy = backingUp || restoring;

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={() => setOpen(true)}
        disabled={busy}
        title={t('page.backupTip')}
        className="h-7 gap-1 px-2 text-[11px]"
      >
        {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <DatabaseBackup className="h-3 w-3" />}
        {/* Label collapses below xl like the other header controls. */}
        <span className="hidden xl:inline">{t('page.backup')}</span>
      </Button>
      <Dialog open={open} onOpenChange={v => !restoring && setOpen(v)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-sm">
              <DatabaseBackup className="h-4 w-4" />
              {t('page.backupTitle')}
            </DialogTitle>
          </DialogHeader>
          <p className="text-xs text-muted-foreground">{t('page.backupTip')}</p>
          <Button
            size="sm"
            variant="outline"
            onClick={backupStack}
            disabled={busy}
            className="h-8 w-full justify-center gap-2 text-xs"
          >
            {backingUp ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
            {t('page.backupNow')}
          </Button>
          <div className="mt-1">
            <div className="mb-1 text-xs font-medium">{t('page.savedSnapshots')}</div>
            {snapshots.length === 0 && (
              <div className="text-xs text-muted-foreground">{t('page.noSnapshots')}</div>
            )}
            <div className="max-h-52 space-y-1 overflow-y-auto">
              {snapshots.map(s => (
                <div key={s.name} className="flex items-center justify-between gap-2 rounded-md border px-2 py-1">
                  <span className="min-w-0 flex-1 truncate text-[11px]">
                    {prettySnapshot(s.name)}
                    <span className="ml-1 text-muted-foreground">
                      ({(s.size / 1024).toFixed(1)} KB)
                    </span>
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => restoreSnapshot(s.name)}
                    disabled={busy}
                    className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                  >
                    <Undo2 className="h-3 w-3" />
                    {t('page.restore')}
                  </Button>
                </div>
              ))}
            </div>
          </div>
          <button
            type="button"
            onClick={() => fileRef.current?.click()}
            disabled={busy}
            className="mt-1 self-start text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground disabled:opacity-50"
          >
            {t('page.restoreFromFile')}
          </button>
          <input
            ref={fileRef}
            type="file"
            accept=".tar.gz,.gz,application/gzip"
            className="hidden"
            onChange={onRestoreFile}
          />
        </DialogContent>
      </Dialog>
    </>
  );
}
