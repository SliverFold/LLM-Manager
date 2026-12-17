'use client';

// Network card (0.5.517): other LLM-Managers found on this LAN. Discovery is
// mDNS (the backend announces + browses while Phone/LAN access is on);
// pairing is automatic when both Managers share one MANAGER_TOKEN, or by
// pasting the other Manager's pairing URL once. Remote service rows are
// READ-ONLY by design (control is a later release) and come from the peer's
// allow-listed /api/peer/services — no scripts, commands or keys can arrive.
// Tokens live backend-side (config/peers.json); this card never sees one.
//
// 0.5.556 — the card is now SECTIONED. Between 0.5.533 and 0.5.546 it absorbed
// the LiteLLM gateway installer, Tailscale Serve, Model access keys and the
// network password, and the peer block that this card was originally built for
// ended up as unlabelled rows at the very bottom, after ~150 lines of serve and
// key rows. Each part now has a named, individually collapsible header
// (CardSection), persisted per section, and the peer block moved to the TOP of
// the body: the card header's badge reports the peer count, so the section that
// owns that count belongs next to the header, not at the end.

import { useCallback, useEffect, useState } from 'react';
import type { ReactNode } from 'react';
import { Network, Radar, RefreshCw, RotateCw, Trash2, Unlink } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { CollapsibleCard } from './collapsible-card';
import { CardSection, useSectionOpen } from './card-section';
import { HoverNote } from './hover-note';
import { TailscalePanel } from './tailscale-panel';
import { ModelAccessPanel } from './model-access-panel';
import { toast } from 'sonner';

type PeerService = {
  key: string; name?: string; port?: number; loader?: string;
  model?: string; full_name?: string; status?: string;
};
type Peer = {
  id: string; name?: string; api_base: string; state: string;
  source?: string; last_seen?: number; added?: string;
  services?: PeerService[]; hello?: { ver?: string; gpus?: { name?: string }[] };
};
type PeersResp = {
  success: boolean; peers: Peer[]; lan_enabled: boolean;
  machine?: string; mdns?: boolean;
};

const lsGet = (k: string, d = '') => { try { return localStorage.getItem(k) ?? d; } catch { return d; } };
const lsSet = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } };

const fmtAge = (s?: number) => {
  if (!s) return '—';
  const d = Math.max(0, Date.now() / 1000 - s);
  if (d < 15) return 'ok';
  if (d < 120) return `${Math.round(d)}s`;
  return `${Math.round(d / 60)}m`;
};

