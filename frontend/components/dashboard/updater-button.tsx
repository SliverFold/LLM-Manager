'use client';

import { useEffect, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { AlertCircle, CheckCircle2, ExternalLink, RefreshCw, Undo2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

// LLM Manager updater (check GitHub for updates) — button + confirmation
// dialog. Rendered in the single top header row, next to the style pickers,
// the language picker and the Hugging Face / Unload All buttons; it used to
// sit in the sidebar header next to the language toggle.
// Two shapes. A git checkout gets the classic check → install → rollback
// flow. Installs without a git checkout (the AppImage, the unpacked Windows
// package) cannot self-update — used to be `return null` here, which made
// the button vanish and AppImage users never learned a newer release even
// exists. The button is now always rendered: in that shape it asks GitHub's
// releases via /api/updater/check?shape=release and names the asset to
// download instead of offering an install.
// Self-update availability (0.5.455, shell-aware since 0.5.456): the AppImage
// payload is read-only with no git checkout, so the updater cannot work there.
// The backend's /api/updater/mode covers the standalone case, but AppRun also
// ATTACHES the AppImage window to an already-running installer backend on
// :9000 — which truthfully says "self-update works" while the user is looking
// at the AppImage. So the shell decides first: the AppImage's pywebview bridge
// exposes app_kind() === 'appimage' (scripts/appimage/gui.py), and any
// pywebview window is an AppImage window (the installer has no pywebview GUI).
// useSelfUpdate() picks the SHAPE of the check — it no longer hides the button.
let modeCache: Promise<boolean> | null = null;
export function useSelfUpdate(): boolean {
  const [ok, setOk] = useState(true);
  useEffect(() => {
    const w = window as unknown as {
      pywebview?: { api?: { app_kind?: () => Promise<string> } };
    };
    const shellChecks = () => {
      if (w.pywebview) {
        const kind = w.pywebview.api?.app_kind;
        if (kind) { void kind.call(w.pywebview.api).then(k => { if (k === 'appimage') setOk(false); }).catch(() => setOk(false)); }
        else setOk(false); // pywebview without app_kind = older AppImage build
        return true;
      }
      return false;
    };
    if (!shellChecks()) {
      window.addEventListener('pywebviewready', () => shellChecks(), { once: true });
      if (!modeCache) {
        modeCache = fetch(getApiUrl('/api/updater/mode'))
          .then(r => r.json())
          .then(d => d.self_update !== false)
          .catch(() => true); // fetch failed: assume the normal (installer) case
      }
      void modeCache.then(v => { if (!v) setOk(false); });
    }
  }, []);
  return ok;
}

// Release asset sizes arrive as bytes; show MB with one decimal
// (132602360 -> '126.5 MB').
function formatReleaseMB(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// Links must leave the pywebview AppImage window: pywebview routes
// target="_blank" to the system browser (0.5.524), and also exposes
// api.open_external — call the bridge first when it exists (bridge-first
// keeps intent explicit, same order as lib/open-webui's openExternal) and
// swallow failures so the <a> fallback always still runs.
function openBridgeExternal(url: string): void {
  const api = (window as unknown as {
    pywebview?: { api?: { open_external?: (u: string) => Promise<unknown> | unknown } };
  }).pywebview?.api;
  if (api?.open_external) void Promise.resolve(api.open_external(url)).catch(() => {});
}

export function UpdaterButton({ menuChannel }: { menuChannel?: string } = {}) {
  const selfUpdate = useSelfUpdate();
  const { t } = useLang();

  interface ReleaseAsset {
    name: string;
    label?: string;   // platform stamped by the release workflow; older releases have none
    size?: number;    // bytes
    url: string;
  }
  interface ReleaseInfo {
    tag?: string;
    version?: string;
    name?: string;
    date?: string;
    url?: string;     // the release page
    notes?: string;   // markdown-ish — deliberately not rendered raw
    assets?: ReleaseAsset[];
  }
  interface UpdateCheck {
    up_to_date: boolean;
    commit?: string;
    remote_commit?: string;
    behind?: number;
    ahead?: number;
    commits?: string[];
    diffstat?: string[];
    shape?: string;      // 'release' when answered from GitHub releases
    version?: string;    // running version (release shape)
    latest?: ReleaseInfo;
  }
  interface RollbackInfo {
    available: boolean;
    target?: { sha: string; version?: string; date?: string };
  }
  const [updateCheck, setUpdateCheck] = useState<UpdateCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const [updating, setUpdating] = useState(false);
  const [rollback, setRollback] = useState<RollbackInfo | null>(null);
  const [rollingBack, setRollingBack] = useState(false);
  // Two-step apply: 'Install updates' first ARMS the button (confirmation row
  // appears in the dialog), and only the second click hits /api/updater/apply.
  // One click must never start a pull+rebuild that replaces the last-known-good
  // restore point's position at the top of the rollback stack.
  const [armed, setArmed] = useState(false);

  // After an update installs, the page reloads — the rollback hint is parked
  // in localStorage so it shows once, after the reload, while the user is
  // still deciding whether the new version behaves.
  useEffect(() => {
    try {
      if (localStorage.getItem('mgr.rollbackHint') === '1') {
        localStorage.removeItem('mgr.rollbackHint');
        toast.info(t('sidebar.rollbackHint'), { duration: 10000 });
      }
    } catch { /* private mode etc. — hint is a nicety, not core */ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Only one top-right popout at a time (Update-All progress auto-opens).
  useEffect(() => { if (updateCheck !== null) { announceMenuOpen('updater-dialog', menuChannel); if (!menuChannel) announceMenuOpen('updater-dialog', 'settings'); } }, [updateCheck, menuChannel]);
  useEffect(() => onCloseOtherMenus('updater-dialog', () => setUpdateCheck(null), menuChannel), [menuChannel]);

  const checkForUpdates = async () => {
    setChecking(true);
    setArmed(false);
    try {
      // shape=release asks GitHub's releases instead of git (no checkout to
      // fetch); force=1 skips the backend's 6 h cache so a manual click is
      // always current.
      const path = selfUpdate
        ? '/api/updater/check'
        : '/api/updater/check?shape=release&force=1';
      const res = await fetch(getApiUrl(path));
      const data: { success: boolean; message?: string } & UpdateCheck = await res.json();
      if (data.success) {
        setUpdateCheck(data);
        // Rollback points only exist next to a git checkout — a release-shape
        // answer has nothing to roll back to, so don't even ask.
        if (data.shape !== 'release') {
          fetch(getApiUrl('/api/updater/rollback-info'))
            .then(r => r.json())
            .then(d => { if (d.success) setRollback(d); })
            .catch(() => {});
        }
      } else {
        toast.error(data.message || t('sidebar.checkFailed'));
      }
    } catch (e: any) {
      toast.error(t('sidebar.checkFailed', { msg: e?.message || String(e) }));
    } finally {
      setChecking(false);
    }
  };

  const rollbackNow = async () => {
    const tgt = rollback?.target;
    if (!tgt) return;
    const sha = tgt.sha.slice(0, 8);
    if (!confirm(t('sidebar.rollbackConfirm', { sha, version: tgt.version || '?' }))) return;
    setRollingBack(true);
    const getBoot = async (): Promise<number | undefined> => {
      try {
        const r = await fetch(getApiUrl('/api/system'), { signal: AbortSignal.timeout(2000) });
        if (r.ok) return (await r.json()).boot_time;
      } catch { /* backend down */ }
      return undefined;
    };
    const prevBoot = await getBoot();
    const waitBackend = async () => {
      // The rollback rebuilds the frontend, then restarts the backend. Poll
      // /api/system (present in EVERY version — rollback-info would 404 on an
      // older checkout, which is exactly what a rollback can leave us on), and
      // only accept a process with a NEW boot_time so we never reload against
      // the old one that is still answering for a moment.
      for (let i = 0; i < 90; i++) {
        try {
          const r = await fetch(getApiUrl('/api/system'), { signal: AbortSignal.timeout(1500) });
          if (r.ok) {
            const d = await r.json().catch(() => ({} as any));
            if (d.boot_time === undefined || prevBoot === undefined || d.boot_time !== prevBoot) break;
          }
        } catch { /* still down */ }
        await new Promise(r => setTimeout(r, 1000));
      }
    };
    try {
      const res = await fetch(getApiUrl('/api/updater/rollback'), { method: 'POST' });
      const data: { success: boolean; message?: string; build_failed?: boolean;
                    restart?: { failed?: boolean } } = await res.json();
      if (data.success) {
        // build_failed = the checkout moved but the dashboard did not rebuild;
        // restart.failed = the code moved but the service did not. Neither is
        // an error (the rollback itself worked) and neither is a success: the
        // page is about to reload into a stale or blank UI on the old build.
        if (data.build_failed || data.restart?.failed) toast.warning(data.message || t('sidebar.rolledBack'), { duration: 14000 });
        else toast.success(data.message || t('sidebar.rolledBack'));
        await waitBackend();
      } else {
        toast.error(data.message || t('sidebar.rollbackFailed', { msg: data.message || '?' }));
      }
    } catch (e: any) {
      // Backend restarts itself mid-rollback; a dropped response is expected.
      await waitBackend();
    } finally {
      setRollingBack(false);
      window.location.reload();
    }
  };

  const applyUpdate = async () => {
    setUpdating(true);
    try {
      const res = await fetch(getApiUrl('/api/updater/apply'), { method: 'POST' });
      const data: { success: boolean; message?: string; build_failed?: boolean;
                    restart?: { failed?: boolean } } = await res.json();
      if (data.success) {
        // Same arms as the rollback handler, which this one used to be missing:
        // a code update whose dashboard or service did not follow is neither an
        // error nor a green success.
        if (data.build_failed || data.restart?.failed) toast.warning(data.message || t('sidebar.updated'), { duration: 14000 });
        else toast.success(data.message || t('sidebar.updated'));
        try { localStorage.setItem('mgr.rollbackHint', '1'); } catch { /* nicety */ }
        // The backend restarts itself (and the frontend was rebuilt) — the page
        // reloads itself shortly; give the toast a moment to show.
        setTimeout(() => window.location.reload(), 3000);
      } else {
        toast.error(data.message || t('sidebar.updateFailed'));
      }
    } catch (e: any) {
      // The backend restarts itself mid-update, so a dropped response is expected —
      // the page reload will confirm the result.
      try { localStorage.setItem('mgr.rollbackHint', '1'); } catch { /* nicety */ }
      setTimeout(() => window.location.reload(), 3000);
    } finally {
      setUpdating(false);
    }
  };

  // Render the shape the DATA says it is (the response itself decides), so the
  // body can never disagree with the fetch that produced it.
  const isRelease = updateCheck?.shape === 'release' || !!updateCheck?.latest;

  return (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={checkForUpdates}
        disabled={checking || updating}
        title={t('sidebar.updaterTitle')}
        className="h-7 gap-1 px-2 text-[11px]"
      >
        <RefreshCw className={`h-3 w-3 ${checking ? 'animate-spin' : ''}`} />
        {/* Label collapses below xl (1280px) so the top bar keeps to one line;
            the icon + title tooltip still identify it. */}
        <span className="hidden xl:inline">
          {checking ? t('sidebar.checking') : t('sidebar.updater')}
        </span>
      </Button>

      {/* LLM Manager updater dialog */}
      <Dialog open={updateCheck !== null} onOpenChange={(open) => { if (!open) { setUpdateCheck(null); setArmed(false); } }}>
        <DialogContent className="max-w-md bg-background/95 backdrop-blur-xl border-border shadow-2xl">
          <DialogHeader>
            <DialogTitle className="font-display flex items-center gap-2">
              {updateCheck?.up_to_date ? (
                <CheckCircle2 className="h-4 w-4 text-emerald-500" />
              ) : (
                <RefreshCw className="h-4 w-4 text-primary" />
              )}
              {t('sidebar.updaterTitle')}
            </DialogTitle>
          </DialogHeader>
          {/* Release shape (AppImage / unpacked Windows): point at the newest
              published release and the asset to download. No install/rollback
              machinery exists without a git checkout, so none is rendered. */}
          {updateCheck && isRelease && (
            <div className="mt-3 space-y-3">
              {updateCheck.up_to_date ? (
                <p className="text-sm text-muted-foreground">
                  {t('sidebar.releaseUpToDate')}{' '}
                  <span className="font-mono">{updateCheck.version || updateCheck.latest?.version}</span>
                </p>
              ) : (
                <p className="text-sm text-muted-foreground">
                  {t('sidebar.releaseAvailable', {
                    version: updateCheck.latest?.version || updateCheck.latest?.tag || '?',
                  })}
                  {updateCheck.latest?.date && (
                    <> <span className="font-mono">({updateCheck.latest.date})</span></>
                  )}
                </p>
              )}
              {(updateCheck.latest?.assets?.length ?? 0) > 0 && (
                <div>
                  <div className="text-xs font-medium text-muted-foreground mb-1">{t('sidebar.releaseFiles')}</div>
                  <div className="max-h-56 space-y-1.5 overflow-y-auto">
                    {updateCheck.latest?.assets?.map(a => (
                      <a
                        key={a.name}
                        href={a.url}
                        target="_blank"
                        rel="noreferrer"
                        onClick={() => openBridgeExternal(a.url)}
                        className="flex items-baseline gap-2 rounded-lg border border-border/50 bg-black/30 px-3 py-2 text-xs transition-colors hover:border-primary/50 hover:bg-black/50"
                      >
                        {a.label && (
                          <span className="shrink-0 text-[10px] uppercase tracking-wide text-muted-foreground">{a.label}</span>
                        )}
                        <span className="min-w-0 break-all font-mono text-foreground">{a.name}</span>
                        {typeof a.size === 'number' && (
                          <span className="ml-auto shrink-0 font-mono text-muted-foreground">{formatReleaseMB(a.size)}</span>
                        )}
                      </a>
                    ))}
                  </div>
                </div>
              )}
              <p className="text-xs text-muted-foreground">{t('sidebar.releaseNote')}</p>
              {updateCheck.latest?.url && (
                <a
                  href={updateCheck.latest.url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={() => openBridgeExternal(updateCheck.latest!.url!)}
                  className="inline-flex items-center gap-1.5 text-xs text-primary hover:underline"
                >
                  <ExternalLink className="h-3 w-3 shrink-0" />
                  {t('sidebar.releasePage')}
                </a>
              )}
            </div>
          )}
          {updateCheck && !isRelease && updateCheck.up_to_date && (
            <p className="mt-3 text-sm text-muted-foreground">
              {t('sidebar.upToDate')} <span className="font-mono">({updateCheck.commit})</span>
            </p>
          )}
          {updateCheck && !isRelease && !updateCheck.up_to_date && (
            <div className="mt-3 space-y-3">
              {(updateCheck.ahead ?? 0) > 0 && (
                <div className="flex items-start gap-2 text-xs text-amber-600 dark:text-amber-400">
                  <AlertCircle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                  {t('sidebar.localAhead')}
                </div>
              )}
              <div>
                <div className="text-xs font-medium text-muted-foreground mb-1">{t('sidebar.changes')}</div>
                <div className="bg-black/50 rounded-lg p-3 max-h-40 overflow-y-auto border border-border/50">
                  <pre className="text-xs font-mono text-foreground whitespace-pre-wrap">
                    {updateCheck.commits?.join('\n') || '—'}
                  </pre>
                </div>
              </div>
              {updateCheck.diffstat && updateCheck.diffstat.length > 0 && (
                <div>
                  <div className="text-xs font-medium text-muted-foreground mb-1">{t('sidebar.filesChanged')}</div>
                  <div className="bg-black/50 rounded-lg p-3 max-h-24 overflow-y-auto border border-border/50">
                    <pre className="text-xs font-mono text-muted-foreground whitespace-pre-wrap">
                      {updateCheck.diffstat.join('\n')}
                    </pre>
                  </div>
                </div>
              )}
              {armed && (
                <div className="flex items-start gap-2 text-xs text-amber-600 dark:text-amber-400">
                  <AlertCircle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                  {t('sidebar.updateConfirm')}
                </div>
              )}
              <div className="flex items-center gap-2">
                <span className="text-xs text-muted-foreground font-mono">
                  {updateCheck.commit} → {updateCheck.remote_commit}
                </span>
                <div className="ml-auto flex gap-2">
                  {armed ? (
                    <>
                      <Button variant="outline" onClick={() => setArmed(false)} disabled={updating}>
                        {t('sidebar.back')}
                      </Button>
                      <Button onClick={applyUpdate} disabled={updating || (updateCheck.ahead ?? 0) > 0}>
                        <RefreshCw className={`h-3 w-3 mr-1 ${updating ? 'animate-spin' : ''}`} />
                        {updating ? t('sidebar.updating') : t('sidebar.confirmUpdate')}
                      </Button>
                    </>
                  ) : (
                    <>
                      <Button onClick={() => setArmed(true)} disabled={(updateCheck.ahead ?? 0) > 0}>
                        <RefreshCw className="h-3 w-3 mr-1" />
                        {t('sidebar.installUpdates')}
                      </Button>
                      <Button variant="outline" onClick={() => setUpdateCheck(null)}>
                        {t('sidebar.decline')}
                      </Button>
                    </>
                  )}
                </div>
              </div>
            </div>
          )}
          {rollback?.available && rollback.target && !isRelease && (
            <div className="mt-3 flex items-center gap-2 border-t border-border/50 pt-3">
              <span className="text-xs text-muted-foreground font-mono">
                {t('sidebar.rollbackPoint', {
                  sha: rollback.target.sha.slice(0, 8),
                  version: rollback.target.version || '?',
                  date: (rollback.target.date || '').slice(0, 10),
                })}
              </span>
              <Button
                variant="outline"
                size="sm"
                className="ml-auto shrink-0"
                onClick={rollbackNow}
                disabled={rollingBack || updating}
              >
                <Undo2 className={`h-3 w-3 mr-1 ${rollingBack ? 'animate-spin' : ''}`} />
                {rollingBack ? t('sidebar.rollingBack') : t('sidebar.rollback')}
              </Button>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
