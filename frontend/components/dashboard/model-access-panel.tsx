'use client';

// Model access panel (0.5.533): publish the LiteLLM gateway (:4000) as a
// tailnet Serve route and mint/revoke personal LiteLLM keys, so a friend's
// Hermes Desktop/Mobile reaches our models over
// https://<box>.<tailnet>.ts.net (serve maps 443 -> 4000) with their own key — nothing agentic
// ever runs on this machine. Plaintext keys are returned EXACTLY once at
// mint (the gateway stores hashes); revoke is instant.

import { useCallback, useEffect, useState } from 'react';
import QRCode from 'qrcode';
import { Check, Copy, KeyRound, Trash2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl, readJson } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { ServedModelSelect, type ModelOption } from '@/components/dashboard/served-model-select';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { toast } from 'sonner';

interface MaKey {
  token: string; alias: string; models: string[];
  rpm_limit?: number | null; tpm_limit?: number | null; created_at: string;
}
interface MaStatus {
  success: boolean; port: number; gateway_running: boolean;
  keys: MaKey[]; keys_error: string; tailscale_installed: boolean;
  serve_possible: boolean; serve_url: string;
  db?: { registered: boolean; running: boolean; port: number };
}

export function ModelAccessPanel() {
  const { t } = useLang();
  const [st, setSt] = useState<MaStatus | null>(null);
  const [alias, setAlias] = useState('');
  const [rpm, setRpm] = useState('');
  const [modelOptions, setModelOptions] = useState<ModelOption[]>([]);
  const [selModel, setSelModel] = useState('');  // '' = all models allowed
  const [showKey, setShowKey] = useState('');
  const [qr, setQr] = useState('');
  // Pairing links survive the one-time reveal by living in this browser's
  // localStorage (plaintext, on purpose — it is your own dashboard box, and
  // the link is exactly what you'd hand a friend). Keyed by the hashed token
  // the gateway lists; deleted the moment the key is revoked.
  const [pairs, setPairs] = useState<Record<string, string>>({});
  const [qrMap, setQrMap] = useState<Record<string, string>>({});
  const [copied, setCopied] = useState('');
  const [busy, setBusy] = useState(false);
  const [armed, setArmed] = useState('');  // two-click revoke confirm (by token)
  const labelCls = 'text-[11px] font-medium';
  const hintCls = 'text-[11px] text-muted-foreground';
  // QR + copyable pairing link, rendered under a key row or the mint reveal
  const pairBlock = (dataUrl: string, uri: string, copyId: string) => (
    <div className="flex items-center gap-2 pt-1.5">
      {dataUrl ? (
        <img src={dataUrl} alt={t('ma.pairUri')} className="h-[116px] w-[116px] shrink-0 rounded bg-white p-1" />
      ) : (
        <div className="h-[116px] w-[116px] shrink-0 animate-pulse rounded bg-muted/40" />
      )}
      <div className="min-w-0 flex-1 space-y-1">
        <div className="text-[10px] text-muted-foreground">{t('ma.pairHint')}</div>
        <div className="flex items-start gap-1">
          <code className="max-h-20 min-w-0 overflow-y-auto break-all font-mono text-[9px] text-muted-foreground select-all">{uri}</code>
          <button type="button" title={t('page.setNetCopy')}
                  className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                  onClick={() => copy(copyId, uri)}>
            {copied === copyId ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
          </button>
        </div>
      </div>
    </div>
  );
  const copy = async (id: string, text: string) => {
    if (await copyText(text)) {
      setCopied(id);
      setTimeout(() => setCopied(''), 1500);
    }
  };
  const reload = useCallback(() => {
    fetch(getApiUrl('/api/model-access/status'))
      .then(r => readJson<MaStatus>(r))
      .then(d => { if (d.success) setSt(d); })
      .catch(() => { /* backend down; panel keeps its last shape */ });
    // gateway model ids are 'svc-<service key>' (app.py gateway config); the
    // picker shows the human service names so nobody types an id by hand
    fetch(getApiUrl('/api/services'))
      .then(r => readJson<Record<string, { name?: string }>>(r))
      .then(d => setModelOptions(Object.entries(d || {})
        .map(([k, v]) => ({ id: `svc-${k}`, label: v?.name || k }))))
      .catch(() => { /* picker keeps last options */ });
  }, []);
  useEffect(() => {
    reload();
    const iv = setInterval(reload, 20000);
    return () => clearInterval(iv);
  }, [reload]);
  // Pairing link for a fresh key: the standard hermes://connect query fields
  // (url/token/label) that Hermes mobile clients already parse, plus a json=
  // payload carrying our extra fields (model default) for clients that grow
  // to read them.
  const PAIR_PREFIX = 'lm.ma.pair.';
  const buildPair = (key: string) => {
    if (!key || !st?.serve_url) return '';
    const base = st.serve_url.replace(/\/+$/, '') + '/v1';
    const label = (st.serve_url.match(/https?:\/\/([^.\/]+)/) || [])[1] || 'llm-manager';
    const payload = JSON.stringify({ v: 1, kind: 'hermes-model', url: base, token: key, label,
                                     model: selModel });
    return `hermes://connect?url=${encodeURIComponent(base)}` +
           `&token=${encodeURIComponent(key)}&label=${encodeURIComponent(label)}` +
           `&json=${encodeURIComponent(payload)}`;
  };
  useEffect(() => {
    const o: Record<string, string> = {};
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k?.startsWith(PAIR_PREFIX)) o[k.slice(PAIR_PREFIX.length)] = localStorage.getItem(k) || '';
      }
    } catch { /* private mode: pairing just won't persist */ }
    setPairs(o);
  }, []);
  // QR for the fresh reveal (pairing links under listed keys get their own
  // in qrMap, generated once and cached while the key lives)
  const shownPair = showKey ? buildPair(showKey) : '';
  useEffect(() => {
    if (!shownPair) { setQr(''); return; }
    let live = true;
    QRCode.toDataURL(shownPair, { margin: 1, width: 264 })
      .then(u => { if (live) setQr(u); })
      .catch(() => setQr(''));
    return () => { live = false; };
  }, [shownPair]);
  useEffect(() => {
    let live = true;
    for (const [h, uri] of Object.entries(pairs)) {
      if (qrMap[h]) continue;
      QRCode.toDataURL(uri, { margin: 1, width: 264 })
        .then(u => { if (live) setQrMap(m => ({ ...m, [h]: u })); })
        .catch(() => { /* row shows without its QR */ });
    }
    return () => { live = false; };
  }, [pairs, qrMap]);
  const mint = async () => {
    if (!alias.trim()) return;
    setBusy(true);
    try {
      const body: Record<string, unknown> = { alias: alias.trim() };
      const r = parseInt(rpm, 10);
      if (r > 0) body.rpm_limit = r;
      // A picked model scopes the key to exactly that model (and the pairing
      // link names it); '' leaves the key open to every served model.
      if (selModel) body.models = [selModel];
      const res = await fetch(getApiUrl('/api/model-access/key'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const d = await readJson<{ success: boolean; message?: string; key?: string; token?: string }>(res);
      if (d.success && d.key) {
        setShowKey(d.key);
        // keep the pairing link addressable after the one-time reveal
        const uri = buildPair(d.key);
        if (uri && d.token) {
          try { localStorage.setItem(PAIR_PREFIX + d.token, uri); } catch { /* nonfatal */ }
          setPairs(p => ({ ...p, [d.token as string]: uri }));
        }
        setAlias(''); setRpm('');
        toast.success(t('ma.minted'));
        reload();
      } else {
        toast.error(`${t('ma.mintFail')}: ${(d.message || '').slice(0, 160)}`);
      }
    } catch (e) {
      toast.error(`${t('ma.mintFail')}: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  const revoke = async (k: MaKey) => {
    if (armed !== k.token) { setArmed(k.token); setTimeout(() => setArmed(''), 4000); return; }
    setArmed('');
    try {
      const res = await fetch(getApiUrl('/api/model-access/key/delete'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: k.token }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) {
        toast.success(t('ma.revoked'));
        // dead key, dead pairing link
        if (pairs[k.token]) {
          try { localStorage.removeItem(PAIR_PREFIX + k.token); } catch { /* nonfatal */ }
          setPairs(p => { const n = { ...p }; delete n[k.token]; return n; });
        }
        reload();
      }
      else toast.error(`${t('ma.revokeFail')}: ${(d.message || '').slice(0, 160)}`);
    } catch (e) {
      toast.error(`${t('ma.revokeFail')}: ${(e as Error).message}`);
    }
  };
  const dbAction = async (action: 'setup' | 'start' | 'stop' | 'remove') => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/model-access/db'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) toast.success(d.message || t('ma.dbOk'));
      else toast.error(`${t('ma.dbFail')}: ${(d.message || '').slice(0, 200)}`);
      reload();
      // setup/stop/start can take the gateway a moment to bounce
      setTimeout(reload, 4000);
    } catch (e) {
      toast.error(`${t('ma.dbFail')}: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  const publish = async (enabled: boolean) => {
    if (!st) return;
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/tailscale/serve'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port: st.port, enabled }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) { toast.success(enabled ? t('page.setNetTsServed') : t('page.setNetTsRemoveOk')); }
      else toast.error(`${t('ma.pubFail')}: ${(d.message || '').slice(0, 160)}`);
      reload();
    } catch (e) {
      toast.error(`${t('ma.pubFail')}: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="py-1.5 border-b border-border">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1 text-[11px] font-medium">
          <KeyRound className="h-3.5 w-3.5" />{t('ma.title')}
        </span>
        {st && (
          <Badge variant={st.gateway_running ? 'secondary' : 'outline'}
                 className={`px-1.5 py-0 text-[10px] ${st.gateway_running ? 'text-emerald-600 dark:text-emerald-400' : ''}`}>
            {st.gateway_running ? t('ma.gwRunning') : t('ma.gwStopped')}
          </Badge>
        )}
      </div>
      {!st ? (
        <div className="mt-2 h-16 animate-pulse rounded-lg bg-muted/40" />
      ) : (
        <div className="mt-2 space-y-2">
          {!st.gateway_running ? (
            <div className={hintCls}>{t('ma.gwDown')}</div>
          ) : (
            <>
              {/* Serve route: the URL a friend pastes into Hermes' self-hosted connect */}
              {st.serve_url ? (
                <div className="flex items-start gap-1">
                  <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-foreground select-all">{st.serve_url}</code>
                  <button type="button" title={t('page.setNetCopy')}
                          className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                          onClick={() => copy('maserve', st.serve_url)}>
                    {copied === 'maserve' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                  <Button size="sm" variant="ghost" className="h-6 px-2 text-[11px]"
                          disabled={busy} onClick={() => publish(false)}>{t('ma.unpublish')}</Button>
                </div>
              ) : st.serve_possible ? (
                <div className="flex flex-wrap items-center gap-2">
                  <div className={hintCls}>{t('ma.publishHint')}</div>
                  <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                          disabled={busy} onClick={() => publish(true)}>
                    <KeyRound className="h-3 w-3" />{t('ma.publish')}
                  </Button>
                </div>
              ) : (
                <div className={hintCls}>{t('ma.noTailscale')}</div>
              )}
              {/* Keys — personal keys live in the LiteLLM key store: one small
                  loopback Postgres container, provisioned only on request. */}
              {st.db && !st.db.registered && (
                <div className="space-y-1.5">
                  <div className={hintCls}>{t('ma.dbNeed')}</div>
                  <Button size="sm" variant="outline" className="h-6 px-2 text-[11px]"
                          disabled={busy} onClick={() => dbAction('setup')}>{t('ma.dbSetup')}</Button>
                </div>
              )}
              {st.db?.registered && !st.db.running && (
                <div className="flex flex-wrap items-center gap-2">
                  <div className={hintCls}>{t('ma.dbStopped')}</div>
                  <Button size="sm" variant="outline" className="h-6 px-2 text-[11px]"
                          disabled={busy} onClick={() => dbAction('start')}>{t('ma.dbStart')}</Button>
                </div>
              )}
              {(!st.db || st.db.running) && (
                <>
              <div className="flex items-center gap-2">
                <div className={labelCls}>{t('ma.keys')}</div>
                {!!st.keys_error && <span className={hintCls}>{st.keys_error}</span>}
                {st.db?.registered && (
                  <Button size="sm" variant="ghost"
                          className={`ml-auto h-6 px-2 text-[10px] ${armed === 'rm-db' ? 'text-rose-500' : 'text-muted-foreground'}`}
                          disabled={busy}
                          onClick={() => {
                            if (armed !== 'rm-db') { setArmed('rm-db'); setTimeout(() => setArmed(''), 4000); return; }
                            setArmed(''); dbAction('remove');
                          }}>{armed === 'rm-db' ? t('ma.dbConfirmRemove') : t('ma.dbRemove')}</Button>
                )}
              </div>
              <div className="max-h-[22rem] space-y-2 overflow-y-auto pr-1">
              {st.keys.length === 0 && <div className={hintCls}>{t('ma.noKeys')}</div>}
              {st.keys.map(k => (
                <div key={k.token || k.alias} className="rounded-md border border-border bg-muted/20 px-2 py-1.5">
                  <div className="flex items-center gap-2 text-[11px]">
                    <span className="min-w-0 flex-1 truncate font-medium">{k.alias || '—'}</span>
                    <code className="font-mono text-[10px] text-muted-foreground">{(k.token || '').slice(0, 8)}…</code>
                    {typeof k.rpm_limit === 'number' && <span className="text-[10px] text-muted-foreground">{k.rpm_limit}/min</span>}
                    <Button size="sm" variant="ghost"
                            className={`h-6 gap-1 px-2 text-[11px] ${armed === k.token ? 'text-rose-500' : 'text-muted-foreground'}`}
                            onClick={() => revoke(k)}>
                      <Trash2 className="h-3 w-3" />{armed === k.token ? t('ma.confirmRevoke') : t('ma.revoke')}
                    </Button>
                  </div>
                  {pairs[k.token]
                    ? pairBlock(qrMap[k.token] || '', pairs[k.token], 'mapair-' + k.token)
                    : <div className="pt-1 text-[10px] text-muted-foreground">{t('ma.pairGone')}</div>}
                </div>
              ))}
              </div>
              {st.keys.length > 0 && <div className={hintCls}>{t('ma.tokensNote')}</div>}
              {/* One selection per line, inputs before what they feed */}
              <input type="text" value={alias} aria-label={t('ma.alias')} placeholder={t('ma.alias')}
                     onChange={e => setAlias(e.target.value.slice(0, 64))}
                     className="h-7 w-full rounded-md border border-border bg-background px-2 text-[11px]" />
              <div className="flex flex-wrap items-center gap-2">
                <input type="text" inputMode="numeric" value={rpm} aria-label={t('ma.rpm')} placeholder={t('ma.rpm')}
                       onChange={e => setRpm(e.target.value.replace(/\D/g, '').slice(0, 6))}
                       className="h-7 w-24 rounded-md border border-border bg-background px-2 text-[11px] font-mono" />
                <ServedModelSelect options={modelOptions} selected={selModel} onSelect={setSelModel} />
                <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                        disabled={busy || !alias.trim()} onClick={mint}>
                  <KeyRound className="h-3 w-3" />{t('ma.mint')}
                </Button>
              </div>
              {!!showKey && (
                <div className="rounded-md border border-emerald-500/30 bg-emerald-500/10 p-2 space-y-1">
                  <div className="flex items-start gap-1">
                    <code className="min-w-0 flex-1 break-all font-mono text-[10px] text-foreground select-all">{showKey}</code>
                    <button type="button" title={t('page.setNetCopy')}
                            className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                            onClick={() => copy('makey', showKey)}>
                      {copied === 'makey' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                    </button>
                  </div>
                  <div className="text-[10px] text-amber-600 dark:text-amber-400">{t('ma.keyOnce')}</div>
                  {!!shownPair && pairBlock(qr, shownPair, 'makey-pair')}
                </div>
              )}
                </>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
