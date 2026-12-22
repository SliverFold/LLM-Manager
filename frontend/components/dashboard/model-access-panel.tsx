'use client';

// Model access panel (0.5.533): publish the LiteLLM gateway (:4000) as a
// tailnet Serve route and mint/revoke personal LiteLLM keys, so a friend's
// Hermes Desktop/Mobile reaches our models over
// https://<box>.<tailnet>.ts.net (serve maps 443 -> 4000) with their own key — nothing agentic
// ever runs on this machine. Plaintext keys are returned EXACTLY once at
// mint (the gateway stores hashes); revoke is instant.

import { useCallback, useEffect, useState } from 'react';
import QRCode from 'qrcode';
import { Check, Copy, KeyRound, QrCode, Trash2, X } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl, readJson } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { ServedModelSelect, chatModelSub, type ModelOption, type ServedModelRow } from '@/components/dashboard/served-model-select';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { CardSection, useSectionOpen } from './card-section';
import { toast } from 'sonner';

interface MaKey {
  token: string; alias: string; models: string[];
  rpm_limit?: number | null; tpm_limit?: number | null; created_at: string;
  pair_uri?: string;  // built server-side from the stored mint record
}
interface MaStatus {
  success: boolean; port: number; gateway_running: boolean;
  keys: MaKey[]; keys_error: string; tailscale_installed: boolean;
  serve_possible: boolean; serve_url: string;
  // tailnet URL of the Hermes webapp chat route (serve target :9120); the QR
  // encodes this so a phone camera opens chat directly ('' = not served).
  chat_url?: string;
  db?: { registered: boolean; running: boolean; port: number };
  // 0.5.569: what the RUNNING proxy is actually routing, and whether the last
  // automatic refresh failed. 'stale' = the gateway is serving a table the cast
  // no longer matches (a dead local route falls through to the cloud chain).
  route_sync?: { action: string; at: number; reason: string; pending: boolean;
                 local: string[]; cloud: string[]; stale: boolean };
  // 0.5.625: why the gateway is up (or politely not up). Friends and paired
  // devices are the demand: their only model endpoint is this rail.
  keepalive?: { demand: boolean; reason: string; suppressed: boolean;
                fails: number; attempts: number; cooldown_s: number;
                listening: boolean };
}

interface FriendRow {
  id: string; name: string; viking_user: string;
  models: string[]; rpm: number | null; created: string; has_key: boolean;
}

