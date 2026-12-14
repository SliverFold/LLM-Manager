'use client';

// Header "Settings" button — one dialog that gathers the Manager's own
// controls so the top bar stays decluttered (user-directed, 2026-12-10):
//   - Restart Manager      (was the sidebar footer button)
//   - Manager Update       (was a top-bar button; UpdaterButton embedded)
//   - Manager Log          (was the small button under the sidebar icon)
//   - Backup & Restore     (was a top-bar button; StackBackupButtons embedded)
//   - Appearance           (the two style pickers: theme + language)
//   - Unload on quit       (was a top-bar checkbox)
//   - Diagnostics bundle   (one-click redacted zip for bug reports)
// All rows embed the ORIGINAL components — no logic is duplicated here,
// only the Restart action (whose confirm+poll lives on in this file).
import { useEffect, useState } from 'react';
import { Download, FileText, Power, RefreshCw, Settings, Smartphone } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { getApiUrl, readJson } from '@/lib/api-config';
import { installClientConsole, clientConsoleTail } from '@/lib/client-console';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { announceMenuOpen, MENU_OPEN_EVENT } from './menu-coordinator';
import { LogsViewer } from './logs-viewer';
import { StackBackupButtons } from './stack-backup-buttons';
import { ThemeToggle } from './theme-toggle';
import { UpdaterButton, useSelfUpdate } from './updater-button';

// Popouts embedded in this dialog coordinate on their own menu channel, so
// opening the theme/language/updater/backup popouts never reaches the
// top-bar coordinator (which would close the Settings dialog itself), while
// siblings still never stack.
const EMBED_CHANNEL = 'settings';
// ids of the popouts embedded in this dialog (announced on the DEFAULT
// channel by their components): they must not close the parent dialog.
const EMBEDDED_IDS = new Set(['theme', 'backup-dialog', 'updater-dialog']);

