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
import { useCallback, useEffect, useState } from 'react';
import { Check, Copy, Download, Eye, EyeOff, FileText, Globe, Power, RefreshCw, Settings, Shield, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { getApiUrl, readJson } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { installClientConsole, clientConsoleTail } from '@/lib/client-console';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { CustomSelect } from '@/components/ui/custom-select';
import { openWebUI } from '@/lib/open-webui';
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

  // -- Networking (phone/LAN access + Manager peers) ------------------------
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
  // Access-info panel (0.5.523): everything a device that cannot reach
  // this Manager needs — the live key (masked until revealed), the LAN
  // address/ports, and the host firewall's kind + ready-to-paste rules.
  // Fetched only when networking is on; the endpoint sits behind the same
  // token gate, so a caller that can read this already passed the gate.
  interface NetInfo {
    success: boolean; enabled: boolean; token: string; pairing_url: string;
    lan_ip: string; ports: { port: number; what: string }[];
    firewall: { kind: string; status: string; subnet: string; commands: string[] };
  }
  const [netInfo, setNetInfo] = useState<NetInfo | null>(null);
  const [netOpen, setNetOpen] = useState(false);
  const [netReveal, setNetReveal] = useState(false);
  const [netCopied, setNetCopied] = useState('');
  const copyNet = async (id: string, text: string) => {
    if (await copyText(text)) {
      setNetCopied(id);
      setTimeout(() => setNetCopied(''), 1500);
    }
  };
  useEffect(() => {
    if (!phone?.enabled) return;
    fetch(getApiUrl('/api/network-info'))
      .then(r => readJson<NetInfo>(r))
      .then(d => { if (d.success) setNetInfo(d); })
      .catch(() => { /* backend down: panel shows skeleton then nothing */ });
  }, [phone?.enabled, phone?.pairing_url]);

  // Tailscale remote access (0.5.531): the Manager probes tailscale state and
  // drives `tailscale serve` (daemon-socket call, no root) so any local port
  // gets a tailnet-only https://<machine>.<tailnet>.ts.net:<port> URL — the
  // access shape the official Hermes mobile/desktop apps connect to. Installing
  // the daemon needs root, so that part stays copy-paste commands.
  interface TsRoute { url: string; port: string; target: string }
  interface TsStatus {
    success: boolean; installed: boolean; daemon: string; logged_in: boolean;
    backend: string; tailnet_host: string; tailscale_ips: string[];
    serve: TsRoute[]; serve_possible: boolean; setup_commands: string[]; fw_rules: string[];
  }
  const [ts, setTs] = useState<TsStatus | null>(null);
  const [tsOpen, setTsOpen] = useState(false);
  const [tsPort, setTsPort] = useState('9120');
  const [tsBusy, setTsBusy] = useState(false);
  const [tsApproval, setTsApproval] = useState('');
  const reloadTs = useCallback(() => {
    fetch(getApiUrl('/api/tailscale/status'))
      .then(r => readJson<TsStatus>(r))
      .then(d => { if (d.success) setTs(d); })
      .catch(() => { /* tailscale absent anyway; panel renders the not-installed path */ });
  }, []);
  useEffect(() => { reloadTs(); }, [reloadTs]);
  const tsServe = async (port: number, enabled: boolean) => {
    setTsBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/tailscale/serve'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port, enabled }),
      });
      const d = await readJson<{ success: boolean; message?: string; approval_url?: string }>(res);
      if (!d.success) {
        setTsApproval(d.approval_url || '');
        toast.error(`${t('page.setNetTsServeFail')}: ${(d.message || '').slice(0, 160)}`);
      } else {
        setTsApproval('');
        toast.success(enabled ? t('page.setNetTsServed') : t('page.setNetTsRemoveOk'));
      }
      reloadTs();
    } catch (e) {
      toast.error(`${t('page.setNetTsServeFail')}: ${(e as Error).message}`);
    } finally {
      setTsBusy(false);
    }
  };

  // Phone sign-in for the Hermes Web UI (0.5.524): credentials + LAN bind
  // driven from here instead of telling the user to run `hermes webapp`.
  // Saving never touches the running gateway — applying is an explicit,
  // two-click restart because it interrupts that profile's live chats.
  interface WaState {
    success: boolean; message?: string; profile: string; applied?: string[];
    serving: boolean; serving_host?: string; serving_port?: number;
    lan_serving: boolean; pending_host?: string; restart_argv?: string[];
    username: string; password_set: boolean; needs_restart: boolean;
    portal_registered?: boolean;
    // Which config.yaml the SERVING gateway reads for sign-in, plus any
    // home holding credentials it ignores (the 0.5.526 half-state: account
    // written into a profile the host gateway doesn't consult for login).
    gate_home?: string; dead_gate_home?: string;
  }
  const [waServices, setWaServices] = useState<[string, string][]>([]);
  const [waSvc, setWaSvc] = useState('');
  const [wa, setWa] = useState<WaState | null>(null);
  const [waLan, setWaLan] = useState(false);
  const [waUser, setWaUser] = useState('');
  const [waPass, setWaPass] = useState('');
  const [waBusy, setWaBusy] = useState(false);
  const [waConfirm, setWaConfirm] = useState(false);
  const [waShowPw, setWaShowPw] = useState(false);
  const [waConfirmDel, setWaConfirmDel] = useState(false);
  const loadWa = useCallback((key: string) => {
    if (!key) return;
    fetch(getApiUrl('/api/hermes/webapp-access?service=' + encodeURIComponent(key)))
      .then(r => readJson<WaState>(r))
      .then(d => {
        if (!d.success) { toast.error(d.message || 'webapp-access failed'); return; }
        setWa(d);
        setWaLan(d.lan_serving || d.pending_host === '0.0.0.0');
        setWaUser(d.username || '');
      })
      .catch(() => { /* backend down */ });
  }, []);
  useEffect(() => {
    if (!phone?.enabled || waServices.length) return;
    fetch(getApiUrl('/api/services'))
      .then(r => readJson<Record<string, { name?: string; chat_harness?: string }>>(r))
      .then(d => {
        const entries = Object.entries(d || {})
          .filter(([, s]) => ['hermes', 'litellm'].includes(s?.chat_harness || 'hermes'))
          .map(([k, s]) => [k, s?.name || k] as [string, string]);
        if (entries.length) {
          setWaServices(entries);
          // Default to a Strata profile when one exists — that is what the
          // phone chat flow has been using — else the first listed service.
          setWaSvc(entries.find(([k]) => k.startsWith('strata_'))?.[0] || entries[0][0]);
        }
      })
      .catch(() => { /* backend down */ });
  }, [phone?.enabled, waServices.length]);
  useEffect(() => { loadWa(waSvc); }, [waSvc, loadWa]);
  const applyWa = async () => {
    if (!waSvc) return;
    setWaBusy(true);
    try {
      const body: Record<string, unknown> = { service: waSvc, lan: waLan };
      if (waUser.trim()) body.username = waUser.trim();
      if (waPass) body.password = waPass;
      const res = await fetch(getApiUrl('/api/hermes/webapp-access'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      const d = await readJson<WaState>(res);
      if (d.success) {
        setWaPass('');
        toast.success((d.applied || []).length ? t('page.waSaved') : t('page.waNoChange'));
        loadWa(waSvc);
      } else {
        toast.error(d.message || t('page.waFailed'));
      }
    } catch (e) {
      toast.error(`${t('page.waFailed')}: ${(e as Error).message}`);
    } finally {
      setWaBusy(false);
    }
  };
  const restartWa = async () => {
    if (!waConfirm) {
      setWaConfirm(true);
      setTimeout(() => setWaConfirm(false), 4000);
      return;
    }
    setWaConfirm(false);
    setWaBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/hermes/webapp-access'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        // Second click IS the consent: force appends --yes to the CLI's
        // restart command, which is what interrupts live sessions.
        body: JSON.stringify({ service: waSvc, action: 'restart', force: true }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) toast.success(d.message || t('page.waRestarted'));
      else toast.error(d.message || t('page.waFailed'));
      loadWa(waSvc);
    } finally {
      setWaBusy(false);
    }
  };
  const deleteWaGate = async () => {
    if (!waConfirmDel) {
      setWaConfirmDel(true);
      setTimeout(() => setWaConfirmDel(false), 4000);
      return;
    }
    setWaConfirmDel(false);
    setWaBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/hermes/webapp-access'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: waSvc, action: 'delete-gate' }),
      });
      const d = await readJson<WaState & { message?: string }>(res);
      if (d.success) { toast.success(d.message || t('page.waDeleted')); loadWa(waSvc); }
      else toast.error(d.message || t('page.waFailed'));
    } finally {
      setWaBusy(false);
    }
  };
  const genWaPass = () => {
    const abc = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789';
    const g = crypto.getRandomValues(new Uint32Array(16));
    setWaPass(Array.from(g, v => abc[v % abc.length]).join(''));
    // A generated password you cannot see is a password you cannot use:
    // reveal it so the copy button right next to it does something.
    setWaShowPw(true);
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
                  <Globe className="h-3 w-3" />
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
                  <div className="mt-1 flex items-start gap-1">
                    <div className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">
                      {phone.pairing_url}
                    </div>
                    <button type="button" title={t('page.setNetCopy')}
                            className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                            onClick={() => copyNet('pair', phone.pairing_url)}>
                      {netCopied === 'pair' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                    </button>
                  </div>
                  <Button size="sm" variant="outline" onClick={rotatePhone}
                          disabled={phoneBusy} className="mt-2 h-7 gap-1 px-2 text-[11px]">
                    <RefreshCw className={`h-3 w-3 ${phoneBusy ? 'animate-spin' : ''}`} />
                    {t('page.setPhoneRotate')}
                  </Button>
                </div>
              </div>
            )}
            {!!phone?.enabled && (
              <div className="py-1.5 border-b border-border last:border-b-0">
                <Button size="sm" variant="outline" onClick={() => setNetOpen(o => !o)}
                        className="h-7 gap-1 px-2 text-[11px]">
                  <Shield className="h-3 w-3" /> {t('page.setNetInfo')}
                </Button>
                {netOpen && (netInfo ? (
                  <div className="mt-2 space-y-2.5 rounded-lg border border-border/60 bg-muted/30 p-3">
                    {/* Manager key — masked by default, reveal + copy */}
                    <div className="flex flex-wrap items-center gap-2">
                      <div className={labelCls}>{t('page.setNetKey')}</div>
                      <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-foreground select-all">
                        {netInfo.token
                          ? (netReveal ? netInfo.token
                                       : netInfo.token.slice(0, 3) + '•'.repeat(Math.max(6, netInfo.token.length - 3)))
                          : '—'}
                      </code>
                      <button type="button" title={t(netReveal ? 'page.setNetHide' : 'page.setNetShow')}
                              className="rounded p-1 text-muted-foreground hover:text-foreground"
                              onClick={() => setNetReveal(v => !v)}>
                        {netReveal ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                      </button>
                      <button type="button" title={t('page.setNetCopy')} disabled={!netInfo.token}
                              className="rounded p-1 text-muted-foreground hover:text-foreground disabled:opacity-40"
                              onClick={() => copyNet('key', netInfo.token)}>
                        {netCopied === 'key' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                      </button>
                    </div>
                    {/* LAN address + open ports */}
                    <div className="flex flex-wrap items-center gap-2">
                      <div className={labelCls}>{t('page.setNetAddr')}</div>
                      <code className="break-all font-mono text-[10px] text-foreground select-all">{netInfo.lan_ip || '—'}</code>
                      <button type="button" title={t('page.setNetCopy')} disabled={!netInfo.lan_ip}
                              className="rounded p-1 text-muted-foreground hover:text-foreground disabled:opacity-40"
                              onClick={() => copyNet('ip', netInfo.lan_ip)}>
                        {netCopied === 'ip' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                      </button>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <div className={labelCls}>{t('page.setNetPorts')}</div>
                      {netInfo.ports.map(p => (
                        <span key={p.port} className="rounded bg-muted/60 px-1.5 py-0.5 font-mono text-[10px] select-all">
                          {p.port} <span className="text-muted-foreground">{p.what}</span>
                        </span>
                      ))}
                    </div>
                    {/* Firewall: what was detected + paste-ready rules */}
                    <div className="flex flex-wrap items-center gap-2">
                      <div className={labelCls}>{t('page.setNetFw')}</div>
                      <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
                        {netInfo.firewall.kind} · {netInfo.firewall.status}
                      </Badge>
                      {netInfo.firewall.commands.length > 0 && (
                        <button type="button" title={t('page.setNetCopyAll')}
                                className="ml-auto rounded p-1 text-muted-foreground hover:text-foreground"
                                onClick={() => copyNet('all', netInfo.firewall.commands.join('\n'))}>
                          {netCopied === 'all' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                          <span className="ml-1 text-[10px]">{t('page.setNetCopyAll')}</span>
                        </button>
                      )}
                    </div>
                    {netInfo.firewall.commands.length > 0 ? (
                      <div className="space-y-1">
                        <div className={hintCls}>{t('page.setNetRules')}</div>
                        {netInfo.firewall.commands.map((c, i) => (
                          <div key={i} className="flex items-start gap-1">
                            <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">{c}</code>
                            <button type="button" title={t('page.setNetCopy')}
                                    className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                                    onClick={() => copyNet(`cmd${i}`, c)}>
                              {netCopied === `cmd${i}` ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                            </button>
                          </div>
                        ))}
                        <div className={hintCls}>{t('page.setNetSubnetNote')}</div>
                      </div>
                    ) : (
                      <div className={hintCls}>{t('page.setNetFwNone')}</div>
                    )}
                  </div>
                ) : (
                  <div className="mt-2 h-24 animate-pulse rounded-lg bg-muted/40" />
                ))}
              </div>
            )}
            {/* Tailscale remote access (0.5.531): tailnet-only HTTPS via
                `tailscale serve` — the URL shape Hermes Mobile/Desktop expect. */}
            <div className="py-1.5 border-b border-border last:border-b-0">
              <Button size="sm" variant="outline" onClick={() => setTsOpen(o => !o)}
                      className="h-7 gap-1 px-2 text-[11px]">
                <Globe className="h-3 w-3" />
                {t('page.setNetTs')}
                {ts && (
                  <Badge variant={ts.logged_in ? 'secondary' : 'outline'} className="ml-1 px-1.5 py-0 text-[10px]">
                    {ts.logged_in ? (ts.tailnet_host || t('page.setNetTsOn')) : t('page.setNetTsOff')}
                  </Badge>
                )}
              </Button>
              {tsOpen && (ts ? (
                <div className="mt-2 space-y-2.5 rounded-lg border border-border/60 bg-muted/30 p-3">
                  {!ts.installed ? (
                    <>
                      <div className={hintCls}>{t('page.setNetTsNot')}</div>
                      {ts.setup_commands.map((c, i) => (
                        <div key={i} className="flex items-start gap-1">
                          <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">{c}</code>
                          <button type="button" title={t('page.setNetCopy')}
                                  className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                                  onClick={() => copyNet(`ts${i}`, c)}>
                            {netCopied === `ts${i}` ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                      ))}
                      <button type="button" className={`${hintCls} underline`} onClick={reloadTs}>
                        {t('page.setNetTsRefresh')}
                      </button>
                    </>
                  ) : (
                    <>
                      <div className="flex flex-wrap items-center gap-2">
                        <div className={labelCls}>{t('page.setNetTsDaemon')}</div>
                        <Badge variant={ts.daemon === 'active' ? 'secondary' : 'outline'} className="px-1.5 py-0 text-[10px]">{ts.daemon || '—'}</Badge>
                        <Badge variant={ts.logged_in ? 'secondary' : 'outline'} className="px-1.5 py-0 text-[10px]">
                          {ts.logged_in ? t('page.setNetTsOn') : t('page.setNetTsOff')}
                        </Badge>
                      </div>
                      {ts.logged_in && ts.tailnet_host ? (
                        <div className="flex flex-wrap items-center gap-2">
                          <div className={labelCls}>{t('page.setNetTsHost')}</div>
                          <code className="break-all font-mono text-[10px] text-foreground select-all">{ts.tailnet_host}</code>
                          <button type="button" title={t('page.setNetCopy')}
                                  className="rounded p-1 text-muted-foreground hover:text-foreground"
                                  onClick={() => copyNet('tshost', ts.tailnet_host)}>
                            {netCopied === 'tshost' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                      ) : (
                        <div className={hintCls}>{t('page.setNetTsLogin')}</div>
                      )}
                      {ts.fw_rules.length > 0 && (
                        <div className="space-y-1">
                          <div className={hintCls}>{t('page.setNetTsFw')}</div>
                          {ts.fw_rules.map((c, i) => (
                            <div key={i} className="flex items-start gap-1">
                              <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">{c}</code>
                              <button type="button" title={t('page.setNetCopy')}
                                      className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                                      onClick={() => copyNet(`tsfw${i}`, c)}>
                                {netCopied === `tsfw${i}` ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                              </button>
                            </div>
                          ))}
                        </div>
                      )}
                      <div className={labelCls}>{t('page.setNetTsRoutes')}</div>
                      {ts.serve.length === 0 && <div className={hintCls}>{t('page.setNetTsNoRoutes')}</div>}
                      {ts.serve.map(r => (
                        <div key={r.url} className="flex items-start gap-1">
                          <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-foreground select-all">
                            {r.url}{r.target && <span className="text-muted-foreground"> → {r.target}</span>}
                          </code>
                          <button type="button" title={t('page.setNetCopy')}
                                  className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                                  onClick={() => copyNet(r.url, r.url)}>
                            {netCopied === r.url ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                          </button>
                          <button type="button" title={t('page.setNetTsRemove')} disabled={tsBusy || !r.port}
                                  className="shrink-0 rounded p-1 text-muted-foreground hover:text-rose-500 disabled:opacity-40"
                                  onClick={() => tsServe(parseInt(r.port || '0', 10), false)}>
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      ))}
                      {ts.serve_possible && (
                        <div className="flex flex-wrap items-center gap-2">
                          <div className={labelCls}>{t('page.setNetTsAdd')}</div>
                          <input type="text" inputMode="numeric" value={tsPort} aria-label={t('page.setNetTsAdd')}
                                 onChange={e => setTsPort(e.target.value.replace(/\D/g, '').slice(0, 5))}
                                 className="h-7 w-20 rounded-md border border-border bg-background px-2 text-[11px] font-mono" />
                          <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                                  disabled={tsBusy || !tsPort} onClick={() => tsServe(parseInt(tsPort, 10), true)}>
                            <RefreshCw className={`h-3 w-3 ${tsBusy ? 'animate-spin' : ''}`} />
                            {t('page.setNetTsServe')}
                          </Button>
                        </div>
                      )}
                      {!!tsApproval && (
                        <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                                onClick={() => openWebUI(tsApproval)}>
                          <Globe className="h-3 w-3" /> {t('page.setNetTsCert')}
                        </Button>
                      )}
                      <div className={hintCls}>{t('page.setNetTsWarn')}</div>
                    </>
                  )}
                </div>
              ) : (
                <div className="mt-2 h-24 animate-pulse rounded-lg bg-muted/40" />
              ))}
            </div>
            {!!phone?.enabled && waServices.length > 0 && (
              <div className="py-1.5 border-b border-border last:border-b-0">
                <div className={labelCls}>{t('page.waTitle')}</div>
                <div className={hintCls}>{t('page.waHint')}</div>
                <CustomSelect
                  className="mt-1.5 w-full max-w-[280px]"
                  triggerClassName="h-7 w-full rounded-md border border-border bg-background px-2 text-[11px]"
                  menuClassName="max-h-52"
                  items={waServices.map(([k, name]) => ({ value: k, label: name }))}
                  value={waSvc}
                  onChange={setWaSvc}
                />
                {wa && (
                  <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]">
                    <Badge variant={wa.serving ? 'secondary' : 'outline'} className="px-1.5 py-0 text-[10px]">
                      {wa.serving
                        ? `${wa.serving_host}:${wa.serving_port} · ${wa.lan_serving ? t('page.waLanOn') : t('page.waLocal')}`
                        : t('page.waNotServing')}
                    </Badge>
                    <span className={wa.password_set ? 'text-muted-foreground' : 'text-amber-500'}>
                      {wa.password_set ? t('page.waPwSet') : t('page.waPwUnset')}
                    </span>
                  </div>
                )}
                {wa && wa.dead_gate_home && (
                  <div className="mt-1.5 max-w-[52ch] rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-[10px]">
                    {t('page.waGateDead', { home: wa.dead_gate_home })}
                  </div>
                )}
                {wa && (wa.username || wa.password_set) && (
                  <div className="mt-1.5 flex items-center gap-2 rounded-md border border-border/60 bg-muted/30 px-2 py-1.5">
                    <Shield className="h-3 w-3 shrink-0 text-muted-foreground" />
                    <div className="min-w-0 flex-1 text-[11px]">
                      <span className="font-mono">{wa.username || '?'}</span>
                      {wa.portal_registered && (
                        <Badge variant="outline" className="ml-2 px-1 py-0 text-[9px]">{t('page.waPortal')}</Badge>
                      )}
                    </div>
                    <Button size="sm" variant="outline" onClick={deleteWaGate} disabled={waBusy}
                            className="h-6 shrink-0 px-2 text-[10px] text-destructive hover:text-destructive">
                      {waConfirmDel ? t('page.waConfirm') : t('page.waDelete')}
                    </Button>
                  </div>
                )}
                <label className="mt-2 flex cursor-pointer items-center gap-2 text-[11px]">
                  <input type="checkbox" className="accent-primary" checked={waLan}
                         onChange={e => setWaLan(e.target.checked)} />
                  {t('page.waLan')}
                </label>
                <div className="mt-2 flex flex-wrap items-center gap-1.5">
                  <input value={waUser} onChange={e => setWaUser(e.target.value)}
                         placeholder={t('page.waUser')} maxLength={64}
                         className="h-7 w-28 rounded-md border border-border bg-background px-2 text-[11px]" />
                  <div className="relative">
                    <input value={waPass} onChange={e => setWaPass(e.target.value)}
                           type={waShowPw ? 'text' : 'password'}
                           placeholder={t('page.waPassPh')}
                           className="h-7 w-40 rounded-md border border-border bg-background px-2 pr-14 font-mono text-[11px]" />
                    {/* copy lives next to the eye so a revealed (or generated)
                        password can be parked in a password manager */}
                    <Button size="sm" variant="ghost" disabled={!waPass}
                            onClick={() => copyNet('wapw', waPass)}
                            aria-label="Copy password"
                            className="absolute right-7 top-0 h-7 w-7 p-0">
                      {netCopied === 'wapw' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setWaShowPw(v => !v)}
                            aria-label="Toggle password visibility"
                            className="absolute right-0 top-0 h-7 w-7 p-0">
                      {waShowPw ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                    </Button>
                  </div>
                  <Button size="sm" variant="outline" onClick={genWaPass}
                          className="h-7 px-2 text-[11px]">{t('page.waGen')}</Button>
                  <Button size="sm" onClick={applyWa} disabled={waBusy || !waSvc}
                          className="h-7 gap-1 px-2 text-[11px]">
                    {waBusy && <RefreshCw className="h-3 w-3 animate-spin" />}
                    {wa?.password_set && !waUser ? t('page.waChange') : t('page.waApply')}
                  </Button>
                </div>
                {wa?.needs_restart && (
                  <div className="mt-2 max-w-[52ch] rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-[10px]">
                    <div>{t('page.waNeedsRestart')}</div>
                    <Button size="sm" variant="outline" onClick={restartWa}
                            className="mt-1.5 h-6 px-2 text-[10px]">
                      {waConfirm ? t('page.waConfirm') : t('page.waRestartNow')}
                    </Button>
                  </div>
                )}
                {wa?.lan_serving && (
                  <div className={hintCls}>
                    {t('page.waPhoneUrl')}:{' '}
                    <code className="font-mono select-all">
                      http://{netInfo?.lan_ip || window.location.hostname}:{wa.serving_port || 9120}
                    </code>{' '}
                    · {wa.username || waUser || 'admin'}
                  </div>
                )}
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