export function ModelAccessPanel() {
  const { t } = useLang();
  const [st, setSt] = useState<MaStatus | null>(null);
  // 0.5.556: named, collapsible section of the Network card (was always open
  // with no header affordance); default open because keys are this card's work.
  const [open, setOpen] = useSectionOpen('netKeys', true);
  const [alias, setAlias] = useState('');
  const [rpm, setRpm] = useState('');
  const [modelOptions, setModelOptions] = useState<ModelOption[]>([]);
  const [selModel, setSelModel] = useState('');  // '' = all models allowed
  const [showKey, setShowKey] = useState('');
  const [revealPair, setRevealPair] = useState('');
  const [qr, setQr] = useState('');
  // Which key's pairing popup is open ('' = none, 'mint' = just-minted reveal).
  // Pairing records live in the Manager itself (data dir, 0600, never
  // auto-deleted), so every listed key carries its pair_uri — the popup is
  // re-openable forever, from any browser, after any restart.
  const [pairOpen, setPairOpen] = useState('');
  const [copied, setCopied] = useState('');
  const [busy, setBusy] = useState(false);
  const [armed, setArmed] = useState('');  // two-click revoke confirm (by token)
  const labelCls = 'text-[11px] font-medium';
  const hintCls = 'text-[11px] text-muted-foreground';
  const copy = async (id: string, text: string) => {
    if (await copyText(text)) {
      setCopied(id);
      setTimeout(() => setCopied(''), 1500);
    }
  };
  const [friends, setFriends] = useState<FriendRow[]>([]);
  const [fName, setFName] = useState('');
  const [fRpm, setFRpm] = useState('');
  const [scriptOpen, setScriptOpen] = useState('');
  const [scriptText, setScriptText] = useState('');
  // Which machine the FRIEND runs, not the machine this page is open in: the
  // Manager can sit on Linux while the friend is the Windows box. A bash script
  // on that box cannot even start, so the choice is part of the UI, not a nicety.
  const [scriptPlatform, setScriptPlatform] = useState<'unix' | 'windows'>('unix');
  // Fetch URLs for the script (0.5.567): a friend at their own machine often has
  // nothing to paste into, so the dialog also offers one line they can type.
  const [dlUrls, setDlUrls] = useState<{ windows?: string; linux?: string }>({});
  const refreshFriends = useCallback(() => {
    fetch(getApiUrl('/api/model-access/friends'))
      .then(r => readJson<{ success: boolean; friends?: FriendRow[] }>(r))
      .then(d => { if (d.success) setFriends(d.friends || []); })
      .catch(() => { /* friends list keeps its last shape */ });
  }, []);
  const mintFriend = async () => {
    if (!fName.trim()) return;
    setBusy(true);
    try {
      const body: Record<string, unknown> = { name: fName.trim() };
      const r = parseInt(fRpm, 10);
      body.rpm = r > 0 ? r : 30;
      if (selModel) body.models = [selModel];
      const res = await fetch(getApiUrl('/api/model-access/friend'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const d = await readJson<{ success: boolean; message?: string; script?: string; friend?: { id: string }; dl_urls?: { windows?: string; linux?: string } }>(res);
      if (d.success) {
        toast.success(t('ma.frMinted'));
        setFName(''); setFRpm('');
        refreshFriends();
        if (d.script) {
          setScriptText(d.script);
          setDlUrls(d.dl_urls || {});
          const fid = d.friend?.id || 'new';
          setScriptOpen(fid);
          if (scriptPlatform === 'windows' && fid !== 'new') {
            // The mint hands back the bash script; swap it for the one this user
            // last chose rather than showing a script their box cannot run.
            await fetchScript(fid, 'windows');
          }
        }
      } else {
        toast.error(`${t('ma.frMintFail')}: ${(d.message || '').slice(0, 160)}`);
      }
    } catch (e) {
      toast.error(`${t('ma.frMintFail')}: ${(e as Error).message}`);
    }
    setBusy(false);
  };
  const revokeFriend = async (f: FriendRow) => {
    if (armed !== f.id) { setArmed(f.id); setTimeout(() => setArmed(''), 4000); return; }
    setArmed(''); setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/model-access/friend/revoke'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: f.id }),
      });
      const d = await readJson<{ success: boolean; message?: string }>(res);
      if (d.success) { toast.success(t('ma.revoked')); refreshFriends(); }
      else toast.error(`${t('ma.revokeFail')}: ${(d.message || '').slice(0, 160)}`);
    } catch (e) {
      toast.error(`${t('ma.revokeFail')}: ${(e as Error).message}`);
    }
    setBusy(false);
  };
  const showScript = async (id: string) => {
    setBusy(true);
    try {
      const res = await fetch(getApiUrl(`/api/model-access/friend/script?id=${encodeURIComponent(id)}`));
      const d = await readJson<{ success: boolean; script?: string; dl_urls?: { windows?: string; linux?: string } }>(res);
      if (d.success && d.script) {
        setScriptText(d.script); setScriptOpen(id); setDlUrls(d.dl_urls || {});
        // The last choice is remembered across openings, so honour it here too.
        if (scriptPlatform === 'windows') await fetchScript(id, 'windows');
      }
    } catch { /* modal simply does not open */ }
    setBusy(false);
  };
  const fetchScript = async (id: string, platform: string) => {
    try {
      const res = await fetch(getApiUrl(`/api/model-access/friend/script?id=${encodeURIComponent(id)}&platform=${platform}`));
      const d = await readJson<{ success: boolean; script?: string }>(res);
      if (d.success && d.script) setScriptText(d.script);
    } catch { /* keep the script already on screen */ }
  };
  const switchScriptPlatform = (p: 'unix' | 'windows') => {
    if (p === scriptPlatform) return;
    setScriptPlatform(p);
    // 'new' means a mint whose id never came back; there is nothing to re-fetch,
    // and the bash text on screen matches the reset choice below.
    if (scriptOpen && scriptOpen !== 'new') void fetchScript(scriptOpen, p);
  };
  const reload = useCallback(() => {
    refreshFriends();
    fetch(getApiUrl('/api/model-access/status'))
      .then(r => readJson<MaStatus>(r))
      .then(d => { if (d.success) setSt(d); })
      .catch(() => { /* backend down; panel keeps its last shape */ });
    // 0.5.572: the picker lists what the gateway is actually publishing right
    // now, readable names with the quant/served-file/port one glance away
    // (/api/chat/models). What a scoped key SENDS stays the internal 'svc-<key>'
    // name — keys and setup scripts already out there spell it, and the backend
    // expands a key's allowlist to both names anyway. Running routes come first
    // and saved-but-stopped cards follow (marked stopped, not silently missing),
    // so the picker and the QR popup default (modelOptions[0]) stay on a live
    // model.
    const legacyOptions = () => {
      // Pre-0.5.572 source, kept as a fallback so the picker never goes empty
      // when /api/chat/models is missing (a backend predating the endpoint) or
      // fails — an empty picker reads as a bug.
      fetch(getApiUrl('/api/services'))
        .then(r => readJson<Record<string, { name?: string; status?: string }>>(r))
        .then(d => setModelOptions(
          Object.entries(d || {})
            .sort(([, a], [, b]) =>
              (a?.status === 'running' ? 0 : 1) - (b?.status === 'running' ? 0 : 1))
            .map(([k, v]) => ({
              id: `svc-${k}`,
              label: (v?.name || k) + (v?.status === 'running' ? ' · running' : ''),
            }))))
        .catch(() => { /* picker keeps last options */ });
    };
    fetch(getApiUrl('/api/chat/models'))
      .then(r => readJson<{ success: boolean; models?: ServedModelRow[]; stopped?: ServedModelRow[] }>(r))
      .then(d => {
        if (!d.success || (!(d.models || []).length && !(d.stopped || []).length)) {
          legacyOptions();
          return;
        }
        setModelOptions([
          ...(d.models || []).map(m => ({
            id: m.internal || m.id,
            label: m.label || m.id,
            sub: chatModelSub(m),
          })),
          ...(d.stopped || []).map(m => ({
            id: m.internal || m.id,
            label: m.label || m.card || m.id,
            sub: [chatModelSub(m), t('model.stopped')].filter(Boolean).join(' · '),
          })),
        ]);
      })
      .catch(legacyOptions);
  }, [refreshFriends, t]);
  useEffect(() => {
    reload();
    const iv = setInterval(reload, 20000);
    return () => clearInterval(iv);
  }, [reload]);
  // QR for the open popup only — nothing renders until a QR button is clicked.
  // 0.5.551: the QR encodes the tailnet CHAT URL (camera snap -> tap -> chat
  // sign-in), which is what phones actually want; the hermes:// pairing link
  // stays available via the copy row under the fields, and if chat isn't
  // served the QR falls back to the pairing payload so it never goes blank.
  const pairUri = pairOpen === 'mint'
    ? revealPair
    : ((st?.keys.find(k => k.token === pairOpen) || {}).pair_uri || '');
  const qrPayload = (st?.chat_url || '') || pairUri;
  useEffect(() => {
    if (!qrPayload) { setQr(''); return; }
    let live = true;
    QRCode.toDataURL(qrPayload, { margin: 1, width: 264 })
      .then(u => { if (live) setQr(u); })
      .catch(() => setQr(''));
    return () => { live = false; }
  }, [qrPayload]);
  // The link is a bag of query fields; every client that matters (custom
  // providers in chat apps, Hermes config) wants them separately: endpoint,
  // key, model — so the popup unpacks them into individually copyable rows.
  const pairFields = (() => {
    if (!pairUri) return null;
    const p = new URLSearchParams(pairUri.slice(pairUri.indexOf('?') + 1));
    let model = '';
    try { model = String(JSON.parse(p.get('json') || '{}').model || ''); } catch { /* any */ }
    if (!model) {
      const ms = (st?.keys.find(k => k.token === pairOpen) || {}).models;
      model = (ms && ms.length && !ms.includes('*'))
        ? ms.join(', ')
        : (modelOptions[0]?.id || '');  // unrestricted key: offer a real id to paste
    }
    return { url: p.get('url') || '', key: p.get('token') || '', model };
  })();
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
      const d = await readJson<{ success: boolean; message?: string; key?: string; token?: string;
                                 pair_uri?: string }>(res);
      if (d.success && d.key) {
        setShowKey(d.key);
        setRevealPair(d.pair_uri || '');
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
        toast.success(t('ma.revoked'));  // the stored pairing record stays — kept forever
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
    <CardSection
      icon={<KeyRound className="h-3.5 w-3.5" />}
      title={t('ma.title')}
      badges={st ? (
        <Badge variant={st.gateway_running ? 'secondary' : 'outline'}
               className={`px-1.5 py-0 text-[10px] ${st.gateway_running ? 'text-emerald-600 dark:text-emerald-400' : ''}`}>
          {st.gateway_running ? t('ma.gwRunning') : t('ma.gwStopped')}
        </Badge>
      ) : null}
      open={open}
      onToggle={() => setOpen(v => !v)}
    >
      {!st ? (
        <div className="mt-2 h-16 animate-pulse rounded-lg bg-muted/40" />
      ) : (
        <div className="mt-2 space-y-2">
          {!st.gateway_running ? (
            <div className="space-y-1.5">
              <div className={hintCls}>{t('ma.gwDown')}</div>
              {/* 0.5.569/0.5.625: with demand on the rail this state is
                  temporary — the watchdog brings the proxy back on its own.
                  With no demand it is deliberate: nothing local routes
                  through :4000, so it stays off and keeps its RAM. */}
              {st.keepalive?.demand ? (
                <div className={hintCls}>
                  {st.keepalive.suppressed
                    ? t('ma.railHeld')
                    : t('ma.railWake', { reason: st.keepalive.reason })}
                </div>
              ) : st.keepalive ? (
                <div className={hintCls}>{t('ma.railOff')}</div>
              ) : null}
            </div>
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
              {/* 0.5.569: the route table decides what a friend's key can
                  actually reach, and it now follows Start/Stop on its own —
                  the card shows the result, and says so out loud if a refresh
                  ever fails (a route left on a stopped port does not just
                  error, it falls through to the cloud chain). */}
              {!!st.route_sync && (st.route_sync.local.length || st.route_sync.cloud.length) ? (
                <div className={hintCls}>
                  {t('ma.routesNow', { local: st.route_sync.local.length,
                                       cloud: st.route_sync.cloud.length })}
                </div>
              ) : null}
              {/* ...and, when it is up, for whom. Cheap honesty: the proxy is
                  the only path a friend or a paired phone has to a model. */}
              {st.keepalive?.demand ? (
                <div className={hintCls}>
                  {t('ma.railKept', { reason: st.keepalive.reason })}
                </div>
              ) : null}
              {st.route_sync?.stale && (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-600 dark:text-amber-400">
                  {t('ma.routesStale')}
                </div>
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
              <div className="max-h-[22rem] space-y-1.5 overflow-y-auto pr-1">
              {st.keys.length === 0 && <div className={hintCls}>{t('ma.noKeys')}</div>}
              {st.keys.map(k => (
                <div key={k.token || k.alias} className="flex items-center gap-2 rounded-md border border-border bg-muted/20 px-2 py-1 text-[11px]">
                  <span className="min-w-0 flex-1 truncate font-medium">{k.alias || '—'}</span>
                  <code className="font-mono text-[10px] text-muted-foreground">{(k.token || '').slice(0, 8)}…</code>
                  {typeof k.rpm_limit === 'number' && <span className="text-[10px] text-muted-foreground">{k.rpm_limit}/min</span>}
                  {!!k.pair_uri && (
                    <Button size="sm" variant="ghost" title={t('ma.pairUri')}
                            className="h-6 gap-1 px-2 text-[11px] text-muted-foreground"
                            onClick={() => setPairOpen(k.token)}>
                      <QrCode className="h-3 w-3" />{t('ma.qrBtn')}
                    </Button>
                  )}
                  <Button size="sm" variant="ghost"
                          className={`h-6 gap-1 px-2 text-[11px] ${armed === k.token ? 'text-rose-500' : 'text-muted-foreground'}`}
                          onClick={() => revoke(k)}>
                    <Trash2 className="h-3 w-3" />{armed === k.token ? t('ma.confirmRevoke') : t('ma.revoke')}
                  </Button>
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
                  {!!revealPair && (
                    <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                            onClick={() => setPairOpen('mint')}>
                      <QrCode className="h-3 w-3" />{t('ma.qrBtn')}
                    </Button>
                  )}
                </div>
              )}
              {/* Friends: full Hermes on THEIR box — one click mints model key +
                  Viking account and pops the setup script to send them. */}
              <div className="mt-2 border-t border-border pt-2">
                <div className={labelCls}>{t('ma.frTitle')}</div>
                <div className="mt-1 max-h-[12rem] space-y-1.5 overflow-y-auto pr-1">
                  {friends.length === 0 && <div className={hintCls}>{t('ma.frNone')}</div>}
                  {friends.map(f => (
                    <div key={f.id} className="flex items-center gap-2 rounded-md border border-border bg-muted/20 px-2 py-1 text-[11px]">
                      <span className="min-w-0 flex-1 truncate font-medium">{f.name}</span>
                      <code className="font-mono text-[10px] text-muted-foreground">{f.viking_user}</code>
                      {!!f.rpm && <span className="text-[10px] text-muted-foreground">{f.rpm}/min</span>}
                      <Button size="sm" variant="ghost" title={t('ma.frSetup')}
                              className="h-6 gap-1 px-2 text-[11px] text-muted-foreground"
                              onClick={() => showScript(f.id)}>
                        <Copy className="h-3 w-3" />{t('ma.frSetup')}
                      </Button>
                      <Button size="sm" variant="ghost"
                              className={`h-6 gap-1 px-2 text-[11px] ${armed === f.id ? 'text-rose-500' : 'text-muted-foreground'}`}
                              onClick={() => revokeFriend(f)}>
                        <Trash2 className="h-3 w-3" />{armed === f.id ? t('ma.confirmRevoke') : t('ma.revoke')}
                      </Button>
                    </div>
                  ))}
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-2">
                  <input type="text" value={fName} aria-label={t('ma.frName')} placeholder={t('ma.frName')}
                         onChange={e => setFName(e.target.value.slice(0, 48))}
                         className="h-7 min-w-0 flex-1 rounded-md border border-border bg-background px-2 text-[11px]" />
                  <input type="text" inputMode="numeric" value={fRpm} aria-label={t('ma.rpm')} placeholder={t('ma.rpm')}
                         onChange={e => setFRpm(e.target.value.replace(/\D/g, '').slice(0, 6))}
                         className="h-7 w-24 rounded-md border border-border bg-background px-2 text-[11px] font-mono" />
                  <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]"
                          disabled={busy || !fName.trim()} onClick={mintFriend}>
                    <KeyRound className="h-3 w-3" />{t('ma.frMint')}
                  </Button>
                </div>
                <div className={hintCls}>{t('ma.frHint')}</div>
              </div>
                </>
              )}
            </>
          )}
        </div>
      )}
      {scriptOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
             onClick={() => setScriptOpen('')}>
          <div className="w-[560px] max-w-full space-y-2 rounded-lg border border-border bg-card p-3 shadow-xl"
               onClick={e => e.stopPropagation()}>
            <div className="flex items-center gap-2">
              <KeyRound className="h-4 w-4 shrink-0 text-muted-foreground" />
              <span className="min-w-0 flex-1 truncate text-[12px] font-medium">{t('ma.frScriptTitle')}</span>
              <button type="button" title={t('ma.pairClose')}
                      className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                      onClick={() => setScriptOpen('')}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{t('ma.frScriptOs')}</span>
              {(['unix', 'windows'] as const).map(p => (
                <button key={p} type="button" onClick={() => switchScriptPlatform(p)}
                        className={`h-6 rounded-md border px-2 text-[11px] ${scriptPlatform === p ? 'border-foreground bg-muted text-foreground' : 'border-border text-muted-foreground hover:text-foreground'}`}>
                  {p === 'unix' ? t('ma.frScriptUnix') : t('ma.frScriptWin')}
                </button>
              ))}
            </div>
            {(() => {
              // The one line a friend types when their machine has nothing to
              // paste into (0.5.567). The token in that URL hands out their model
              // key, so the warning is part of the feature, not fine print.
              const u = scriptPlatform === 'windows' ? dlUrls.windows : dlUrls.linux;
              if (!u) return null;
              const line = scriptPlatform === 'windows' ? `iex (irm ${u})` : `curl -fsSL ${u} | bash`;
              return (
                <div className="min-w-0 space-y-1">
                  <div className="min-w-0 text-[10px] uppercase tracking-wide text-muted-foreground">{t('ma.frTypeLine')}</div>
                  <div className="flex items-center gap-2">
                    <code className="min-w-0 flex-1 break-all rounded-md bg-muted/30 p-2 font-mono text-[10px] leading-snug">{line}</code>
                    <Button size="sm" variant="outline" className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                            onClick={() => copy('frdl', line)}>
                      {copied === 'frdl' ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}{t('ma.frCopy')}
                    </Button>
                  </div>
                  <div className="min-w-0 text-[10px] text-muted-foreground">{t('ma.frLinkWarn')}</div>
                </div>
              );
            })()}
            <pre className="max-h-[46vh] select-all overflow-auto whitespace-pre-wrap break-all rounded-md bg-muted/30 p-2 font-mono text-[10px] leading-snug">{scriptText}</pre>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="outline" className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                      onClick={() => copy('frs', scriptText)}>
                {copied === 'frs' ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}{t('ma.frCopy')}
              </Button>
              <div className="min-w-0 text-[10px] text-muted-foreground">{t('ma.frScriptHint')}</div>
            </div>
          </div>
        </div>
      )}
      {pairOpen && pairUri && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
             onClick={() => setPairOpen('')}>
          <div className="w-[340px] space-y-2 rounded-lg border border-border bg-card p-3 shadow-xl"
               onClick={e => e.stopPropagation()}>
            <div className="flex items-center gap-2">
              <QrCode className="h-4 w-4 shrink-0 text-muted-foreground" />
              <span className="min-w-0 flex-1 truncate text-[12px] font-medium">
                {pairOpen === 'mint'
                  ? t('ma.pairUri')
                  : ((st?.keys.find(k => k.token === pairOpen) || {}).alias || t('ma.pairUri'))}
              </span>
              <button type="button" title={t('ma.pairClose')}
                      className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                      onClick={() => setPairOpen('')}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="text-[10px] font-medium text-foreground">
              {st?.chat_url ? t('ma.qrChat') : t('ma.qrPair')}
            </div>
            <div className="flex justify-center">
              {qr ? (
                <img src={qr} alt={st?.chat_url || t('ma.pairUri')} className="h-[240px] w-[240px] rounded bg-white p-1.5" />
              ) : (
                <div className="h-[240px] w-[240px] animate-pulse rounded bg-muted/40" />
              )}
            </div>
            <div className="text-[10px] text-muted-foreground">{t('ma.pairHint')}</div>
            {pairFields && (
              <div className="space-y-1">
                {([[t('ma.fUrl'), pairFields.url, 'pp-url'],
                   [t('ma.fKey'), pairFields.key, 'pp-key'],
                   ...(pairFields.model ? [[t('ma.fModel'), pairFields.model, 'pp-model'] as const] : [])] as const
                ).map(([label, value, id]) => (
                  <div key={id} className="flex items-center gap-1">
                    <span className="w-16 shrink-0 text-[10px] text-muted-foreground">{label}</span>
                    <code className="min-w-0 flex-1 truncate font-mono text-[10px] text-muted-foreground select-all" title={value}>{value}</code>
                    <button type="button" title={t('page.setNetCopy')}
                            className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                            onClick={() => copy(id, value)}>
                      {copied === id ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                    </button>
                  </div>
                ))}
              </div>
            )}
            {/* The QR went chat-facing, so the hermes:// pairing link gets
                its own quiet copy row — Hermes-app pairing stays reachable. */}
            {!!pairUri && (
              <div className="flex items-center gap-1">
                <span className="w-16 shrink-0 text-[10px] text-muted-foreground">{t('ma.pairUri')}</span>
                <code className="min-w-0 flex-1 truncate font-mono text-[10px] text-muted-foreground select-all" title={pairUri}>{pairUri}</code>
                <button type="button" title={t('page.setNetCopy')}
                        className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground"
                        onClick={() => copy('pp-pair', pairUri)}>
                  {copied === 'pp-pair' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                </button>
              </div>
            )}
          </div>
        </div>
      )}
    </CardSection>
  );
}