export function SettingsButton() {
  const { t } = useLang();
  const [open, setOpen] = useState(false);

  // Opening Settings closes the OTHER top-bar dialogs; announcements from
  // its own embedded popouts (same default channel, EMBEDDED_IDS) do not.
  useEffect(() => { if (open) announceMenuOpen('settings-dialog'); }, [open]);
  useEffect(() => {
    installClientConsole(); // start buffering console errors for Diagnostics
    const onOpen = (e: Event) => {
      const id = (e as CustomEvent).detail;
      if (id !== 'settings-dialog' && !EMBEDDED_IDS.has(id)) setOpen(false);
    };
    window.addEventListener(MENU_OPEN_EVENT, onOpen);
    return () => window.removeEventListener(MENU_OPEN_EVENT, onOpen);
  }, []);

  // -- Diagnostics bundle --------------------------------------------------
  // POSTs the buffered browser console tail; the backend zips redacted
  // logs/config/system info and the browser saves the attachment.
  const [diagBusy, setDiagBusy] = useState(false);
  const downloadDiagnostics = async () => {
    if (diagBusy) return;
    setDiagBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/diagnostics/bundle'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client_log: clientConsoleTail() }),
      });
      if (!res.ok) throw new Error((await res.text()).slice(0, 200));
      const blob = await res.blob();
      const m = (res.headers.get('content-disposition') || '').match(/filename="?([^";]+)"?/);
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = m ? m[1] : 'llm-manager-diagnostics.zip';
      a.click();
      URL.revokeObjectURL(a.href);
      toast.success(t('page.diagDone'));
    } catch (err) {
      toast.error(`${t('page.diagFailed')}: ${(err as Error).message}`);
    } finally {
      setDiagBusy(false);
    }
  };

  // -- Restart Manager (moved out of the sidebar footer) ------------------
  // The backend loads services.json only at import, so an on-disk edit is
  // invisible until a restart. The POST may not return (the backend is
  // killed by its own restart), so poll until /api/system answers again.
  const [restarting, setRestarting] = useState(false);
  const restartManager = async () => {
    if (restarting) return;
    if (!window.confirm(t('sidebar.restartConfirm'))) return;
    setRestarting(true);
    try {
      await fetch(getApiUrl('/api/manager/restart'), { method: 'POST' });
    } catch {
      // expected — the backend is restarting, so the POST may not return
    }
    const start = Date.now();
    while (Date.now() - start < 30000) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const res = await fetch(getApiUrl('/api/system'));
        if (res.ok) break;
      } catch {
        // backend still down
      }
    }
    setRestarting(false);
  };

  // -- Manager Log (was the little button under the sidebar icon) ---------
  const [mgrLogsOpen, setMgrLogsOpen] = useState(false);
  const [mgrLogUnit, setMgrLogUnit] = useState<'backend' | 'frontend'>('backend');

  // -- Unload on quit (was a top-bar checkbox) -----------------------------
  // Durable in dashboard settings (child_care_on_stop), read live by the
  // backend on its own stop. Default off: models are user-owned.
  const [unloadOnQuit, setUnloadOnQuit] = useState(false);
  // Update Manager row only where self-update works (not the AppImage).
  const selfUpdate = useSelfUpdate();
  useEffect(() => {
    getSettings().then(s => {
      if (s && typeof s.child_care_on_stop === 'boolean') setUnloadOnQuit(s.child_care_on_stop);
    });
  }, []);
  const toggleUnloadOnQuit = async (v: boolean) => {
    setUnloadOnQuit(v);
    if (await saveSettings({ child_care_on_stop: v }))
      toast.success(v ? t('page.quitPolicyOn') : t('page.quitPolicyOff'));
    else {
      setUnloadOnQuit(!v);
      toast.error(t('page.quitPolicyFailed'));
    }
  };

  // -- Phone access (LAN pairing) -------------------------------------------
  // One phone drive from the same network: the backend owns
  // config/security.env (HOST/HOSTNAME=0.0.0.0 + MANAGER_TOKEN) and the
  // security gate; this row just flips it and renders the pairing QR.
  // Enabling/disabling restarts both services (same dance as the Restart
  // row) — the pairing QR survives the restart because it lives on disk.
  interface PhoneState { success: boolean; enabled: boolean; supported: boolean; pairing_url: string; message: string }
  const [phone, setPhone] = useState<PhoneState | null>(null);
  const [phoneBusy, setPhoneBusy] = useState(false);
  const [phoneQr, setPhoneQr] = useState('');
  useEffect(() => {
    fetch(getApiUrl('/api/phone-access'))
      .then(r => readJson<PhoneState>(r))
      .then(d => { if (d.success) setPhone(d); })
      .catch(() => { /* loopback-only dev, backend down: row stays hidden-ish */ });
  }, []);
  useEffect(() => {
    let alive = true;
    const url = phone?.pairing_url;
    if (!url) { setPhoneQr(''); return; }
    import('qrcode')
      .then(q => q.toDataURL(url, { margin: 1, width: 260 }))
      .then(d => { if (alive) setPhoneQr(d); })
      .catch(() => { /* no QR, the URL text still pairs */ });
    return () => { alive = false; };
  }, [phone?.pairing_url]);
  const setPhoneAccess = async (enabled: boolean) => {
    setPhoneBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/phone-access'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      const d = await readJson<{ success: boolean; message?: string; pairing_url?: string }>(res);
      if (!d.success) { toast.error(d.message || t('page.setPhoneFailed')); return; }
      toast.success(d.message || t(enabled ? 'page.setPhoneOn' : 'page.setPhoneOff'));
      setPhone(p => p ? { ...p, enabled, pairing_url: d.pairing_url || '' } : p);
    } catch (e) {
      toast.error(`${t('page.setPhoneFailed')}: ${(e as Error).message}`);
    } finally {
      setPhoneBusy(false);
    }
  };
  const rotatePhone = async () => {
    setPhoneBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/phone-access/rotate'), { method: 'POST' });
      const d = await readJson<{ success: boolean; message?: string; pairing_url?: string }>(res);
      if (!d.success) { toast.error(d.message || t('page.setPhoneFailed')); return; }
      toast.success(d.message || t('page.setPhoneOn'));
      setPhone(p => p ? { ...p, pairing_url: d.pairing_url || '' } : p);
    } catch (e) {
      toast.error(`${t('page.setPhoneFailed')}: ${(e as Error).message}`);
    } finally {
      setPhoneBusy(false);
    }
  };

  // -- Autostart at login (AppImage only) ----------------------------------
  // Served by the Next server itself (app/api/autostart/route.ts): the
  // AppImage's own frontend is the only dashboard that has APPIMAGE in its
  // env, so supported=false (row hidden) on repo/service installs. Enabling
  // writes the same XDG autostart .desktop entry AppRun's do_autostart()
  // uses; nothing starts at boot for service installs — those use systemctl.
  interface AutoState { success: boolean; supported: boolean; enabled: boolean; appimage: string; path: string; message: string }
  const [autoStart, setAutoStart] = useState<AutoState | null>(null);
  const [autoBusy, setAutoBusy] = useState(false);
  useEffect(() => {
    fetch(getApiUrl('/api/autostart'))
      .then(r => readJson<AutoState>(r))
      .then(d => { if (d.success) setAutoStart(d); })
      .catch(() => { /* pre-route frontend build: row stays hidden */ });
  }, []);
  const setAutostart = async (enabled: boolean) => {
    setAutoBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/autostart'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      const d = await readJson<AutoState>(res);
      if (!d.success) { toast.error(d.message || t('page.setAutoFailed')); return; }
      setAutoStart(p => p ? { ...p, enabled } : p);
      toast.success(d.message || t(enabled ? 'page.setAutoOn' : 'page.setAutoOff'));
    } catch (e) {
      toast.error(`${t('page.setAutoFailed')}: ${(e as Error).message}`);
    } finally {
      setAutoBusy(false);
    }
  };

  const rowCls = 'flex items-center justify-between gap-3 py-1.5 border-b border-border last:border-b-0';
  const labelCls = 'text-xs font-semibold text-foreground';
  const hintCls = 'text-[10px] text-muted-foreground mt-0.5 max-w-[46ch]';

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={() => setOpen(o => !o)}
        title={t('page.settingsTip')}
        className="h-6 gap-1 px-1.5 text-[10px]"
      >
        <Settings className="h-3 w-3" />
        <span className="hidden xl:inline">{t('page.settings')}</span>
      </Button>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Settings className="h-4 w-4 text-primary" />
              {t('page.settingsTitle')}
            </DialogTitle>
          </DialogHeader>

          <div className="flex max-h-[70vh] flex-col overflow-y-auto pr-2">
            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('page.setRestart')}</div>
                <div className={hintCls}>{t('page.setRestartHint')}</div>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={restartManager}
                disabled={restarting}
                className="h-7 shrink-0 gap-1 px-2 text-[11px]"
              >
                <RefreshCw className={`h-3 w-3 ${restarting ? 'animate-spin' : ''}`} />
                {restarting ? t('sidebar.restarting') : t('sidebar.restartManager')}
              </Button>
            </div>

            {/* Manager Update — the self-updater button (checks GitHub,
                lists changes, install or decline). It had drifted out of the
                row list during the 2026-12-10 declutter (import present,
                render missing) — restored here (user, 2026-12-10). Hidden
                whole-row on the AppImage, where self-update can't work
                (read-only payload, no git). */}
            {selfUpdate && (
            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('sidebar.updater')}</div>
                <div className={hintCls}>{t('sidebar.updaterTitle')}</div>
              </div>
              <UpdaterButton menuChannel="settings" />
            </div>
            )}

            <div className="py-1.5 border-b border-border last:border-b-0">
              <div className={labelCls}>{t('page.setAppearance')}</div>
              <div className={`${hintCls} mb-1.5`}>{t('page.setAppearanceHint')}</div>
              <ThemeToggle />
            </div>

            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('page.setLog')}</div>
                <div className={hintCls}>{t('page.setLogHint')}</div>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => { announceMenuOpen('settings-log', EMBED_CHANNEL); setMgrLogsOpen(true); }}
                className="h-7 shrink-0 gap-1 px-2 text-[11px]"
              >
                <FileText className="h-3 w-3" />
                {t('gs.logs')}
              </Button>
            </div>

            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('page.diagnostics')}</div>
                <div className={hintCls}>{t('page.diagnosticsHint')}</div>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={downloadDiagnostics}
                disabled={diagBusy}
                className="h-7 shrink-0 gap-1 px-2 text-[11px]"
              >
                <Download className="h-3 w-3" />
                {diagBusy ? t('page.diagBusy') : t('page.diagDownload')}
              </Button>
            </div>

            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('page.backupTitle')}</div>
                <div className={hintCls}>{t('page.backupTip')}</div>
              </div>
              <StackBackupButtons menuChannel="settings" />
            </div>

            <div className={rowCls}>
              <div>
                <div className={labelCls}>{t('page.unloadOnQuit')}</div>
                <div className={hintCls}>{t('page.unloadOnQuitHint')}</div>
              </div>
              <label className="flex h-7 shrink-0 cursor-pointer select-none items-center gap-1.5 text-[11px] text-muted-foreground"
                     title={t('page.unloadOnQuit')}>
                <input
                  type="checkbox"
                  className="h-3 w-3 cursor-pointer"
                  checked={unloadOnQuit}
                  onChange={e => toggleUnloadOnQuit(e.target.checked)}
                />
                {t('page.unloadOnQuit')}
              </label>
            </div>

            {/* Phone access — LAN pairing (see backend _security_gate docs):
                security.env gets HOST/HOSTNAME=0.0.0.0 + a token, both
                services restart, phones pair by opening the QR link once.
                Unsupported installs (AppImage) show the reason instead. */}
            <div className={rowCls}>
              <div>
                <div className={`${labelCls} flex items-center gap-1.5`}>
                  {t('page.setPhone')}
                  <Badge variant="secondary" className="bg-amber-500/15 px-1.5 py-0 text-[9px] leading-4 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                </div>
                <div className={hintCls}>
                  {phone && !phone.supported
                    ? (phone.message || t('page.setPhoneUnsupported'))
                    : t('page.setPhoneHint')}
                </div>
              </div>
              {(!phone || phone.supported) && (
                <label className="flex h-7 shrink-0 cursor-pointer select-none items-center gap-1.5 text-[11px] text-muted-foreground"
                       title={t('page.setPhone')}>
                  <input
                    type="checkbox"
                    className="h-3 w-3 cursor-pointer"
                    checked={!!phone?.enabled}
                    disabled={phoneBusy}
                    onChange={e => setPhoneAccess(e.target.checked)}
                  />
                  <Smartphone className="h-3 w-3" />
                </label>
              )}
            </div>
            {!!phone?.enabled && (
              <div className="flex items-start gap-3 py-1.5 border-b border-border last:border-b-0">
                {phoneQr
                  ? <img src={phoneQr} alt="pairing QR" className="h-[104px] w-[104px] shrink-0 rounded bg-white p-1" />
                  : <div className="h-[104px] w-[104px] shrink-0 animate-pulse rounded bg-muted" />}
                <div className="min-w-0 flex-1">
                  <div className={labelCls}>{t('page.setPhonePair')}</div>
                  <div className="mt-1 break-all font-mono text-[10px] text-muted-foreground select-all">
                    {phone.pairing_url}
                  </div>
                  <Button size="sm" variant="outline" onClick={rotatePhone}
                          disabled={phoneBusy} className="mt-2 h-7 gap-1 px-2 text-[11px]">
                    <RefreshCw className={`h-3 w-3 ${phoneBusy ? 'animate-spin' : ''}`} />
                    {t('page.setPhoneRotate')}
                  </Button>
                </div>
              </div>
            )}

            {/* Autostart at login — AppImage only (the row itself is hidden
                unless the Next server reports APPIMAGE, see route.ts). */}
            {autoStart?.supported && (
              <div className={rowCls}>
                <div>
                  <div className={`${labelCls} flex items-center gap-1.5`}>
                    {t('page.setAuto')}
                    <Badge variant="secondary" className="bg-amber-500/15 px-1.5 py-0 text-[9px] leading-4 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                  </div>
                  <div className={hintCls}>{t('page.setAutoHint')}</div>
                  {autoStart.appimage && (
                    <div className="mt-1 break-all font-mono text-[10px] text-muted-foreground select-all">
                      {autoStart.appimage}
                    </div>
                  )}
                </div>
                <label className="flex h-7 shrink-0 cursor-pointer select-none items-center gap-1.5 text-[11px] text-muted-foreground"
                       title={t('page.setAuto')}>
                  <input
                    type="checkbox"
                    className="h-3 w-3 cursor-pointer"
                    checked={!!autoStart.enabled}
                    disabled={autoBusy}
                    onChange={e => setAutostart(e.target.checked)}
                  />
                  <Power className="h-3 w-3" />
                </label>
              </div>
            )}
          </div>
        </DialogContent>
      </Dialog>

      {/* Manager's own log — backend unit or web-ui unit, live-tailed */}
      <LogsViewer
        logUrl={`/api/manager/logs?unit=${mgrLogUnit}&lines=400`}
        serviceName={t(mgrLogUnit === 'backend' ? 'gs.logsBackend' : 'gs.logsFrontend')}
        isOpen={mgrLogsOpen}
        onClose={() => setMgrLogsOpen(false)}
        pollSeconds={5}
        actions={
          <>
            <button type="button" onClick={() => setMgrLogUnit('backend')}
                    className={`flex h-7 items-center gap-1.5 rounded-md border px-2 text-[10px] font-semibold transition-colors ${mgrLogUnit === 'backend' ? 'border-primary/40 bg-primary/10 text-foreground' : 'border-border/60 bg-card/50 text-muted-foreground hover:border-border hover:text-foreground'}`}>
              {t('gs.logsBackend')}
            </button>
            <button type="button" onClick={() => setMgrLogUnit('frontend')}
                    className={`flex h-7 items-center gap-1.5 rounded-md border px-2 text-[10px] font-semibold transition-colors ${mgrLogUnit === 'frontend' ? 'border-primary/40 bg-primary/10 text-foreground' : 'border-border/60 bg-card/50 text-muted-foreground hover:border-border hover:text-foreground'}`}>
              {t('gs.logsFrontend')}
            </button>
          </>
        }
      />
    </>
  );
}
