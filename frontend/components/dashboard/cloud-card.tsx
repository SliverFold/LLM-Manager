'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Bot, Cloud, Eraser, Plus, RefreshCw, Send, Trash2 } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { CollapsibleCard } from './collapsible-card';
import { HoverNote } from './hover-note';
import { toast } from 'sonner';

// Cloud endpoints card (0.5.382) — chat with OpenAI-compatible cloud models
// beside the local ones. Left/top: the saved providers (name, live /v1/models
// health dot, remove); right/bottom: the chat itself. API keys are stored in
// config/cloud.json on the backend and NEVER sent to the browser; the chat is
// proxied by POST /api/cloud/chat, which also dodges provider CORS entirely.
// Deliberately NOT a service card: no start/stop scripts, no watchdog, no GPU
// budget — a cloud endpoint has no local process to manage.

interface CloudEp {
  id: string;
  name: string;
  base_url: string;
  model: string;
  has_key: boolean;
  key_hint: string;
}
interface Probe {
  ok: boolean;
  models: string[];
  latency_ms: number | null;
  error: string;
}
interface Msg { role: 'user' | 'assistant'; content: string }

export function CloudCard() {
  const { t } = useLang();
  const [eps, setEps] = useState<CloudEp[]>([]);
  const [probes, setProbes] = useState<Record<string, Probe | null>>({});
  const [sel, setSel] = useState('');
  const [model, setModel] = useState('');
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const [opening, setOpening] = useState(false);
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
  const [saving, setSaving] = useState(false);

  const threadRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const r = await fetch(getApiUrl('/api/cloud'));
      const d = await r.json();
      if (d.success) {
        setEps(d.endpoints);
        setProbes(d.probes || {});
        setSel((s) => (d.endpoints.some((e: CloudEp) => e.id === s) ? s : (d.endpoints[0]?.id ?? '')));
      }
    } catch { /* backend down — the rest of the dashboard says so too */ }
  }, []);

  useEffect(() => { load(); }, [load]);

  const probe = useCallback(async (id: string, force = false) => {
    try {
      const r = await fetch(getApiUrl(`/api/cloud/probe/${id}${force ? '?force=1' : ''}`));
      const d = await r.json();
      if (d.success) setProbes((p) => ({ ...p, [id]: d }));
    } catch { /* leave the dot gray */ }
  }, []);

  const probeAll = () => eps.forEach((e) => probe(e.id, true));

  // Opening the card (or selecting an endpoint with no fresh probe) refreshes
  // health once — the backend caches probes for 10 s so this cannot storm.
  useEffect(() => {
    if (expanded && sel && !probes[sel]) probe(sel);
  }, [expanded, sel, probes, probe]);

  // Keep the model selector sane: probe list > endpoint default.
  useEffect(() => {
    const p = probes[sel];
    const ep = eps.find((e) => e.id === sel);
    setModel((m) => {
      const allowed = p?.models?.length ? p.models : (ep?.model ? [ep.model] : []);
      if (m && allowed.includes(m)) return m;
      return ep?.model && allowed.includes(ep.model) ? ep.model : (allowed[0] ?? ep?.model ?? '');
    });
  }, [sel, probes, eps]);

  useEffect(() => {
    const el = threadRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [msgs, sending]);

  const save = async () => {
    setSaving(true);
    try {
      const res = await fetch(getApiUrl('/api/cloud/add'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: fName, base_url: fBase, api_key: fKey, model: fModel }),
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
      setMsgs((m) => (id === sel ? [] : m));
      await load();
    } catch (e) {
      toast.error(String((e as Error).message));
    }
  };

  const send = async () => {
    const text = draft.trim();
    if (!text || sending || !sel) return;
    const next: Msg[] = [...msgs, { role: 'user', content: text }];
    setMsgs(next);
    setDraft('');
    setSending(true);
    try {
      const res = await fetch(getApiUrl('/api/cloud/chat'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: sel, model, messages: next }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      setMsgs((m) => [...m, { role: 'assistant', content: d.content || '' }]);
    } catch (e) {
      setMsgs((m) => [...m, { role: 'assistant', content: `⚠ ${(e as Error).message}` }]);
    } finally {
      setSending(false);
    }
  };

  // Chat button -> a full Hermes webapp tab bound to a per-endpoint Hermes
  // profile (model/base_url/key synced from this endpoint on every click).
  // Same /api/hermes/webapp-link path the service cards use, ?cloud= flavor.
  const openHermes = async () => {
    if (!sel || opening) return;
    setOpening(true);
    try {
      const res = await fetch(getApiUrl(
        `/api/hermes/webapp-link?cloud=${encodeURIComponent(sel)}&model=${encodeURIComponent(model)}`));
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.success === false) throw new Error(d.message || `HTTP ${res.status}`);
      window.open(d.url, '_blank', 'noopener');
    } catch (e) {
      toast.error(String((e as Error).message));
    } finally {
      setOpening(false);
    }
  };

  const selEp = eps.find((e) => e.id === sel);
  const selProbe = probes[sel];
  const modelChoices = selProbe?.models?.length ? selProbe.models : (selEp?.model ? [selEp.model] : []);

  const dot = (e: CloudEp) => {
    const p = probes[e.id];
    const cls = p == null ? 'bg-muted-foreground/40' : p.ok ? 'bg-emerald-500' : 'bg-red-500';
    return <span className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${cls}`} />;
  };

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
      {/* endpoints row */}
      {adding && (
        <div className="grid grid-cols-1 gap-1.5 rounded-lg border border-dashed p-2 sm:grid-cols-2">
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
              disabled={saving || !fName.trim() || !fBase.trim()}>{t('cloud.save')}</Button>
            <Button size="sm" variant="ghost" className="h-7 px-2 text-[11px]"
              onClick={() => setAdding(false)}>{t('cloud.cancel')}</Button>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-1.5">
        {eps.map((e) => (
          <button
            key={e.id}
            onClick={() => setSel(e.id)}
            title={`${e.base_url}${e.key_hint ? ` · key ${e.key_hint}` : ''}`}
            className={`flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] transition-colors ${
              e.id === sel ? 'border-sky-400/60 bg-sky-400/10 text-foreground' : 'border-border text-muted-foreground hover:text-foreground'
            }`}
          >
            {dot(e)}
            <span className="max-w-[14ch] truncate">{e.name}</span>
            {probes[e.id] && (probes[e.id]!.ok
              ? <span className="text-muted-foreground">{probes[e.id]!.latency_ms}ms</span>
              : <span className="text-red-400">{probes[e.id]!.error || t('cloud.down')}</span>)}
          </button>
        ))}
        {eps.length > 0 && selEp && (
          <Button size="sm" variant="ghost" className="h-6 px-1.5 text-muted-foreground"
            title={t('cloud.remove')}
            onClick={() => { if (window.confirm(t('cloud.removeConfirm', { n: selEp.name }))) remove(selEp.id); }}>
            <Trash2 className="h-3 w-3" />
          </Button>
        )}
      </div>

      {/* chat */}
      {selEp ? (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <select
              className="h-7 min-w-0 max-w-[34ch] flex-1 rounded-md border bg-transparent px-2 text-xs"
              value={model} onChange={(e) => setModel(e.target.value)}
            >
              {modelChoices.length === 0 && <option value="">{t('cloud.noModels')}</option>}
              {modelChoices.map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
            <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-[11px]"
              title={t('cloud.hermesTip')} onClick={openHermes} disabled={opening}>
              <Bot className="h-3 w-3" />{t('cloud.hermes')}
            </Button>
            <Button size="sm" variant="ghost" className="h-7 px-2 text-muted-foreground"
              title={t('cloud.clear')} onClick={() => setMsgs([])}>
              <Eraser className="h-3 w-3" />
            </Button>
          </div>
          <div ref={threadRef}
            className="max-h-72 space-y-2 overflow-y-auto rounded-lg border bg-muted/30 p-2">
            {msgs.length === 0 && (
              <p className="px-1 py-2 text-center text-[11px] text-muted-foreground">{t('cloud.pick')}</p>
            )}
            {msgs.map((m, i) => (
              <div key={i} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                <div className={`max-w-[85%] whitespace-pre-wrap break-words rounded-lg px-2.5 py-1.5 text-xs ${
                  m.role === 'user' ? 'bg-sky-400/15 text-foreground' : 'bg-card border text-foreground'
                }`}>
                  {m.content}
                </div>
              </div>
            ))}
            {sending && (
              <div className="flex justify-start">
                <div className="rounded-lg border bg-card px-2.5 py-1.5 text-xs text-muted-foreground">
                  {t('cloud.thinking')}
                </div>
              </div>
            )}
          </div>
          <div className="flex gap-1.5">
            <input
              className="h-8 min-w-0 flex-1 rounded-md border bg-transparent px-2 text-xs"
              placeholder={t('cloud.ask')}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } }}
            />
            <Button size="sm" className="h-8 gap-1 px-3 text-[11px]"
              onClick={send} disabled={sending || !draft.trim() || !model}>
              <Send className="h-3 w-3" />{t('cloud.send')}
            </Button>
          </div>
        </div>
      ) : (
        <p className="text-[11px] text-muted-foreground">{eps.length ? t('cloud.pick') : t('cloud.none')}</p>
      )}
    </CollapsibleCard>
  );
}
