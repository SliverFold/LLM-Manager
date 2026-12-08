'use client';

// Whole-stack backup / restore, mounted in the dashboard header right next to
// Update All (user moved it out of the sidebar). Backup downloads a fresh
// tar.gz snapshot (config + generated service scripts + VERSION); Restore picks
// one and re-applies it. The backend snapshots the current state as a
// 'pre-restore' guard before extracting and restarts itself, so the flow reuses
// the same wait-for-backend pattern as the sidebar's Restart Manager.
import { useRef, useState } from 'react';
import { toast } from 'sonner';
import { Download, Upload, Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';

export function StackBackupButtons() {
  const { t } = useLang();
  const [backingUp, setBackingUp] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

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
    } catch (e) {
      toast.error(t('page.backupFailed'));
    } finally {
      setBackingUp(false);
    }
  };

  const onRestoreFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file || restoring) return;
    if (!window.confirm(t('page.restoreConfirm'))) return;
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
    } catch (err) {
      // the self-restart may race the reply — fall through to the wait loop,
      // which decides by backend-comes-back, not by this POST's outcome.
    }
    const start = Date.now();
    while (Date.now() - start < 30000) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const res = await fetch(getApiUrl('/api/system'));
        if (res.ok) break;
      } catch (err) {
        // backend still down
      }
    }
    setRestoring(false);
  };

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={backupStack}
        disabled={backingUp || restoring}
        title={t('page.backupTip')}
        className="h-7 gap-1 px-2 text-[11px]"
      >
        {backingUp ? <Download className="h-3 w-3 animate-pulse" /> : <Download className="h-3 w-3" />}
        {/* Label collapses below xl like the other header controls. */}
        <span className="hidden xl:inline">{t('page.backup')}</span>
      </Button>
      <Button
        size="sm"
        variant="outline"
        onClick={() => fileRef.current?.click()}
        disabled={restoring}
        title={t('page.restoreTip')}
        className="h-7 gap-1 px-2 text-[11px]"
      >
        {restoring ? <Loader2 className="h-3 w-3 animate-spin" /> : <Upload className="h-3 w-3" />}
        <span className="hidden xl:inline">{t('page.restore')}</span>
      </Button>
      <input
        ref={fileRef}
        type="file"
        accept=".tar.gz,.gz,application/gzip"
        className="hidden"
        onChange={onRestoreFile}
      />
    </>
  );
}
