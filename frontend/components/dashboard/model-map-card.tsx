'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle, CheckCircle2, ChevronDown, FolderOpen, FolderSearch, RefreshCw, ScanSearch, Trash2,
} from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { Badge } from '@/components/ui/badge';
import { CollapsibleCard } from '@/components/dashboard/collapsible-card';

interface MapModel {
  name: string;
  path?: string | null;
  size_gb?: number;
  format?: string;
  source?: string;
  loader?: string;
  from_service?: string;
  // Store-managed catalog entries carry this: true = the engine's data dir
  // really holds the weights (the map only lists installed ones).
  downloaded?: boolean;
}

interface RogueFile {
  path: string;
  size_gb: number;
  format: string;
}

interface ScanState {
  running?: boolean;
  checked?: number;
  elapsed_s?: number | null;
  finished_at?: string | null;
  rogue?: RogueFile[];
  last_error?: string | null;
}

interface MapLocation {
  path: string;
  models: MapModel[];
  count: number;
  total_gb: number;
}

interface MapResponse {
  locations: MapLocation[];
  store: MapModel[];
  total_models: number;
  total_gb: number;
}

interface Group {
  key: string;
  label: string;
  models: MapModel[];
  totalGb: number;
}

// System data section (docker / venvs / agent memory / chats)
// — typed exactly as the backend returns it.
interface SystemData {
  docker: {
    images: { name: string; size_gb: number }[];
    images_total_gb: number;
    containers: { name: string; status: string; size_gb: number }[];
    containers_total_gb: number;
    volumes: { name: string; size_gb: number }[];
    volumes_total_gb: number;
  };
  venvs: { path: string; size_gb: number }[];
  chats: { name: string; files: number; size_gb: number }[];
  memory: { openviking: { path: string; size_gb: number; workspace_gb: number; models_gb: number } };
  computed_at: string;
}
// Shaped display row for a System data sub-group.
interface SysRow {
  name: string;
  size_gb: number;
  sub?: string;
  path?: string;
}