export function NetworkCard({
  headerPicker,
  gateway,
}: {
  // The LiteLLM gateway installer picker, hosted in this card's header row
  // (0.5.535) — the Network rail answers gateway + serve + keys + peers as ONE
  // card so its header height matches the other rails.
  headerPicker?: ReactNode;
  // Open gateway installer card body, rendered at the top of this body.
  gateway?: ReactNode;
} = {}) {
  const { t } = useLang();
  const [expanded, setExpanded] = useState(() => lsGet('dashboard.networkOpen', '1') === '1');
  useEffect(() => { lsSet('dashboard.networkOpen', expanded ? '1' : '0'); }, [expanded]);
  // If the gateway card gets picked while this card is collapsed, open it so
  // the body isn't hidden behind the header. Only the false→true edge fires,
  // so collapsing with the gateway still picked stays collapsed.
  const gatewayOpen = !!gateway;
  useEffect(() => { if (gatewayOpen) setExpanded(true); }, [gatewayOpen]);
  const [data, setData] = useState<PeersResp | null>(null);
  const [pairUrl, setPairUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [peersOpen, setPeersOpen] = useSectionOpen('netPeers', true);

  useEffect(() => {
    let cancel: AbortController | null = null;
    const tick = async () => {
      cancel?.abort();
      cancel = new AbortController();
      try {
        const r = await (await fetch(getApiUrl('/api/peers'), { signal: cancel.signal })).json();
        if (r?.success) setData(r);
      } catch { /* next tick */ }
    };
    tick();
    const iv = setInterval(tick, 5000);
    return () => { clearInterval(iv); cancel?.abort(); };
  }, []);

  const post = useCallback(async (path: string, body?: object) => {
    setBusy(true);
    try {
      const r = await (await fetch(getApiUrl(path), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      })).json();
      if (!r?.success) toast.error(r?.message || t('network.opFailed'));
      return !!r?.success;
    } catch { toast.error(t('network.opFailed')); return false; } finally { setBusy(false); }
  }, [t]);

  const copy = useCallback((url: string) => {
    try { navigator.clipboard?.writeText(url); toast.success(t('network.copied')); }
    catch { /* clipboard blocked */ }
  }, [t]);

  const peers = data?.peers || [];
  const paired = peers.filter(p => p.state === 'paired');
  const pending = peers.filter(p => p.state !== 'paired');
  const nSvc = paired.reduce((n, p) => n + (p.services?.length || 0), 0);

  return (
    <CollapsibleCard
      icon={<Network className="h-5 w-5 shrink-0 text-primary" />}
      title={t('network.title')}
      statusBadges={
        <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${
          paired.length ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
            : 'border-border bg-muted/40 text-muted-foreground'}`}>
          {paired.length ? t('network.badgePaired', { n: paired.length }) : t('network.badgeNone')}
        </span>
      }
      headerRight={
        <HoverNote label={<RefreshCw className="h-3.5 w-3.5" />} className="text-muted-foreground"
          text={t('network.howItWorks')} />
      }
      headerMiddle={headerPicker}
      expanded={expanded}
      onToggle={() => setExpanded(v => !v)}
    >
      {gateway}

      {/* Peer discovery (0.5.556): first section of the body, under its own
          name. The amber 'needs LAN' note stays inside it — it is this
          section's blocker, not the card's — but a section that has peers
          refuses to collapse into silence: the count is on the card header,
          the rows are one tap away. */}
      <CardSection
        icon={<Radar className="h-3.5 w-3.5" />}
        title={t('network.secPeers')}
        open={peersOpen}
        onToggle={() => setPeersOpen(v => !v)}
      >
        {!data?.lan_enabled && (
          <div className="rounded-md border border-amber-500/30 bg-amber-500/10 px-2.5 py-2 text-[11px] text-amber-600 dark:text-amber-400">
            {t('network.needsLan')}
          </div>
        )}

        {peers.length === 0 && data?.lan_enabled && (
          <div className="text-[11px] text-muted-foreground">{t('network.searching')}</div>
        )}

        {paired.map(p => (
          <div key={p.id} className="rounded-md border border-border/60 bg-muted/20">
            <div className="flex flex-wrap items-center gap-2 px-2 py-1.5">
              <span className={`h-2 w-2 rounded-full ${fmtAge(p.last_seen) === 'ok' ? 'bg-emerald-500' : 'bg-amber-500'}`} />
              <span className="text-xs font-medium">{p.name || p.api_base}</span>
              <span className="rounded border border-border/60 bg-muted/40 px-1 text-[9px] text-muted-foreground">
                {t('network.remote')}
              </span>
              {p.hello?.ver && <span className="text-[10px] text-muted-foreground">v{p.hello.ver}</span>}
              {(p.hello?.gpus || []).map((g, i) => (
                <span key={i} className="text-[10px] text-muted-foreground">{g.name}</span>
              ))}
              <span className="text-[10px] text-muted-foreground">{fmtAge(p.last_seen)}</span>
              <span className="ml-auto flex items-center gap-1">
                <Button size="sm" variant="ghost" className="h-6 w-6 p-0" title={t('network.retry')}
                  disabled={busy} onClick={() => post(`/api/peers/${p.id}/retry`)}>
                  <RotateCw className="h-3.5 w-3.5" />
                </Button>
                <Button size="sm" variant="ghost" className="h-6 w-6 p-0 text-muted-foreground"
                  title={t('network.forget')} disabled={busy}
                  onClick={() => post(`/api/peers/${p.id}/forget`)}>
                  <Unlink className="h-3.5 w-3.5" />
                </Button>
              </span>
            </div>
            {(p.services || []).map(s => (
              <div key={s.key}
                className="flex w-full items-center gap-2 border-t border-border/40 px-2 py-1 text-[11px]"
                title={s.full_name || s.model || s.name || s.key}>
                <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${s.status === 'running' ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} />
                <span className="truncate font-medium">{s.name || s.key}</span>
                {s.loader && <span className="shrink-0 text-[9px] text-muted-foreground">{s.loader}</span>}
                <span className="truncate text-muted-foreground">{s.model || ''}</span>
                <button type="button" onClick={() => copy(`${p.api_base.split('//')[0]}//${p.api_base.split('//')[1].split(':')[0]}:${s.port}`)}
                  className="ml-auto shrink-0 font-mono text-[10px] text-muted-foreground hover:text-foreground"
                  title={t('network.copyUrl')}>
                  {`${(p.api_base.split('//')[1] || '').split(':')[0]}:${s.port}`}
                </button>
              </div>
            ))}
          </div>
        ))}

        {pending.map(p => (
          <div key={p.id} className="flex flex-wrap items-center gap-2 rounded-md border border-dashed border-border/60 px-2 py-1.5 text-[11px]">
            <span className="h-2 w-2 rounded-full bg-amber-500" />
            <span className="font-medium">{p.name || p.api_base}</span>
            <span className="text-[10px] text-muted-foreground">
              {p.state === 'needs_pairing' ? t('network.needsPair') : t('network.found')}
            </span>
            <span className="ml-auto flex items-center gap-1">
              <Button size="sm" variant="ghost" className="h-6 w-6 p-0" title={t('network.retry')}
                disabled={busy} onClick={() => post(`/api/peers/${p.id}/retry`)}>
                <RotateCw className="h-3.5 w-3.5" />
              </Button>
              <Button size="sm" variant="ghost" className="h-6 w-6 p-0 text-muted-foreground"
                title={t('network.forget')} disabled={busy}
                onClick={() => post(`/api/peers/${p.id}/forget`)}>
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </span>
          </div>
        ))}

        {data?.lan_enabled && (
          <div className="flex items-center gap-1.5">
            <input value={pairUrl} onChange={e => setPairUrl(e.target.value)}
              placeholder={t('network.pairPlaceholder')}
              className="h-8 min-w-0 flex-1 rounded-md border border-border/60 bg-muted/40 px-2 text-xs outline-none focus:border-primary/50" />
            <Button size="sm" variant="outline" className="h-8 shrink-0 text-xs" disabled={busy || !pairUrl.trim()}
              onClick={async () => { if (await post('/api/peers/pair', { url: pairUrl.trim() })) setPairUrl(''); }}>
              {t('network.pair')}
            </Button>
            <Button size="sm" variant="ghost" className="h-8 shrink-0 text-xs text-muted-foreground"
              disabled={busy || !pairUrl.trim()}
              title={t('network.addHint')}
              onClick={async () => { if (await post('/api/peers/add', { url: pairUrl.trim() })) setPairUrl(''); }}>
              {t('network.add')}
            </Button>
            <HoverNote label={<RefreshCw className="h-3.5 w-3.5" />} className="text-muted-foreground"
              text={t('network.pairNote')} />
          </div>
        )}

        {nSvc > 0 && (
          <div className="text-[10px] text-muted-foreground">{t('network.readonlyNote', { n: nSvc })}</div>
        )}
      </CardSection>

      {/* Remote-access hub (0.5.533): tailscale Serve rail + model access keys
          live here — this is the one card that answers 'how does someone else
          reach this rig'. Both are named sections (0.5.556): the Serve rail and
          the key panel each carry their own header and collapse on their own. */}
      <TailscalePanel />
      <ModelAccessPanel />
    </CollapsibleCard>
  );
}
