'use client';

// Tailscale remote-access panel (rail built in 0.5.531, relocated from Settings
// into the Network card in 0.5.533): the Manager probes tailscale state and
// drives `tailscale serve` (daemon-socket call, no root) so any local port
// gets a tailnet-only https://<machine>.<tailnet>.ts.net (443 -> local port) URL — the
// access shape the official Hermes mobile/desktop apps connect to. Installing
// the daemon needs root, so that part stays copy-paste commands.

import { useCallback, useEffect, useState } from 'react';
import { Check, Copy, Globe, Lock, RefreshCw, Trash2, X } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl, readJson } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { openWebUI } from '@/lib/open-webui';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { CardSection, useSectionOpen } from './card-section';
import { toast } from 'sonner';

export interface TsRoute { url: string; port: string; target: string }
export interface TsStatus {
  success: boolean; installed: boolean; daemon: string; logged_in: boolean;
  backend: string; tailnet_host: string; tailscale_ips: string[];
  serve: TsRoute[]; serve_possible: boolean; setup_commands: string[]; fw_rules: string[];
}

export function TailscalePanel() {
  const { t } = useLang();
  const [ts, setTs] = useState<TsStatus | null>(null);
  // 0.5.556: the Serve rail is one named section of the Network card and its
  // open/closed choice is remembered (was a throwaway useState + outline Button).
  const [open, setOpen] = useSectionOpen('netServe', false);
  const [port, setPort] = useState('9120');
  const [busy, setBusy] = useState(false);
  const [approval, setApproval] = useState('');
  const [copied, setCopied] = useState('');
  const [auth, setAuth] = useState<{ token_set: boolean; source: string; dashboard_port: number; chat_pw_set: boolean } | null>(null);
  const [pwOpen, setPwOpen] = useState(false);
  const [pw1, setPw1] = useState('');
  const [pw2, setPw2] = useState('');
  const [pwErr, setPwErr] = useState('');
  const [pwPair, setPwPair] = useState('');
  const [pwPending, setPwPending] = useState<number | null>(null);
  const labelCls = 'text-[11px] font-medium';
  const hintCls = 'text-[11px] text-muted-foreground';
  const copy = async (id: string, text: string) => {
    if (await copyText(text)) {
      setCopied(id);
      setTimeout(() => setCopied(''), 1500);
    }
  };
  const reload = useCallback(() => {
    fetch(getApiUrl('/api/tailscale/status'))
      .then(r => readJson<TsStatus>(r))
      .then(d => { if (d.success) setTs(d); })
      .catch(() => { /* tailscale absent anyway; panel renders the not-installed path */ });
    fetch(getApiUrl('/api/auth/status'))
      .then(r => readJson<{ success: boolean; token_set: boolean; source: string; dashboard_port: number; chat_pw_set?: boolean }>(r))
      .then(d => { if (d.success) setAuth({ token_set: d.token_set, source: d.source, dashboard_port: d.dashboard_port, chat_pw_set: !!d.chat_pw_set }); })
      .catch(() => { /* password row just stays blank */ });
  }, []);
  useEffect(() => { reload(); }, [reload]);
  const savePw = async () => {
    if (pw1.length < 8) { setPwErr(t('page.setNetPwShort')); return; }
    if (pw1 !== pw2) { setPwErr(t('page.setNetPwMismatch')); return; }
    setPwErr(''); setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/auth/set-token'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: pw1 }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) {
        toast.success(t('page.setNetPwSaved'));
        setPwPair(`${window.location.origin}/?token=${pw1}`);
        reload();
        if (pwPending != null) {
          const p = pwPending; setPwPending(null);
          setTimeout(() => { setBusy(false); serve(p, true); }, 300);
          return;
        }
      } else {
        setPwErr((d.message || '').slice(0, 160));
      }
    } catch (e) {
      setPwErr((e as Error).message);
    }
    setBusy(false);
  };
  const clearPw = async () => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/auth/clear-token'), { method: 'POST' });
      const d = await readJson<{ success: boolean }>(res);
      if (d.success) { toast.success(t('page.setNetPwCleared')); reload(); }
    } catch { /* toast noise unnecessary */ }
    setBusy(false);
  };
  const genPw = () => {
    const b = new Uint8Array(15);
    crypto.getRandomValues(b);
    setPw1(btoa(String.fromCharCode(...b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''));
    setPw2(''); setPwErr('');
  };
  const serve = async (p: number | null, enabled: boolean, url?: string) => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/tailscale/serve'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        // removal addresses a route by its exact URL (bare 443 routes carry
        // no port string); additions address it by backend port
        body: JSON.stringify(url ? { url, enabled } : { port: p, enabled }),
      });
      const d = await readJson<{ success: boolean; message?: string; approval_url?: string; code?: string }>(res);
      if (d.code === 'password_required') {
        // backend refuses to publish the dashboard without a network
        // password: collect one here, then retry the serve automatically.
        setPwPending(p); setPwErr(''); setPwPair(''); setPw1(''); setPw2(''); setPwOpen(true);
      } else if (!d.success) {
        setApproval(d.approval_url || '');
        toast.error(`${t('page.setNetTsServeFail')}: ${(d.message || '').slice(0, 160)}`);
      } else {
        setApproval('');
        toast.success(enabled ? t('page.setNetTsServed') : t('page.setNetTsRemoveOk'));
      }
      reload();
    } catch (e) {
      toast.error(`${t('page.setNetTsServeFail')}: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  return (
    <CardSection
      icon={<Globe className="h-3.5 w-3.5" />}
      title={t('page.setNetTs')}
      badges={ts ? (
        <Badge variant={ts.logged_in ? 'secondary' : 'outline'} className="px-1.5 py-0 text-[10px]">
          {ts.logged_in ? (ts.tailnet_host || t('page.setNetTsOn')) : t('page.setNetTsOff')}
        </Badge>
      ) : null}
      open={open}
      onToggle={() => setOpen(v => !v)}
    >
      {ts ? (
        <div className="mt-2 space-y-2.5 rounded-lg border border-border/60 bg-muted/30 p-3">
          {!ts.installed ? (
            <>
              <div className={hintCls}>{t('page.setNetTsNot')}</div>
              {ts.setup_commands.map((c, i) => (
                <div key={i} className="flex items-start gap-1">
                  <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">{c}</code>
                  <button type="button" title={t('page.setNetCopy')}
                          className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                          onClick={() => copy(`ts${i}`, c)}>
                    {copied === `ts${i}` ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                </div>
              ))}
              <button type="button" className={`${hintCls} underline`} onClick={reload}>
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
                          onClick={() => copy('tshost', 'https://' + ts.tailnet_host)}>
                    {copied === 'tshost' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                </div>
              ) : (
                <div className="space-y-1">
                  <div className={hintCls}>{t('page.setNetTsLogin')}</div>
                  <div className="flex items-start gap-1">
                    <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">tailscale up</code>
                    <button type="button" title={t('page.setNetCopy')}
                            className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                            onClick={() => copy('tsup', 'tailscale up')}>
                      {copied === 'tsup' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                    </button>
                  </div>
                  <div className={hintCls}>{t('page.setNetTsOperator')}</div>
                </div>
              )}
              {ts.fw_rules.length > 0 && (
                <div className="space-y-1">
                  <div className={hintCls}>{t('page.setNetTsFw')}</div>
                  {ts.fw_rules.map((c, i) => (
                    <div key={i} className="flex items-start gap-1">
                      <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-muted-foreground select-all">{c}</code>
                      <button type="button" title={t('page.setNetCopy')}
                              className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                              onClick={() => copy(`tsfw${i}`, c)}>
                        {copied === `tsfw${i}` ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                      </button>
                    </div>
                  ))}
                </div>
              )}
              <div className="flex flex-wrap items-center gap-2">
                <div className={labelCls}>{t('page.setNetPw')}</div>
                <Badge variant={auth?.token_set || auth?.chat_pw_set ? 'secondary' : 'outline'}
                       className="px-1.5 py-0 text-[10px]">
                  {auth?.token_set ? t('page.setNetPwOn')
                                   : auth?.chat_pw_set ? t('page.setNetPwByChat')
                                   : t('page.setNetPwOff')}
                </Badge>
                {auth?.source === 'env' ? (
                  <span className={hintCls}>{t('page.setNetPwEnv')}</span>
                ) : (
                  <>
                    <Button size="sm" variant="ghost" className="h-6 gap-1 px-2 text-[11px] text-muted-foreground"
                            onClick={() => { setPwErr(''); setPwPair(''); setPw1(''); setPw2(''); setPwPending(null); setPwOpen(true); }}>
                      <Lock className="h-3 w-3" />
                      {auth?.token_set ? t('page.setNetPwChange') : t('page.setNetPwSet')}
                    </Button>
                    {!!auth?.token_set && (
                      <Button size="sm" variant="ghost"
                              className="h-6 px-2 text-[11px] text-muted-foreground hover:text-rose-500"
                              disabled={busy} onClick={clearPw}>{t('page.setNetPwClear')}</Button>
                    )}
                  </>
                )}
              </div>
              {auth?.chat_pw_set && (
                <div className={`${hintCls} max-w-[60ch]`}>
                  {auth?.token_set ? t('page.setNetPwChatAlso') : t('page.setNetPwChatNote')}
                </div>
              )}
              {!auth?.token_set && !auth?.chat_pw_set && (
                <div className={hintCls}>{t('page.setNetPwHint')}</div>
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
                          onClick={() => copy(r.url, r.url)}>
                    {copied === r.url ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                  <button type="button" title={t('page.setNetTsRemove')} disabled={busy}
                          className="shrink-0 rounded p-1 text-muted-foreground hover:text-rose-500 disabled:opacity-40"
                          onClick={() => serve(null, false, r.url)}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
              {ts.serve_possible && (
                <div className="flex flex-wrap items-center gap-2">
                  <div className={labelCls}>{t('page.setNetTsAdd')}</div>
                  <input type="text" inputMode="numeric" value={port} aria-label={t('page.setNetTsAdd')}
                         onChange={e => setPort(e.target.value.replace(/\D/g, '').slice(0, 5))}
                         className="h-7 w-20 rounded-md border border-border bg-background px-2 text-[11px] font-mono" />
                  <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                          disabled={busy || !port} onClick={() => serve(parseInt(port, 10), true)}>
                    <RefreshCw className={`h-3 w-3 ${busy ? 'animate-spin' : ''}`} />
                    {t('page.setNetTsServe')}
                  </Button>
                  {!!auth?.dashboard_port && (
                    <Button size="sm" variant="outline" className="h-7 px-2 text-[11px]"
                            disabled={busy} onClick={() => serve(auth.dashboard_port, true)}>
                      {t('page.setNetPwDash')}
                    </Button>
                  )}
                </div>
              )}
              {!!approval && (
                <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                        onClick={() => openWebUI(approval)}>
                  <Globe className="h-3 w-3" /> {t('page.setNetTsCert')}
                </Button>
              )}
              <div className={hintCls}>{t('page.setNetTsWarn')}</div>
              {pwOpen && (
                <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
                     onClick={() => setPwOpen(false)}>
                  <div className="w-[440px] max-w-full space-y-2 rounded-lg border border-border bg-card p-3 shadow-xl"
                       onClick={e => e.stopPropagation()}>
                    <div className="flex items-center gap-2">
                      <Lock className="h-4 w-4 shrink-0 text-muted-foreground" />
                      <span className="min-w-0 flex-1 truncate text-[12px] font-medium">{t('page.setNetPwTitle')}</span>
                      <button type="button" title={t('ma.pairClose')}
                              className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                              onClick={() => setPwOpen(false)}>
                        <X className="h-4 w-4" />
                      </button>
                    </div>
                    {pwPair ? (
                      <>
                        <div className={hintCls}>{t('page.setNetPwPairHint')}</div>
                        <div className="flex items-start gap-1">
                          <code className="min-w-0 flex-1 break-all rounded-md bg-muted/30 p-2 font-mono text-[10px] select-all">{pwPair}</code>
                          <button type="button" title={t('page.setNetCopy')}
                                  className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                                  onClick={() => copy('pair', pwPair)}>
                            {copied === 'pair' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                      </>
                    ) : (
                      <>
                        <input type="password" value={pw1} aria-label={t('page.setNetPwNew')} placeholder={t('page.setNetPwNew')}
                               onChange={e => { setPw1(e.target.value); setPwErr(''); }}
                               className="h-7 w-full rounded-md border border-border bg-background px-2 text-[11px]" />
                        <input type="password" value={pw2} aria-label={t('page.setNetPwConfirm')} placeholder={t('page.setNetPwConfirm')}
                               onChange={e => { setPw2(e.target.value); setPwErr(''); }}
                               className="h-7 w-full rounded-md border border-border bg-background px-2 text-[11px]" />
                        <div className="flex items-center gap-2">
                          <Button size="sm" variant="outline" className="h-7 px-2 text-[11px]" onClick={genPw}>
                            {t('page.setNetPwGen')}
                          </Button>
                          <Button size="sm" variant="default" className="h-7 px-2 text-[11px]"
                                  disabled={busy || !pw1} onClick={savePw}>
                            {t('page.setNetPwSave')}
                          </Button>
                        </div>
                        {!!pwErr && <div className="text-[11px] text-rose-500">{pwErr}</div>}
                        <div className={hintCls}>{t('page.setNetPwNote')}</div>
                        <div className={hintCls}>{t('page.setNetPwAlt')}</div>
                      </>
                    )}
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      ) : (
        <div className="mt-2 h-24 animate-pulse rounded-lg bg-muted/40" />
      )}
    </CardSection>
  );
}