// One labelled sub-group inside the System data section — indented under
// the section header, collapsible (defaults CLOSED, like the map locations).
function SysGroup({ title, rows, totalGb, open, onToggle, note, reveal }: {
  title: string; rows: SysRow[]; totalGb: number; open: boolean;
  onToggle: () => void; note?: string; reveal: (p?: string | null) => void;
}) {
  const { t } = useLang();
  return (
    <div className="pl-2.5">
      <button
        onClick={onToggle}
        className="w-full flex items-center gap-1.5 text-xs py-0.5 rounded hover:bg-muted/40 transition-colors"
      >
        <ChevronDown
          size={11}
          className={`text-muted-foreground shrink-0 transition-transform ${open ? '' : '-rotate-90'}`}
        />
        <span className="flex-1 text-left font-medium">
          {title}
        </span>
        <span className="text-muted-foreground shrink-0 tabular-nums">
          {rows.length} · {totalGb.toFixed(1)} GB
        </span>
      </button>
      {open && (
        <div className="pl-4 pb-0.5 space-y-0.5 max-h-40 overflow-y-auto">
          {note && (
            <div className="text-[10px] text-muted-foreground">
              {note}
            </div>
          )}
          {rows.map((r, i) => (
            <div key={i} className="flex items-center gap-2 text-xs py-0.5">
              {r.path ? (
                <button
                  type="button"
                  title={`${r.path} — ${t('map.reveal')}`}
                  onClick={() => reveal(r.path)}
                  className="flex-1 truncate text-left text-muted-foreground/80 hover:text-foreground hover:underline transition-colors"
                >
                  {r.name}
                </button>
              ) : (
                <span className="flex-1 truncate" title={r.name}>
                  {r.name}
                </span>
              )}
              {r.sub && (
                <span className="text-[10px] text-muted-foreground shrink-0 max-w-[45%] truncate">
                  {r.sub}
                </span>
              )}
              <span className="w-20 shrink-0 text-right tabular-nums">
                {r.size_gb.toFixed(2)} GB
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// localStorage mirror of the expanded-sections state (fast initial value).
const MAP_EXP_KEY = 'llm-manager.model-map.expanded';
// Pseudo-location key so the rogue section remembers open/closed too.
const ROGUE_KEY = '__rogue__';
// Pseudo-key for the System data block (Docker / venvs / memory / chats) —
// collapsed by default like everything else, open state remembered.
const SYS_KEY = '__system__';

export function ModelMapCard() {
  const { t } = useLang();
  const [map, setMap] = useState<MapResponse | null>(null);
  const [scan, setScan] = useState<ScanState | null>(null);
  // Location sections default collapsed; which ones are open is remembered —
  // localStorage for an instant restore, the settings store as the durable
  // source of truth (some browser setups wipe localStorage on launch).
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => {
    try {
      return JSON.parse(localStorage.getItem(MAP_EXP_KEY) || '{}');
    } catch {
      return {};
    }
  });
  // Once the user toggles, late-arriving server state must not clobber it.
  const touched = useRef(false);
  useEffect(() => {
    let cancelled = false;
    getSettings()
      .then((s) => {
        if (cancelled || touched.current) return;
        setExpanded(
          Object.fromEntries((s?.model_map_expanded || []).map((k) => [k, true]))
        );
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, []);
  useEffect(() => {
    if (!touched.current) return;
    try {
      localStorage.setItem(MAP_EXP_KEY, JSON.stringify(expanded));
    } catch { /* private mode */ }
    saveSettings({
      model_map_expanded: Object.keys(expanded).filter((k) => expanded[k]),
    }).catch(() => {});
  }, [expanded]);
  const toggleSection = (key: string) => {
    touched.current = true;
    // Every section — locations and rogue alike — defaults CLOSED; the
    // user's opens are remembered (toggle the effective state, not the
    // raw flag, so an untouched section toggles to open).
    const open = !!expanded[key];
    setExpanded((e) => ({ ...e, [key]: !open }));
  };

  const load = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/models/map'));
      const d = await res.json();
      setMap(d && Array.isArray(d.locations) ? d : null);
    } catch {
      /* backend restarting */
    }
  }, []);

  const loadScan = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/models/scan'));
      setScan(await res.json());
    } catch {
      /* backend restarting */
    }
  }, []);

  // Open a path's containing folder in the desktop file manager (the
  // backend opens the parent for files). Loopback-only endpoint.
  const reveal = useCallback((p?: string | null) => {
    if (!p) return;
    fetch(getApiUrl('/api/models/map/reveal'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: p }),
    }).catch(() => { /* backend restarting */ });
  }, []);

  // Model scan locations: auto-discovered drive mounts (+ their scan toggle)
  // and the configured dirs. Read from /api/models/scan-roots.
  const [roots, setRoots] = useState<{
    auto: boolean;
    drives: { path: string; device: string; size_gb: number; free_gb: number; scanned: boolean }[];
    gguf_dirs: string[];
    model_map_dirs: string[];
  } | null>(null);
  const loadRoots = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/models/scan-roots'));
      const d = await res.json();
      if (d?.success) setRoots(d);
    } catch {
      /* backend restarting */
    }
  }, []);
  const patchRoots = useCallback(async (body: Record<string, unknown>) => {
    try {
      await fetch(getApiUrl('/api/models/scan-roots'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch { /* ignore */ }
    loadRoots();
  }, [loadRoots]);

  // System data: docker images/containers/volumes, python venvs, OpenViking
  // memory, chat files. Loaded on mount (the backend serves the persisted
  // scan instantly) and re-polled every 2 min so the visible rows update
  // in place; refresh re-fetches with a forced rescan.
  const [system, setSystem] = useState<SystemData | null>(null);
  const [sysLoading, setSysLoading] = useState(false);
  const systemRef = useRef<SystemData | null>(null);
  systemRef.current = system;
  const loadSystem = useCallback(async (force = false) => {
    setSysLoading(true);
    try {
      const res = await fetch(getApiUrl('/api/models/map/system' + (force ? '?refresh=1' : '')));
      setSystem(await res.json());
    } catch {
      /* backend restarting */
    }
    setSysLoading(false);
  }, []);
  // Load once on mount, then keep the always-visible section fresh.
  useEffect(() => {
    loadSystem();
    const id = setInterval(() => loadSystem(), 120_000);
    return () => clearInterval(id);
  }, [loadSystem]);
  // Open/closed state of the System data sub-groups (default: all closed).
  const [sysGroups, setSysGroups] = useState<Record<string, boolean>>({});
  const toggleSysGroup = (k: string) =>
    setSysGroups((s) => ({ ...s, [k]: !s[k] }));

  // Trashcan: untrack (hide from the map) or delete from the drive.
  const [trash, setTrash] = useState<{
    path: string;
    name: string;
    sizeGb: number;
    inUse: boolean;
    files?: number;
    freedGb?: number;
    busy?: boolean;
    error?: string;
  } | null>(null);

  const openTrash = (path: string, name: string, sizeGb: number, inUse = false) => {
    setTrash({ path, name, sizeGb, inUse });
    if (!inUse) {
      // Dry run: how many files does this model actually span (shards/layers)?
      fetch(getApiUrl('/api/models/map/delete'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, dry_run: true }),
      })
        .then((r) => r.json())
        .then((d) => {
          if (d.success) setTrash((t) => (t && t.path === path ? { ...t, files: d.files.length, freedGb: d.freed_gb } : t));
        })
        .catch(() => {});
    }
  };

  // Untrack: hide from the map + rogue list. The file stays on disk.
  const untrack = (path: string) => {
    fetch(getApiUrl('/api/models/map/ignore'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    })
      .then((r) => r.json())
      .then((d) => {
        if (d.success) {
          setTrash(null);
          load();
          loadScan();
        }
      })
      .catch(() => {});
  };

  // Delete from the drive — the backend re-checks the in-use guard and
  // removes the whole shard/layer group.
  const deleteFromDrive = () => {
    if (!trash) return;
    const { path } = trash;
    setTrash((t) => (t ? { ...t, busy: true, error: undefined } : t));
    fetch(getApiUrl('/api/models/map/delete'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    })
      .then((r) => r.json())
      .then((d) => {
        if (d.success) {
          setTrash(null);
          load();
          loadScan();
        } else {
          setTrash((t) => (t && t.path === path ? { ...t, busy: false, error: d.error } : t));
        }
      })
      .catch(() => setTrash((t) => (t && t.path === path ? { ...t, busy: false, error: 'request failed' } : t)));
  };

  useEffect(() => {
    load();
    loadScan();
    loadRoots();
  }, [load, loadScan, loadRoots]);

  // Poll while a scan is running.
  useEffect(() => {
    if (!scan?.running) return;
    const id = setInterval(loadScan, 2000);
    return () => clearInterval(id);
  }, [scan?.running, loadScan]);

  const startScan = async () => {
    try {
      await fetch(getApiUrl('/api/models/scan'), { method: 'POST' });
      await loadScan();
    } catch { /* ignore */ }
  };

  // The backend groups by top-level drive location (per-repo folders
  // roll up into their parent); we only add the store bucket.
  const { groups, totalModels, totalGb } = useMemo(() => {
    if (!map) return { groups: [] as Group[], totalModels: 0, totalGb: 0 };
    const gs: Group[] = map.locations.map((l) => ({
      key: l.path,
      label: l.path,
      models: l.models,
      totalGb: l.total_gb,
    }));
    if (map.store.length > 0) {
      const storeGb = map.store.reduce((sum, m) => sum + (m.size_gb || 0), 0);
      gs.push({
        key: 'store',
        label: t('map.store'),
        models: map.store,
        totalGb: storeGb,
      });
    }
    return { groups: gs, totalModels: map.total_models, totalGb: map.total_gb };
  }, [map, t]);

  // Every section defaults CLOSED; opens are remembered per browser +
  // settings store (see MAP_EXP_KEY).
  const rogueOpen = expanded[ROGUE_KEY] === true;
  const maxGb = Math.max(...groups.map((g) => g.totalGb), 1);
  const rogue = scan?.rogue || [];
  const rogueTotalGb = rogue.reduce((s, f) => s + (f.size_gb || 0), 0);
  // System data section totals (docker + venvs + memory + chats).
  const sysTotalGb = system
    ? system.docker.images_total_gb + system.docker.containers_total_gb + system.docker.volumes_total_gb
      + system.venvs.reduce((s, v) => s + v.size_gb, 0)
      + system.chats.reduce((s, c) => s + c.size_gb, 0)
      + system.memory.openviking.size_gb
    : 0;
  const sysCount = system
    ? system.docker.images.length + system.docker.containers.length + system.docker.volumes.length
      + system.venvs.length + system.chats.length + 1
    : 0;
  // Path relative to the location root (full path as fallback).
  const relPath = (p: string, root: string) =>
    p.startsWith(root + '/') ? p.slice(root.length + 1) : p;
  // Collapsed by default, like the installer cards: the header row is the
  // title card, the whole inventory lives in the body.
  const [mapOpen, setMapOpen] = useState(true);

  return (
    <>
      <CollapsibleCard
        icon={<FolderSearch className="h-4 w-4 text-primary" />}
        title={t('map.title')}
        headerRight={
          <div className="flex items-center gap-1.5">
            <button
              onClick={(e) => { e.stopPropagation(); startScan(); }}
              disabled={scan?.running}
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium bg-primary text-primary-foreground hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed transition-opacity"
            >
              <ScanSearch size={13} className={scan?.running ? 'animate-pulse' : ''} />
              {scan?.running
                ? t('map.scanning', { n: scan.checked || 0 })
                : t('map.scan')}
            </button>
            <button
              onClick={(e) => { e.stopPropagation(); load(); if (systemRef.current) loadSystem(true); }}
              title={t('map.refresh')}
              className="p-1.5 rounded-md hover:bg-muted transition-colors"
            >
              <RefreshCw size={13} className="text-muted-foreground" />
            </button>
          </div>
        }
        statusBadges={
          map ? (
            <Badge variant="secondary">
              {t('map.summary', { n: totalModels, gb: totalGb.toFixed(1) })}
            </Badge>
          ) : (
            <span className="text-xs text-muted-foreground">…</span>
          )
        }
        expanded={mapOpen}
        bare
        onToggle={() => setMapOpen((o) => !o)}
      >

      {map === null ? (
        <div className="text-xs text-muted-foreground py-2">…</div>
      ) : totalModels === 0 ? (
        <div className="text-xs text-muted-foreground py-2">{t('map.noModels')}</div>
      ) : (
        <>
          {/* Per-location model lists — header row carries the size bar */}
          <div className="space-y-0.5">
            {groups.map((g) => (
              <div key={g.key} className="rounded-md border border-border/60">
                <div
                  onClick={() => toggleSection(g.key)}
                  className="flex items-center gap-2 px-2 py-1 text-xs hover:bg-muted/50 transition-colors cursor-pointer"
                >
                  <ChevronDown
                    size={12}
                    className={`text-muted-foreground shrink-0 transition-transform ${
                      expanded[g.key] ? '' : '-rotate-90'
                    }`}
                  />
                  <span className="truncate min-w-0 text-left" title={g.label}>
                    {g.label}
                  </span>
                  <span className="w-14 shrink-0 h-1.5 rounded-full bg-muted overflow-hidden">
                    <span
                      className="block h-full bg-primary/60 rounded-full"
                      style={{ width: `${Math.max((g.totalGb / maxGb) * 100, 4)}%` }}
                    />
                  </span>
                  <span className="flex-1" />
                  {g.key !== 'store' && (
                    <button
                      type="button"
                      title={t('map.reveal')}
                      onClick={(e) => { e.stopPropagation(); reveal(g.key); }}
                      className="p-0.5 rounded text-muted-foreground/50 hover:text-foreground transition-colors shrink-0"
                    >
                      <FolderOpen size={12} />
                    </button>
                  )}
                  <span className="text-muted-foreground shrink-0 tabular-nums">
                    {t('map.modelsN', { n: g.models.length })}
                    {' · '}{g.totalGb.toFixed(1)} GB
                  </span>
                </div>
                {expanded[g.key] && (
                  <div className="px-2 pb-1.5 space-y-0.5 max-h-40 overflow-y-auto">
                    {g.models.map((m) => (
                      <div
                        key={`${m.name}|${m.path || ''}`}
                        className="flex items-center gap-2 text-xs py-0.5"
                      >
                          <span
                            className="max-w-[38%] shrink-0 truncate"
                            title={m.name}
                          >
                            {m.name}
                          </span>
                          {m.downloaded && (
                            <span className="shrink-0 inline-flex" title="Installed — weights are on disk">
                              <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                            </span>
                          )}
                          {m.from_service && (
                            <span className="px-1.5 py-px rounded-full bg-primary/15 text-primary text-[10px] shrink-0">
                              {t('map.usedBy', { name: m.from_service })}
                            </span>
                          )}
                          {m.path && (
                            <button
                              type="button"
                              title={`${m.path} — ${t('map.reveal')}`}
                              onClick={() => reveal(m.path)}
                              className="flex-1 min-w-0 truncate text-left text-[10px] text-muted-foreground/70 hover:text-foreground hover:underline transition-colors"
                            >
                              {relPath(m.path, g.label)}
                            </button>
                          ) || <span className="flex-1" />}
                          {m.format && (
                            <span title={m.format} className="text-[10px] text-muted-foreground w-14 text-right shrink-0 uppercase truncate">
                              {m.format}
                            </span>
                          )}
                          <span className="w-16 text-right tabular-nums shrink-0">
                            {(m.size_gb || 0).toFixed(1)} GB
                          </span>
                          {m.path && (
                            <button
                              type="button"
                              title={t('map.ignoreTitle')}
                              onClick={() => {
                                if (m.path) openTrash(m.path, m.name, m.size_gb || 0, !!m.from_service);
                              }}
                              className="p-0.5 -m-0.5 rounded text-muted-foreground/30 hover:text-red-400 transition-colors shrink-0"
                            >
                              <Trash2 size={12} />
                            </button>
                          )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>
        </>
      )}

      {/* Rogue models from the system scan */}
      {scan?.running ? (
        <div className="text-xs text-muted-foreground flex items-center gap-2 pt-1">
          <ScanSearch size={13} className="animate-pulse" />
          {t('map.scanning', { n: scan.checked || 0 })}
          {scan.elapsed_s != null && ` · ${Math.floor(scan.elapsed_s / 60)}m ${scan.elapsed_s % 60}s`}
        </div>
      ) : rogue.length > 0 ? (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/5">
          <button
            type="button"
            onClick={() => toggleSection(ROGUE_KEY)}
            className="w-full flex items-center gap-2 px-2 py-1 text-xs hover:bg-amber-500/5 transition-colors"
          >
            <ChevronDown
              size={12}
              className={`text-amber-500 transition-transform ${
                rogueOpen ? '' : '-rotate-90'
              }`}
            />
            <AlertTriangle size={13} className="text-amber-500 shrink-0" />
            <span className="font-medium text-amber-600 dark:text-amber-400 shrink-0">
              {t('map.rogue', { n: rogue.length })}
            </span>
            <span className="text-muted-foreground flex-1 truncate text-left">
              {t('map.rogueHint')}
            </span>
            <span className="tabular-nums shrink-0">
              {rogueTotalGb.toFixed(1)} GB
            </span>
          </button>
          {rogueOpen && (
            <div className="px-2 pb-1.5 space-y-0.5 max-h-36 overflow-y-auto">
              {[...rogue]
                .sort((a, b) => b.size_gb - a.size_gb)
                .map((f) => (
                  <div key={f.path} className="flex items-center gap-2 text-xs py-0.5">
                    <button
                      type="button"
                      title={`${f.path} — ${t('map.reveal')}`}
                      onClick={() => reveal(f.path)}
                      className="flex-1 min-w-0 truncate text-left text-muted-foreground/80 hover:text-foreground hover:underline transition-colors"
                    >
                      {f.path}
                    </button>
                    <span title={f.format} className="text-[10px] text-muted-foreground w-14 text-right shrink-0 uppercase truncate">
                      {f.format}
                    </span>
                    <span className="w-16 text-right tabular-nums shrink-0">
                      {f.size_gb.toFixed(1)} GB
                    </span>
                    <button
                      type="button"
                      title={t('map.ignoreTitle')}
                      onClick={() => openTrash(f.path, f.path.split('/').pop() || f.path, f.size_gb || 0)}
                      className="p-0.5 -m-0.5 rounded text-muted-foreground/40 hover:text-red-400 transition-colors shrink-0"
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
            </div>
          )}
        </div>
      ) : scan?.finished_at ? (
        <div className="text-xs text-muted-foreground pt-1 flex items-center gap-2">
          <ScanSearch size={13} />
          {t('map.noRogue')}
          <span className="opacity-60">
            {t('map.lastScan', { when: scan.finished_at })}
          </span>
        </div>
      ) : null}

      {/* System data: Docker, venvs, agent memory, chat files — collapsible,
          collapsed by default; the header keeps the count/scan readout. */}
      <div className="rounded-md border border-border/60">
        <button
          type="button"
          onClick={() => toggleSection(SYS_KEY)}
          className="w-full flex items-center gap-2 px-2 py-1 text-xs hover:bg-muted/50 transition-colors"
        >
          <ChevronDown
            size={12}
            className={`text-muted-foreground shrink-0 transition-transform ${
              expanded[SYS_KEY] ? '' : '-rotate-90'
            }`}
          />
          <span className="truncate flex-1 text-left">
            {t('map.sysTitle')}
          </span>
          {system ? (
            <span className="text-muted-foreground shrink-0 tabular-nums">
              {t('map.sysSummary', { n: sysCount, gb: sysTotalGb.toFixed(1) })}
            </span>
          ) : (
            <span className="flex items-center gap-1.5 text-muted-foreground shrink-0">
              <RefreshCw size={11} className="animate-spin" />
              {t('map.sysLoading')}
            </span>
          )}
        </button>
        {expanded[SYS_KEY] && (
          <div className="px-2 pb-1.5 space-y-0.5 max-h-44 overflow-y-auto">
          {!system ? (
            <div className="text-xs text-muted-foreground py-1.5 animate-pulse">
              · · ·
            </div>
          ) : (
              <>
                <SysGroup
                  reveal={reveal}
                  title={t('map.dockerImages')}
                  rows={system.docker.images}
                  totalGb={system.docker.images_total_gb}
                  open={!!sysGroups.images}
                  onToggle={() => toggleSysGroup('images')}
                />
                <SysGroup
                  reveal={reveal}
                  title={t('map.dockerContainers')}
                  rows={system.docker.containers.map((c) => ({ name: c.name, size_gb: c.size_gb, sub: c.status }))}
                  totalGb={system.docker.containers_total_gb}
                  open={!!sysGroups.containers}
                  onToggle={() => toggleSysGroup('containers')}
                />
                <SysGroup
                  reveal={reveal}
                  title={t('map.dockerVolumes')}
                  rows={system.docker.volumes}
                  totalGb={system.docker.volumes_total_gb}
                  open={!!sysGroups.volumes}
                  onToggle={() => toggleSysGroup('volumes')}
                />
                <SysGroup
                  reveal={reveal}
                  title={t('map.venvs')}
                  rows={system.venvs.map((v) => ({ name: v.path.replace(/^\/home\/[^/]+/, '~'), size_gb: v.size_gb, path: v.path }))}
                  totalGb={system.venvs.reduce((s, v) => s + v.size_gb, 0)}
                  open={!!sysGroups.venvs}
                  onToggle={() => toggleSysGroup('venvs')}
                />
                {/* Agent memory (OpenViking) — the "this does memory stuff" spot */}
                {(() => {
                  const ov = system.memory.openviking;
                  const dataGb = ov.workspace_gb + ov.models_gb;
                  return (
                    <SysGroup
                  reveal={reveal}
                      title={t('map.openviking')}
                      rows={[
                        { name: t('map.ovData'), size_gb: dataGb, path: ov.path },
                        { name: t('map.ovVenv'), size_gb: Math.max(ov.size_gb - dataGb, 0) },
                      ]}
                      totalGb={ov.size_gb}
                      open={!!sysGroups.memory}
                      onToggle={() => toggleSysGroup('memory')}
                      note={t('map.openvikingNote')}
                    />
                  );
                })()}
                <SysGroup
                  reveal={reveal}
                  title={t('map.chats')}
                  rows={system.chats.map((c) => ({ name: c.name, size_gb: c.size_gb, sub: t('map.filesN', { n: c.files }) }))}
                  totalGb={system.chats.reduce((s, c) => s + c.size_gb, 0)}
                  open={!!sysGroups.chats}
                  onToggle={() => toggleSysGroup('chats')}
                />
              </>
          )}
          </div>
        )}
      </div>

      {/* Model scan locations: auto-discovered drive mounts (+ per-drive
          toggle) and the configured scan dirs. Drives appearing here get
          walked by the model scans; downloads can target them too. */}
      {roots && (roots.drives.length > 0 || roots.model_map_dirs.length > 0) && (
        <div className="rounded-md border border-border/60">
          <div className="w-full flex items-center gap-2 px-2 py-1 text-xs">
            <span className="truncate flex-1 text-left">{t('map.rootsTitle')}</span>
            <label className="flex items-center gap-1.5 text-muted-foreground cursor-pointer shrink-0">
              <input
                type="checkbox"
                className="h-3 w-3 rounded border-input"
                checked={roots.auto}
                onChange={(e) => patchRoots({ auto: e.target.checked })}
              />
              {t('map.rootsAuto')}
            </label>
          </div>
          <div className="px-2 pb-1.5 space-y-0.5">
            {roots.drives.map((d) => (
              <label key={d.path} className="flex items-center gap-2 text-xs py-0.5 cursor-pointer">
                <input
                  type="checkbox"
                  className="h-3 w-3 rounded border-input"
                  checked={d.scanned}
                  onChange={(e) => patchRoots({ path: d.path, scanned: e.target.checked })}
                />
                <span className="flex-1 truncate text-muted-foreground" title={d.device}>{d.path}</span>
                <span className="text-[10px] text-muted-foreground/70 tabular-nums shrink-0">
                  {d.size_gb} GB · {d.free_gb} GB
                </span>
              </label>
            ))}
            {(roots.gguf_dirs.length > 0 || roots.model_map_dirs.length > 0) && (
              <div className="text-[10px] text-muted-foreground/70 pt-1 leading-relaxed break-all">
                {t('map.rootsConfigured')}: {[...roots.gguf_dirs, ...roots.model_map_dirs].join(', ')}
              </div>
            )}
          </div>
        </div>
      )}
      </CollapsibleCard>

      {/* Trashcan dialog: untrack only, or delete from the drive */}
      <Dialog open={!!trash} onOpenChange={(o) => { if (!o) setTrash(null); }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="text-base">{t('map.trashTitle')}</DialogTitle>
            <DialogDescription className="whitespace-pre-line pt-1">
              {trash?.name}
              {'\n'}
              {t('map.trashBody')}
            </DialogDescription>
          </DialogHeader>
          {trash && !trash.inUse && (
            <div className="text-xs text-muted-foreground rounded-md bg-muted/60 px-2.5 py-1.5">
              {trash.files != null
                ? t('map.delTarget', { n: trash.files, gb: trash.freedGb?.toFixed(1) ?? '—' })
                : trash.sizeGb.toFixed(1) + ' GB'}
            </div>
          )}
          {trash?.inUse && (
            <div className="text-xs text-amber-600 dark:text-amber-400 rounded-md bg-amber-500/10 px-2.5 py-1.5">
              {t('map.delInUse')}
            </div>
          )}
          {trash?.error && (
            <div className="text-xs text-red-500 rounded-md bg-red-500/10 px-2.5 py-1.5">{trash.error}</div>
          )}
          <DialogFooter>
            <button
              type="button"
              onClick={() => setTrash(null)}
              className="px-3 py-1.5 rounded-md text-xs font-medium border border-border hover:bg-muted transition-colors"
            >
              {t('map.btnCancel')}
            </button>
            <button
              type="button"
              onClick={() => trash && untrack(trash.path)}
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-muted hover:bg-muted/70 transition-colors"
            >
              {t('map.btnUntrack')}
            </button>
            <button
              type="button"
              onClick={deleteFromDrive}
              disabled={!!trash?.inUse || !!trash?.busy}
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-red-600 text-white hover:bg-red-500 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {trash?.busy ? t('map.delBusy') : t('map.btnDelete')}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
