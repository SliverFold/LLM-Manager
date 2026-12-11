'use client';

// The Chat tab — chat inside the dashboard itself (and therefore inside the
// AppImage window). Talks to the backend's /api/chat proxy: local model cards
// (shim-aware port, so tokens land on the Throughput card) and saved cloud
// endpoints alike. Nothing external opens: no harness, no second browser tab,
// the API key never reaches the browser. Conversations persist in
// localStorage — this file is the whole feature.

import { useEffect, useMemo, useRef, useState } from 'react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { Button } from '@/components/ui/button';
import { CustomSelect } from '@/components/ui/custom-select';
import { openWebUI } from '@/lib/open-webui';
import { engineLabel } from '@/lib/engine-label';
import { ExternalLink, MessageSquare, Plus, Send, Trash2 } from 'lucide-react';

interface ChatMsg {
  role: 'user' | 'assistant';
  content: string;
}

interface Conv {
  id: string;
  title: string;
  // 'service:<key>' or 'cloud:<id>' — the backend resolves and authenticates.
  target: string;
  messages: ChatMsg[];
  created: number;
}

interface ServicesMap {
  [key: string]: {
    name?: string;
    model?: string;
    status?: string;
    loader?: string;
  };
}

interface CloudEp {
  id: string;
  name: string;
  model: string;
}

const LS_CONVOS = 'chat.conversations';
const LS_ACTIVE = 'chat.active';
const MAX_TURNS = 32; // must match the backend's trim

function newId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}

