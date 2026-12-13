'use client';

// Header bell: alerts history + webhook settings + per-service watchdog policy.
// Backend counterparts: /api/alerts (GET/POST), /api/watchdog (GET),
// /api/service/<key>/settings (POST restart_on_crash). The watchdog thread
// itself lives in app.py; this dialog only reads its state and flips knobs.
// Badge = alerts raised since the dialog was last opened (localStorage).
import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';
import { Bell, BellRing, Check, Eraser, Loader2, Send } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

interface AlertItem { ts: number; title: string; body: string; }
interface WdState {
  restart_on_crash: boolean; restarts: number; gaveup: boolean;
  last_cause?: string; status?: string;
}
interface WdView { max?: number; [k: string]: unknown; }

const SEEN_KEY = 'llm-mgr-alerts-lastseen';

function ago(ts: number): string {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 5400) return `${Math.round(s / 60)}m`;
  if (s < 172800) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

export function AlertsButton() {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const [history, setHistory] = useState<AlertItem[]>([]);
  const [max, setMax] = useState(0);
  const [enabled, setEnabled] = useState(false);
  const [url, setUrl] = useState('');
  const [disk, setDisk] = useState(10);
  const [logErr, setLogErr] = useState(true);
  const [wd, setWd] = useState<Record<string, WdState>>({});
  const [names, setNames] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [unseen, setUnseen] = useState(0);

  const load = useCallback(async () => {
    try {
      const [a, w, s] = await Promise.all([
        fetch(getApiUrl('/api/alerts')).then(r => r.json()),
        fetch(getApiUrl('/api/watchdog')).then(r => r.json()),
        fetch(getApiUrl('/api/services')).then(r => r.json()),
      ]);
      const hist: AlertItem[] = a.history || [];
      setHistory(hist);
      setEnabled(!!a.config?.enabled);
      setUrl(a.config?.webhook_url || '');
      setDisk(a.config?.disk_min_gb ?? 10);
      setLogErr(a.config?.log_errors !== false);
      const services: Record<string, WdState> = {};
      for (const [k, v] of Object.entries((w.services || {}) as Record<string, WdState | null>)) {
        if (v) services[k] = v;
      }
      setWd(services);
      setMax((w as WdView).max ?? 0);
      const nm: Record<string, string> = {};
      for (const [k, v] of Object.entries(s)) if (v && typeof v === 'object' && (v as any).name) nm[k] = (v as any).name;
      setNames(nm);
      if (!open) {
        const seen = Number(localStorage.getItem(SEEN_KEY) || 0);
        setUnseen(hist.filter(h => h.ts > seen).length);
      }
    } catch {
      // backend briefly down; keep last view
    }
  }, [open]);

  // Cheap poll: the badge should light up while the dashboard stays open.
  useEffect(() => {
    load();
    const iv = setInterval(load, 45000);
    return () => clearInterval(iv);
  }, [load]);

  useEffect(() => {
    if (open) {
      announceMenuOpen('alerts-dialog'); announceMenuOpen('alerts-dialog', 'settings');
      localStorage.setItem(SEEN_KEY, String(Math.floor(Date.now() / 1000)));
      setUnseen(0);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
  useEffect(() => onCloseOtherMenus('alerts-dialog', () => setOpen(false)), []);

  const save = async () => {
    setSaving(true);
    try {
      const res = await fetch(getApiUrl('/api/alerts'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled, webhook_url: url, disk_min_gb: Number(disk) || 10, log_errors: logErr }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      toast.success(t('page.alertsSaved'));
    } catch (e) {
      toast.error(String((e as Error).message));
    } finally {
      setSaving(false);
    }
  };

  const test = async () => {
    try {
      // 'test' flag on the config route: backend reuses the real send path
      // (60 s cooldown on the test tag, so a second click just no-ops).
      const res = await fetch(getApiUrl('/api/alerts'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ test: true }),
      });
      const d = await res.json().catch(() => ({}));
      if (d.test_sent) toast.success(t('page.alertsTestSent'));
      else toast.error(d.message || t('page.alertsTestFailed'));
      load();
    } catch {
      toast.error(t('page.alertsTestFailed'));
    }
  };

  const clearAll = async () => {
    try {
      const res = await fetch(getApiUrl('/api/alerts'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clear_history: true }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      localStorage.setItem(SEEN_KEY, String(Math.floor(Date.now() / 1000)));
      setUnseen(0);
      load();
    } catch (e) {
      toast.error(String((e as Error).message));
    }
  };

  const flip = async (key: string, on: boolean) => {
    setWd(w => ({ ...w, [key]: { ...w[key], restart_on_crash: on } }));
    try {
      await fetch(getApiUrl(`/api/service/${key}/settings`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ restart_on_crash: on }),
      });
    } catch {
      toast.error(t('page.alertsTestFailed'));
      load();
    }
  };

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={() => setOpen(true)}
        title={t('page.alertsTip')}
        className="relative h-6 gap-1 px-1.5 text-[10px]"
      >
        {unseen > 0 ? <BellRing className="h-3 w-3 text-amber-500" /> : <Bell className="h-3 w-3" />}
        <span className="hidden xl:inline">{t('page.alerts')}</span>
        {unseen > 0 && (
          <span className="absolute -right-1 -top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-amber-500 px-1 text-[10px] font-bold text-black">
            {unseen > 9 ? '9+' : unseen}
          </span>
        )}
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-sm">
              <Bell className="h-4 w-4" />
              {t('page.alertsTitle')}
            </DialogTitle>
          </DialogHeader>
          <p className="text-xs text-muted-foreground">{t('page.alertsTip')}</p>

          <div className="flex flex-wrap items-center gap-2 text-xs">
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />
              {t('page.alertsWebhookOn')}
            </label>
            <input
              value={url}
              onChange={e => setUrl(e.target.value)}
              placeholder={t('page.alertsWebhookPh')}
              className="h-7 min-w-0 flex-1 rounded-md border bg-transparent px-2 text-xs"
            />
            <label className="flex items-center gap-1.5">
              {t('page.alertsDisk')}
              <input
                type="number" min={1} max={1000} value={disk}
                onChange={e => setDisk(Number(e.target.value))}
                className="h-7 w-16 rounded-md border bg-transparent px-2 text-xs"
              />
            </label>
            <label className="flex items-center gap-1.5" title={t('page.alertsLogErrHint')}>
              <input type="checkbox" checked={logErr} onChange={e => setLogErr(e.target.checked)} />
              {t('page.alertsLogErr')}
            </label>
            <Button size="sm" variant="outline" onClick={save} disabled={saving} className="h-7 gap-1 px-2 text-[11px]">
              {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : <Check className="h-3 w-3" />}
              {t('page.alertsSave')}
            </Button>
            <Button size="sm" variant="outline" onClick={test} className="h-7 gap-1 px-2 text-[11px]">
              <Send className="h-3 w-3" />
              {t('page.alertsTest')}
            </Button>
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between gap-2">
              <span className="text-xs font-medium">{t('page.alertsHistory')}</span>
              {history.length > 0 && (
                <Button size="sm" variant="ghost" onClick={clearAll} className="h-6 gap-1 px-2 text-[11px]">
                  <Eraser className="h-3 w-3" />
                  {t('page.alertsClear')}
                </Button>
              )}
            </div>
            {history.length === 0 && (
              <div className="text-xs text-muted-foreground">{t('page.noAlerts')}</div>
            )}
            <div className="max-h-40 space-y-1 overflow-y-auto">
              {history.map((h, i) => (
                <div key={i} className="rounded-md border px-2 py-1 text-[11px]">
                  <span className="font-medium">{h.title}</span>
                  <span className="ml-1 text-muted-foreground">{ago(h.ts)}</span>
                  <div className="text-muted-foreground">{h.body}</div>
                </div>
              ))}
            </div>
          </div>

          <div>
            <div className="mb-1 text-xs font-medium">{t('page.watchdogServices')}</div>
            <div className="max-h-44 space-y-1 overflow-y-auto">
              {Object.entries(wd).map(([key, s]) => (
                <div key={key} className="flex items-center justify-between gap-2 rounded-md border px-2 py-1">
                  <span className="min-w-0 flex-1 truncate text-[11px]">
                    {names[key] || key}
                    {s.restarts > 0 && (
                      <span className="ml-1 text-amber-500">
                        {t('page.watchdogRestarts', { n: s.restarts, max: max || 5 })}
                      </span>
                    )}
                    {s.gaveup && <span className="ml-1 text-red-500">{t('page.watchdogGaveUp')}</span>}
                    {s.last_cause && <span className="ml-1 text-muted-foreground">({s.last_cause})</span>}
                  </span>
                  <label className="flex shrink-0 items-center gap-1.5 text-[11px]">
                    <input
                      type="checkbox"
                      checked={s.restart_on_crash}
                      onChange={e => flip(key, e.target.checked)}
                    />
                    {t('page.autoRestart')}
                  </label>
                </div>
              ))}
            </div>
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}
