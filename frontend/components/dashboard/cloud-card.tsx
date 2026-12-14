'use client';

import { useCallback, useEffect, useState } from 'react';
import { Bot, Cloud, Plus, Plug, RefreshCw, Trash2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { openWebUI, isInApp } from '@/lib/open-webui';
import { Button } from '@/components/ui/button';
import { CustomSelect } from '@/components/ui/custom-select';
import { CollapsibleCard } from './collapsible-card';
import { HoverNote } from './hover-note';
import { toast } from 'sonner';

// Cloud endpoints card — pick a saved provider, the exact model version to
// use, and the chat frontend to open it in (Hermes, or an installed
// experimental frontend like the service cards offer). No inline chat box:
// every chat happens in the full frontend, which is where the tools, memory
// and sessions live. API keys stay in config/cloud.json on the backend and
// are NEVER sent to the browser. Deliberately NOT a service card: no
// start/stop scripts, no watchdog, no GPU budget — a cloud endpoint has no
// local process to manage.

interface CloudEp {
  id: string;
  name: string;
  base_url: string;
  model: string;
  has_key: boolean;
  key_hint: string;
  chat_harness: string;
}
interface Probe {
  ok: boolean;
  models: string[];
  // provider-reported tiers keyed by the provider's raw model id (Google
  // only: 'free' | 'paid'); absent for providers we don't label
  model_tiers?: Record<string, string>;
  // free-tier quotas keyed by raw model id, where the provider publishes them
  model_limits?: Record<string, { rpm: number; rpd: number }>;
  latency_ms: number | null;
  error: string;
}

const HARNESS_LABELS: Record<string, string> = {
  opencode: 'OpenCode', openclaw: 'OpenClaw', openhands: 'OpenHands', localai: 'LocalAI',
};

export function CloudCard() {
  const { t } = useLang();
  const [eps, setEps] = useState<CloudEp[]>([]);
  const [probes, setProbes] = useState<Record<string, Probe | null>>({});
  const [sel, setSel] = useState(() => { try { return localStorage.getItem('dashboard.cloudSel') || ''; } catch { return ''; } });
  const [model, setModel] = useState('');
  useEffect(() => { if (sel) { try { localStorage.setItem('dashboard.cloudSel', sel); } catch {} } }, [sel]);
  const [installedHarnesses, setInstalledHarnesses] = useState<string[]>([]);
  const [opening, setOpening] = useState(false);
  const [savingChoice, setSavingChoice] = useState(false);
  const [expanded, setExpanded] = useState(() => {
    try { return (localStorage.getItem('dashboard.cloudOpen') ?? '1') === '1'; } catch { return true; }
  });
  const toggle = () => setExpanded((e) => {
    try { localStorage.setItem('dashboard.cloudOpen', e ? '0' : '1'); } catch {}
    return !e;
  });

  // add form
  const [adding, setAdding] = useState(false);
  const [fName, setFName] = useState('');
  const [fBase, setFBase] = useState('');
  const [fKey, setFKey] = useState('');
  const [fModel, setFModel] = useState('');
  const [providers, setProviders] = useState<{ id: string; label: string; base_url: string; key_page: string }[]>([]);
  const [fProvider, setFProvider] = useState('');
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await fetch(getApiUrl('/api/cloud'));
      const d = await r.json();
      if (d.success) {
        setEps(d.endpoints);
        setProviders(d.providers || []);
        setProbes(d.probes || {});
        setSel((s) => (d.endpoints.some((e: CloudEp) => e.id === s) ? s : (d.endpoints[0]?.id ?? '')));
      }
    } catch { /* backend down — the rest of the dashboard says so too */ }
  }, []);

  useEffect(() => { load(); }, [load]);

  // Which chat frontends exist on this machine (same source the service
  // cards' frontend picker uses). NOTE: /api/installer/status answers with
  // the per-kind objects directly — no top-level success flag — so read the
  // entries defensively.
  useEffect(() => {
    fetch(getApiUrl('/api/installer/status'))
      .then((r) => r.json())
      .then((d) => {
        if (d && typeof d === 'object') setInstalledHarnesses(['opencode', 'openclaw', 'openhands', 'localai'].filter((k) => d[k]?.installed));
      })
      .catch(() => {});
  }, []);

  const probe = useCallback(async (id: string, force = false) => {
    try {
      const r = await fetch(getApiUrl(`/api/cloud/probe/${id}${force ? '?force=1' : ''}`));
      const d = await r.json();
      if (d.success) setProbes((p) => ({ ...p, [id]: d }));
    } catch { /* leave the dot gray */ }
  }, []);

  const probeAll = () => eps.forEach((e) => probe(e.id, true));

  // NO auto-probe on load: opening the dashboard (fresh boot, VPN still
  // down) used to fire a probe at every saved provider — a hung DNS
  // lookup made the whole page hitch. Cloud endpoints are only contacted
  // when you ask: the Connect button below, the header refresh, after
  // adding an endpoint, or the chat-launch pre-flight on the backend.

  // Keep the model selector sane: probe list > endpoint default. Google
  // lists ids as 'models/<name>' but chat takes the bare name — normalize so
  // the saved default ('gemini-3.5-flash') actually matches its choice.
  const plain = (m: string) => m.replace(/^models\//, '');
  useEffect(() => {
    const p = probes[sel];
    const ep = eps.find((e) => e.id === sel);
    setModel((m) => {
      const allowed = p?.models?.length
        ? Array.from(new Set(p.models.map(plain)))
        : (ep?.model ? [ep.model] : []);
      if (m && allowed.includes(m)) return m;
      return ep?.model && allowed.includes(ep.model) ? ep.model : (allowed[0] ?? ep?.model ?? '');
    });
  }, [sel, probes, eps]);

  const save = async () => {
    setSaving(true);
    try {
      const res = await fetch(getApiUrl('/api/cloud/add'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: fName, base_url: fBase, api_key: fKey,
                               model: fModel, provider: fProvider || undefined }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      setAdding(false);
      setFName(''); setFBase(''); setFKey(''); setFModel('');
      await load();
      if (d.id) { setSel(d.id); probe(d.id, true); }
      toast.success(t('cloud.added'));
    } catch (e) {
      toast.error(String((e as Error).message));
    } finally {
      setSaving(false);
    }
  };

  const remove = async (id: string) => {
    try {
      const res = await fetch(getApiUrl('/api/cloud/remove'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      await load();
    } catch (e) {
      toast.error(String((e as Error).message));
    }
  };

  // Persist a card choice (model / frontend) onto the endpoint — these ride
  // in cloud.json so the Launch button and other tabs use the same picks.
  const setChoice = useCallback(async (patch: { model?: string; harness?: string }) => {
    if (!sel) return;
    setSavingChoice(true);
    try {
      const res = await fetch(getApiUrl('/api/cloud/set'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: sel, ...patch }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      if (d.endpoint) setEps((list) => list.map((e) => (e.id === sel ? d.endpoint : e)));
    } catch (e) {
      toast.error(String((e as Error).message));
      load();
    } finally {
      setSavingChoice(false);
    }
  }, [sel]);

  // Launch chat -> /api/hermes/webapp-link ?cloud= picks the frontend the
  // endpoint remembers (Hermes profile bound to the model, or an installed
  // harness pointed at the provider) and returns the tab URL.
  const launch = async () => {
    if (!sel || opening) return;
    setOpening(true);
    // Open the tab synchronously on the click — minting the launch link
    // takes ~10s (profile check + webapp spawn), and a window.open issued
    // after that await is treated as a popup and silently blocked. The
    // sidebar's chat buttons use this same pre-open + navigate pattern.
    const inApp = isInApp();
    const win = inApp ? null : window.open('about:blank', '_blank');
    const fail = (msg: string) => {
      if (inApp) {
        toast.error(msg);
        return;
      }
      if (win) {
        win.document.title = 'Chat failed';
        // Build DOM nodes with textContent — never innerHTML with a
        // server-provided message (an error string is not HTML-safe).
        const box = win.document.createElement('div');
        box.setAttribute('style', 'font-family:sans-serif;padding:2rem;max-width:40rem');
        const h = win.document.createElement('h2');
        h.textContent = 'Could not open chat';
        const p = win.document.createElement('p');
        p.textContent = msg;
        box.append(h, p);
        win.document.body.replaceChildren(box);
        win.focus();
      } else {
        toast.error(msg);
      }
    };
    try {
      const res = await fetch(getApiUrl(
        `/api/hermes/webapp-link?cloud=${encodeURIComponent(sel)}&model=${encodeURIComponent(model)}`));
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.success !== false && d.url) {
        // Tab title = the endpoint this chat runs on, same name the card
        // row shows (the webapp profile is cloud-<id>, one tab each).
        if (inApp) openWebUI(d.url, eps.find((e) => e.id === sel)?.name || 'Chat', 'webui');
        else if (win) win.location.href = d.url;
        else window.open(d.url, '_blank');
      } else {
        fail(d.message || `HTTP ${res.status}`);
      }
    } catch (e) {
      fail(String((e as Error).message));
    } finally {
      setOpening(false);
    }
  };

  const selEp = eps.find((e) => e.id === sel);
  const selProbe = probes[sel];
  const modelChoices = selProbe?.models?.length
    ? Array.from(new Set(selProbe.models.map(plain)))
    : (selEp?.model ? [selEp.model] : []);
  // tiers come keyed by the provider's raw id; match through plain()
  const tierByPlain: Record<string, string> = {};
  const limitByPlain: Record<string, { rpm: number; rpd: number }> = {};
  for (const [rawId, tier] of Object.entries(selProbe?.model_tiers || {})) {
    if (tier) tierByPlain[plain(rawId)] = tier;
  }
  for (const [rawId, lim] of Object.entries(selProbe?.model_limits || {})) {
    if (lim) limitByPlain[plain(rawId)] = lim;
  }
  const harness = selEp?.chat_harness || 'hermes';
  const harnessOptions = Array.from(new Set(
    installedHarnesses.concat(harness !== 'hermes' ? [harness] : [])
  )).map((k) => ({ kind: k, label: HARNESS_LABELS[k] || k }));

  const statusNote = (() => {
    if (!selEp) return null;
    const p = probes[selEp.id];
    if (p == null) return <span className="text-muted-foreground">● {t('cloud.notChecked')}</span>;
    return p.ok
      ? <span className="text-emerald-500">● {p.latency_ms}ms</span>
      : <span className="text-red-400">● {p.error || t('cloud.down')}</span>;
  })();

  return (
    <CollapsibleCard
      icon={<Cloud className="h-4 w-4 text-sky-400" />}
      title={<span className="text-sm font-semibold">{t('cloud.title')}</span>}
      statusBadges={
        <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <HoverNote
            label={<span>{t('cloud.count', { n: eps.length })}</span>}
            text={t('cloud.tip')}
            className=""
          />
        </span>
      }
      headerRight={
        <span className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
          <Button
            size="sm" variant="ghost" className="h-7 px-2"
            title={t('cloud.refreshAll')} onClick={probeAll} disabled={!eps.length}
          >
            <RefreshCw className="h-3 w-3" />
          </Button>
          <Button
            size="sm" variant="ghost" className="h-7 gap-1 px-2 text-[11px]"
            onClick={() => setAdding((a) => !a)}
          >
            <Plus className="h-3 w-3" />{t('cloud.add')}
          </Button>
        </span>
      }
      expanded={expanded}
      onToggle={toggle}
    >
      {/* add form */}
      {adding && (
        <div className="grid grid-cols-1 gap-1.5 rounded-lg border border-dashed p-2 sm:grid-cols-2">
          {/* Known provider first: preset base URL, key page link, name auto.
              Custom keeps the raw fields for any OpenAI-compatible URL. */}
          <CustomSelect className="min-w-0"
            value={fProvider} title={t('cloud.provider')}
            triggerClassName="h-7 w-full border bg-transparent px-2 text-xs"
            onChange={(v) => {
              const p = providers.find((x) => x.id === v);
              setFProvider(v);
              setFBase(p ? p.base_url : '');
              setFName('');
            }}
            items={[
              { value: '', label: t('cloud.provider') },
              ...providers.map((p) => ({ value: p.id, label: p.label })),
              { value: 'custom', label: t('cloud.custom') },
            ]}
          />
          {providers.find((p) => p.id === fProvider)?.key_page && (
            <a className="h-7 self-center truncate text-[11px] underline-offset-2 hover:underline"
              target="_blank" rel="noopener noreferrer"
              href={providers.find((p) => p.id === fProvider)!.key_page}
              title={providers.find((p) => p.id === fProvider)!.key_page}>{t('cloud.getKey')} ↗</a>
          )}
          <input className="h-7 min-w-0 rounded-md border bg-transparent px-2 text-xs"
            placeholder={t('cloud.namePh')} value={fName} onChange={(e) => setFName(e.target.value)} />
          <input className="h-7 min-w-0 rounded-md border bg-transparent px-2 text-xs"
            placeholder={t('cloud.basePh')} value={fBase} onChange={(e) => setFBase(e.target.value)} />
          <input className="h-7 min-w-0 rounded-md border bg-transparent px-2 text-xs" type="password"
            placeholder={t('cloud.keyPh')} value={fKey} onChange={(e) => setFKey(e.target.value)} />
          <input className="h-7 min-w-0 rounded-md border bg-transparent px-2 text-xs"
            placeholder={t('cloud.modelPh')} value={fModel} onChange={(e) => setFModel(e.target.value)} />
          <div className="flex gap-1.5 sm:col-span-2">
            <Button size="sm" className="h-7 px-2 text-[11px]" onClick={save}
              disabled={saving || !fKey.trim() ||
                (fProvider !== 'custom' && !fBase.trim()) ||
                (fProvider === 'custom' && (!fName.trim() || !fBase.trim()))}>{t('cloud.save')}</Button>
            <Button size="sm" variant="ghost" className="h-7 px-2 text-[11px]"
              onClick={() => setAdding(false)}>{t('cloud.cancel')}</Button>
          </div>
        </div>
      )}

      {eps.length > 0 ? (
        <div className="space-y-1.5">
          {/* row 1: WHICH provider, WHICH frontend, then launch */}
          <div className="flex flex-wrap items-center gap-1.5">
            <CustomSelect
              className="min-w-0 flex-1"
              value={sel} onChange={(v) => setSel(v)}
              title={selEp ? `${selEp.base_url}${selEp.key_hint ? ` · key ${selEp.key_hint}` : ''}` : ''}
              triggerClassName="h-7 w-full border bg-transparent px-2 text-xs"
              items={eps.map((e) => ({ value: e.id, label: e.name }))}
            />
            {/* Which chat app Launch opens — Hermes first, installed
                experimental frontends follow (same picker as service cards). */}
            <CustomSelect
              className="shrink-0"
              value={harness}
              onChange={(v) => {
                const k = v;
                setEps((list) => list.map((x) => (x.id === sel ? { ...x, chat_harness: k } : x)));
                setChoice({ harness: k });
              }}
              disabled={savingChoice}
              title={t('cloud.frontendTip')}
              triggerClassName="h-7 border bg-transparent px-1.5 text-xs"
              items={[
                { value: 'hermes', label: 'Hermes' },
                ...harnessOptions.map((o) => ({ value: o.kind, label: o.label })),
              ]}
            />
            <Button size="sm" className="h-7 gap-1 px-2 text-[11px] font-semibold"
              title={t('cloud.launchTip')} onClick={launch} disabled={opening || !model}>
              <Bot className="h-3 w-3" />{t('cloud.launch')}
            </Button>
          </div>
          {/* row 2: the exact model version + endpoint health + remove */}
          <div className="flex flex-wrap items-center gap-1.5">
            <CustomSelect
              className="min-w-0 flex-1"
              value={model}
              onChange={(v) => {
                const m = v;
                setModel(m);
                setChoice({ model: m });
              }}
              title={t('cloud.modelTip')}
              triggerClassName="h-7 w-full border bg-transparent px-2 text-xs"
              items={[
                ...(modelChoices.length === 0 ? [{ value: '', label: t('cloud.noModels') }] : []),
                ...modelChoices.map((m) => ({
                  value: m,
                  label: <>{m}{tierByPlain[m]
                    ? ` · ${tierByPlain[m] === 'free' ? t('cloud.tierFree') : t('cloud.tierPaid')}`
                    : ''}{limitByPlain[m] ? ` · ${limitByPlain[m].rpm} RPM · ${limitByPlain[m].rpd} RPD` : ''}</>,
                })),
              ]}
            />
            {/* Explicit connect: the card never reaches out on its own. */}
            <Button size="sm" variant="ghost" className="h-6 gap-1 px-1.5 text-[11px]"
              title={t('cloud.connectTip')}
              onClick={() => sel && probe(sel, true)} disabled={!sel}>
              <Plug className="h-3 w-3" />{t('cloud.connect')}
            </Button>
            <span className="shrink-0 text-[11px] tabular-nums">{statusNote}</span>
            {selEp && (
              <Button size="sm" variant="ghost" className="h-6 px-1.5 text-muted-foreground"
                title={t('cloud.remove')}
                onClick={() => { if (window.confirm(t('cloud.removeConfirm', { n: selEp.name }))) remove(selEp.id); }}>
                <Trash2 className="h-3 w-3" />
              </Button>
            )}
          </div>
        </div>
      ) : (
        <p className="text-[11px] text-muted-foreground">{t('cloud.none')}</p>
      )}
    </CollapsibleCard>
  );
}