export function ChatTab({ services }: { services: ServicesMap | null }) {
  const { t } = useLang();
  const [convs, setConvs] = useState<Conv[]>([]);
  const [activeId, setActiveId] = useState<string>('');
  const [eps, setEps] = useState<CloudEp[]>([]);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const endRef = useRef<HTMLDivElement>(null);
  const loadedRef = useRef(false);

  // Saved endpoints for the picker (probe not required — the endpoint's
  // default model is enough; the backend falls back to the engine's own).
  useEffect(() => {
    fetch(getApiUrl('/api/cloud'))
      .then((r) => r.json())
      .then((d) => setEps(Array.isArray(d.endpoints) ? d.endpoints : []))
      .catch(() => {});
  }, []);

  // Restore conversations after mount (SSR has no localStorage — reading in
  // the initializer would desync hydration).
  useEffect(() => {
    try {
      const c = JSON.parse(localStorage.getItem(LS_CONVOS) || '[]');
      if (Array.isArray(c)) setConvs(c.filter((x: Conv) => x && x.id && Array.isArray(x.messages)));
      setActiveId(localStorage.getItem(LS_ACTIVE) || '');
    } catch {
      // ignore corrupt state
    }
    loadedRef.current = true;
  }, []);

  useEffect(() => {
    if (!loadedRef.current) return;
    try {
      localStorage.setItem(LS_CONVOS, JSON.stringify(convs));
      if (activeId) localStorage.setItem(LS_ACTIVE, activeId);
    } catch {
      // quota — chat history is disposable, keep the app alive
    }
  }, [convs, activeId]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: 'end' });
  }, [convs, busy]);

  const targets = useMemo(() => {
    const opts: { value: string; label: string }[] = [];
    if (services) {
      for (const [key, s] of Object.entries(services)) {
        if (s.status === 'running') {
          opts.push({ value: `service:${key}`, label: `${s.name || key}${s.model ? ` · ${s.model}` : ''}` });
        }
      }
    }
    for (const e of eps) {
      opts.push({ value: `cloud:${e.id}`, label: `☁ ${e.name}${e.model ? ` · ${e.model}` : ''}` });
    }
    return opts;
  }, [services, eps]);

  const active = convs.find((c) => c.id === activeId) || null;

  // Auto-select: when the tab has nowhere to type (no conversation) and a
  // target exists, open one on the first target — targets are ordered
  // running-services-first, so "whatever is loaded" wins over cloud. Once
  // per mount, so deleting every conversation doesn't fight the user.
  const autoRef = useRef(false);
  useEffect(() => {
    // Wait for the services map: before it lands, targets would contain only
    // cloud endpoints and auto-select would skip the loaded local model.
    if (!loadedRef.current || !services || autoRef.current || !targets.length || convs.length || activeId) return;
    autoRef.current = true;
    startConv();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [services, targets, convs.length, activeId]);

  // If the conversation's target vanished (service stopped, endpoint
  // removed), retarget it to what IS loaded instead of dead-ending.
  useEffect(() => {
    if (!active || !targets.length) return;
    if (targets.some((o) => o.value === active.target)) return;
    setConvs((v) => v.map((c) => (c.id === active.id ? { ...c, target: targets[0].value } : c)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targets, active?.target]);

  const makeConv = (target: string): Conv => {
    const label = targets.find((o) => o.value === target)?.label || target;
    return { id: newId(), title: label, target, messages: [], created: Date.now() };
  };

  const startConv = () => {
    const first = targets[0]?.value || '';
    const c = makeConv(first);
    setConvs((v) => [c, ...v]);
    setActiveId(c.id);
    setError('');
  };

  const deleteConv = (id: string) => {
    setConvs((v) => v.filter((c) => c.id !== id));
    if (activeId === id) setActiveId(convs.find((c) => c.id !== id)?.id || '');
  };

  const setConvTarget = (target: string) => {
    if (!active) {
      const c = makeConv(target);
      setConvs((v) => [c, ...v]);
      setActiveId(c.id);
      return;
    }
    setConvs((v) => v.map((c) => (c.id === active.id ? { ...c, target } : c)));
  };

  const send = async () => {
    const text = input.trim();
    if (!text || busy || !active) return;
    setError('');
    setInput('');
    const withUser: Conv = { ...active, messages: [...active.messages, { role: 'user', content: text }] };
    setConvs((v) => v.map((c) => (c.id === active.id ? withUser : c)));
    setBusy(true);
    try {
      const [kind, id] = withUser.target.split(':', 2);
      const res = await fetch(getApiUrl('/api/chat'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target: kind,
          key: kind === 'service' ? id : undefined,
          id: kind === 'cloud' ? id : undefined,
          session: withUser.id,
          messages: withUser.messages.slice(-MAX_TURNS),
        }),
      });
      const d = await res.json().catch(() => ({}));
      if (!d.success) {
        setError(String(d.message || `HTTP ${res.status}`));
      } else {
        setConvs((v) =>
          v.map((c) =>
            c.id === withUser.id
              ? { ...c, messages: [...withUser.messages, { role: 'assistant', content: String(d.content || '') }] }
              : c
          )
        );
      }
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setBusy(false);
    }
  };

  const noTargets = targets.length === 0;

  // Open the Hermes Web UI bound to this conversation's profile — full
  // session tracking (every Hermes chat for that profile, resumable). In a
  // browser this opens a new tab; inside the AppImage's window it becomes an
  // extra in-app window (same bridge as every other "open UI" button).
  const openHermesUI = async () => {
    if (!active) return;
    const [kind, id] = active.target.split(':', 2);
    if (!id) return;
    const q = kind === 'cloud' ? `cloud=${encodeURIComponent(id)}` : `service=${encodeURIComponent(id)}`;
    try {
      const res = await fetch(getApiUrl(`/api/hermes/webapp-link?${q}`));
      const data = await res.json();
      if (data.success && data.url) {
        // Tab title = the engine behind the conversation (Strata, LM
        // Studio, ...); cloud endpoints fall back to the endpoint's name.
        const svc = kind === 'service' ? services?.[id] : undefined;
        const ep = kind === 'cloud' ? eps.find((e) => e.id === id) : undefined;
        openWebUI(data.url, engineLabel(svc) || ep?.name || 'Hermes Web UI', 'webui');
      }
      else alert(`${t('chat.openWebUI')}: ${data.message || 'unavailable'}`);
    } catch (e: any) {
      alert(`${t('chat.openWebUI')}: ${e?.message || String(e)}`);
    }
  };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[220px_minmax(0,1fr)] gap-3 items-start">
      {/* Conversations rail */}
      <div className="flex flex-col gap-2">
        <Button size="sm" onClick={startConv} disabled={noTargets} className="gap-1 h-8 w-full justify-start text-xs">
          <Plus className="h-3.5 w-3.5" /> {t('chat.newChat')}
        </Button>
        <div className="rounded-xl border border-border bg-card divide-y divide-border overflow-hidden">
          {convs.length === 0 && (
            <div className="p-3 text-[11px] text-muted-foreground">{t('chat.noConvs')}</div>
          )}
          {convs.map((c) => (
            <div
              key={c.id}
              className={`flex items-center gap-1 px-2 py-1.5 group ${c.id === activeId ? 'bg-accent' : 'hover:bg-accent/50'}`}
            >
              <button
                onClick={() => { setActiveId(c.id); setError(''); }}
                className="flex-1 min-w-0 text-left text-[11px] truncate cursor-pointer"
                title={c.title}
              >
                <MessageSquare className="h-3 w-3 inline mr-1 text-muted-foreground" />
                {c.title}
              </button>
              <button
                onClick={() => deleteConv(c.id)}
                className="opacity-0 group-hover:opacity-100 text-muted-foreground hover:text-destructive cursor-pointer"
                title={t('chat.deleteChat')}
              >
                <Trash2 className="h-3 w-3" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* Thread */}
      <div className="rounded-xl border border-border bg-card flex flex-col h-[calc(100vh-170px)] min-h-[380px]">
        <div className="flex items-center gap-2 px-3 py-2 border-b border-border">
          <CustomSelect
            value={active?.target || ''}
            onChange={(v) => setConvTarget(v)}
            disabled={noTargets}
            title={t('chat.modelPick') || 'Model'}
            className="flex-1 max-w-[560px]"
            triggerClassName="h-9 w-full min-w-0 border border-border bg-background px-3 text-[13px] hover:bg-muted/40"
            menuClassName="min-w-[340px] max-h-72"
            itemClassName="text-[13px] py-2"
            items={[
              ...(targets.length === 0 ? [{ value: '', label: t('chat.noTargets') }] : []),
              ...targets.map((o) => ({ value: o.value, label: o.label })),
            ]}
          />
          <Button size="sm" variant="outline" onClick={openHermesUI} disabled={!active}
            title={t('chat.openWebUI')}>
            <ExternalLink className="h-3.5 w-3.5 mr-1" />{t('chat.webUIBtn')}
          </Button>
          {busy && <span className="text-[11px] text-muted-foreground animate-pulse">{t('chat.thinking')}</span>}
        </div>

        <div className="flex-1 overflow-y-auto px-3 py-3 space-y-2">
          {!active && (
            <div className="h-full flex flex-col items-center justify-center text-center gap-1 text-muted-foreground">
              <MessageSquare className="h-8 w-8 opacity-40" />
              <div className="text-sm">{t('chat.empty')}</div>
              <div className="text-[11px]">{noTargets ? t('chat.noTargetsHint') : t('chat.emptyHint')}</div>
            </div>
          )}
          {active?.messages.map((m, i) => (
            <div key={i} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
              <div
                className={`max-w-[85%] rounded-xl px-3 py-2 text-[13px] leading-relaxed whitespace-pre-wrap break-words ${
                  m.role === 'user' ? 'bg-primary text-primary-foreground' : 'bg-muted text-foreground'
                }`}
              >
                {m.content}
              </div>
            </div>
          ))}
          {error && (
            <div className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-[12px] text-destructive break-words">
              {error}
            </div>
          )}
          <div ref={endRef} />
        </div>

        <div className="border-t border-border p-2 flex gap-2 items-end">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                send();
              }
            }}
            placeholder={t('chat.placeholder')}
            rows={2}
            disabled={!active || busy}
            className="flex-1 resize-none rounded-lg border border-border bg-background px-3 py-2 text-[13px] text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-1 focus:ring-ring"
          />
          <Button size="sm" onClick={send} disabled={!active || busy || !input.trim()} className="h-9 gap-1">
            <Send className="h-3.5 w-3.5" /> {busy ? t('chat.thinking') : t('chat.send')}
          </Button>
        </div>
      </div>
    </div>
  );
}
