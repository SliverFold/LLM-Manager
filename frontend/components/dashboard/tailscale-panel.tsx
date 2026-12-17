'use client';

// Tailscale remote-access panel (rail built in 0.5.531, relocated from Settings
// into the Network card in 0.5.533): the Manager probes tailscale state and
// drives `tailscale serve` (daemon-socket call, no root) so any local port
// gets a tailnet-only https://<machine>.<tailnet>.ts.net (443 -> local port) URL — the
// access shape the official Hermes mobile/desktop apps connect to. Installing
// the daemon needs root, so that part stays copy-paste commands.

import { useCallback, useEffect, useState } from 'react';
import { Check, Copy, Globe, RefreshCw, Trash2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl, readJson } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { openWebUI } from '@/lib/open-webui';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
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
  const [open, setOpen] = useState(false);
  const [port, setPort] = useState('9120');
  const [busy, setBusy] = useState(false);
  const [approval, setApproval] = useState('');
  const [copied, setCopied] = useState('');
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
  }, []);
  useEffect(() => { reload(); }, [reload]);
  const serve = async (p: number, enabled: boolean) => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/tailscale/serve'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port: p, enabled }),
      });
      const d = await readJson<{ success: boolean; message?: string; approval_url?: string }>(res);
      if (!d.success) {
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
    <div className="py-1.5 border-b border-border">
      <Button size="sm" variant="outline" onClick={() => setOpen(o => !o)}
              className="h-7 gap-1 px-2 text-[11px]">
        <Globe className="h-3 w-3" />
        {t('page.setNetTs')}
        {ts && (
          <Badge variant={ts.logged_in ? 'secondary' : 'outline'} className="ml-1 px-1.5 py-0 text-[10px]">
            {ts.logged_in ? (ts.tailnet_host || t('page.setNetTsOn')) : t('page.setNetTsOff')}
          </Badge>
        )}
      </Button>
      {open && (ts ? (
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
                  <button type="button" title={t('page.setNetTsRemove')} disabled={busy || !r.port}
                          className="shrink-0 rounded p-1 text-muted-foreground hover:text-rose-500 disabled:opacity-40"
                          onClick={() => serve(parseInt(r.port || '0', 10), false)}>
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
                </div>
              )}
              {!!approval && (
                <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                        onClick={() => openWebUI(approval)}>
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
  );
}
