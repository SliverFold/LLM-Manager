'use client';

// ── Media Curation ─────────────────────────────────────────────────────────
// Everything the media generators (ComfyUI + installed media backends + the
// custom watch folders in platform config) produced, in one browsable card:
// loose files as tiles, numbered frame-dumps as one collapsed row each.
// Click → lightbox (image/video/audio), hover → select, and anything can go
// to the desktop Trash (restorable) or be revealed in the file manager.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ChevronDown, ChevronLeft, ChevronRight, Film, FolderOpen,
  Mic, Play, RefreshCw, Search, Trash2, Volume2, VolumeX, X,
} from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import {
  Dialog, DialogContent, DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { CustomSelect } from '@/components/ui/custom-select';
import { CollapsibleCard } from '@/components/dashboard/collapsible-card';

interface GalleryFile {
  path: string;
  name: string;
  folder: string;
  app: string;
  kind: 'image' | 'video' | 'audio';
  size: number;
  mtime: number;
  ext: string;
}

interface GallerySeq {
  path: string;
  name: string;
  folder: string;
  app: string;
  count: number;
  size: number;
  mtime: number;
  kind: 'image' | 'video' | 'audio';
  sample: string;
  ext: string;
}

interface GalleryRoot {
  app: string;
  path: string;
  files: number;
  sequences: number;
  size: number;
}

interface GalleryData {
  success: boolean;
  at: number;
  roots: GalleryRoot[];
  totals: { files: number; sequences: number; size: number };
  // Absent/true when ffmpeg is on the box. False = no ffmpeg: video previews
  // cannot be made, so the card says so instead of showing blank tiles.
  ffmpeg?: boolean;
  filtered: number;
  files: GalleryFile[];
  sequences: GallerySeq[];
}

const OPEN_KEY = 'dashboard.mediaCurationOpen';
const SOUND_KEY = 'dashboard.mediaCurationSound';
const SEQ_OPEN_KEY = 'dashboard.mediaSeqOpen.v2'; // v2: default flipped to
// collapsed in 0.5.369; the old key auto-saved '1' on mount, so bumping the
// key is what actually makes existing browsers start collapsed once.
// The gallery query loads up to 300 files; the tile box renders them in
// batches of 50 and extends as the box is scrolled (no 'load more' click).
const PAGE = 300;
const BATCH = 50;

const fmtSize = (n: number) =>
  n >= 1e9 ? (n / 2 ** 30).toFixed(2) + ' GB'
    : n >= 1e6 ? (n / 2 ** 20).toFixed(1) + ' MB'
      : n >= 1e3 ? (n / 2 ** 10).toFixed(0) + ' KB' : n + ' B';

const fmtDate = (t: number) => {
  const d = new Date(t * 1000);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
};

const thumbUrl = (path: string, mtime: number) =>
  getApiUrl(`/api/media/gallery/thumb?path=${encodeURIComponent(path)}&t=${Math.floor(mtime)}`);
const fileUrl = (path: string) =>
  getApiUrl(`/api/media/gallery/file?path=${encodeURIComponent(path)}`);
/* WebM copy of a clip, made by the Manager on demand (media_gallery.preview_for).
 * Needed because the Manager's own desktop window is a QtWebEngine view and that
 * build ships without proprietary codecs: canPlayType('video/mp4;
 * codecs="avc1.42E01E"') answers '' there, so an MP4 lightbox is a black frame
 * plus MEDIA_ERR_SRC_NOT_SUPPORTED — "none of the videos play" — while the very
 * same file plays in Chrome/Firefox/Edge and on a phone. Ask, never assume:
 * probe the engine (below) and only request a copy when it cannot decode what
 * the file actually is; a real browser never costs a transcode. */
const previewUrl = (path: string) =>
  getApiUrl(`/api/media/gallery/preview?path=${encodeURIComponent(path)}`);

export function MediaCurationCard() {
  const { t } = useLang();
  const [open, setOpen] = useState(() => localStorage.getItem(OPEN_KEY) === '1');
  const [data, setData] = useState<GalleryData | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [err, setErr] = useState('');
  const [type, setType] = useState<'all' | 'image' | 'video' | 'audio'>(() => {
    try { const v = localStorage.getItem('mc.type'); return v === 'image' || v === 'video' || v === 'audio' ? v : 'all'; } catch { return 'all'; }
  });
  const [app, setApp] = useState('');
  const [sort, setSort] = useState<'newest' | 'oldest' | 'largest'>(() => {
    try { const v = localStorage.getItem('mc.sort'); return v === 'oldest' || v === 'largest' ? v : 'newest'; } catch { return 'newest'; }
  });
  useEffect(() => { try { localStorage.setItem('mc.type', type); localStorage.setItem('mc.sort', sort); } catch {} }, [type, sort]);
  const [q, setQ] = useState('');
  const [shown, setShown] = useState(BATCH);
  // Frame Sequences section: its own fold inside the card (the sequence list
  // grows with every frame dump; the tiles are the thing people browse).
  const [seqOpen, setSeqOpen] = useState(() => {
    try { return localStorage.getItem(SEQ_OPEN_KEY) === '1'; } catch { return false; }
  });
  const toggleSeq = () => setSeqOpen((v) => !v);
  useEffect(() => {
    try { localStorage.setItem(SEQ_OPEN_KEY, seqOpen ? '1' : '0'); } catch {}
  }, [seqOpen]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [view, setView] = useState<GalleryFile | null>(null);
  /* What this window can decode, and how many sources we have given up on for
     the clip on screen. An engine with H.264 (any real browser, Edge's WebView2
     on Windows) gets the file itself; one without it (the AppImage's
     QtWebEngine) gets the WebM copy first and the raw file as the last try.

     The canPlayType STRING check alone is not enough: some engines (the
     headless-shell family, some QtWebEngine builds) answer 'probably' and then
     stall forever on a real file — no loadeddata, no error, just a dead player
     that reads as "play does nothing". So when the heuristic says yes we
     PROVE it: decode the backend's 0.3 s test clip (/codec-test.mp4) and
     require loadeddata within 3 s. Loadeddata (readyState >= 2) means a frame
     actually came out of the decoder — the only honest signal there is. */
  const [codecs, setCodecs] = useState(() => {
    try {
      return {
        video: !!document.createElement('video').canPlayType('video/mp4; codecs="avc1.42E01E"'),
        audio: !!document.createElement('audio').canPlayType('audio/mpeg'),
      };
    } catch {
      return { video: true, audio: true };
    }
  });
  useEffect(() => {
    if (!codecs.video) return;  // heuristic already said no; preview chain it is
    const v = document.createElement('video');
    let settled = false;
    const finish = (ok: boolean) => {
      if (settled) return;
      settled = true;
      v.removeAttribute('src'); v.load();
      if (!ok) setCodecs((c) => ({ ...c, video: false }));
    };
    const timer = setTimeout(() => finish(false), 3000);
    v.muted = true;
    v.preload = 'auto';
    v.addEventListener('loadeddata', () => { clearTimeout(timer); finish(true); });
    v.addEventListener('error', () => { clearTimeout(timer); finish(false); });
    v.src = getApiUrl('/api/media/gallery/codec-test.mp4');
    return () => { clearTimeout(timer); settled = true; v.removeAttribute('src'); v.load(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [srcTry, setSrcTry] = useState(0);
  const [forcePreview, setForcePreview] = useState(false);
  useEffect(() => { setSrcTry(0); setForcePreview(false); }, [view?.path]);
  const mediaSrcs = (f: GalleryFile) => {
    const ext = (f.name.split('.').pop() || '').toLowerCase();
    if (['webm', 'ogg', 'oga', 'opus', 'wav'].includes(ext)) return [fileUrl(f.path)];
    if (f.kind === 'video' && codecs.video && !forcePreview && ['mp4', 'm4v', 'mov'].includes(ext)) return [fileUrl(f.path)];
    if (f.kind === 'audio' && codecs.audio && ['mp3', 'm4a', 'aac'].includes(ext)) return [fileUrl(f.path)];
    return [previewUrl(f.path), fileUrl(f.path)];
  };
  const isMedia = !!view && (view.kind === 'video' || view.kind === 'audio');
  const srcs = isMedia ? mediaSrcs(view as GalleryFile) : [];
  const srcIdx = Math.min(srcTry, Math.max(srcs.length - 1, 0));
  const playFailed = isMedia && srcs.length > 0 && srcTry >= srcs.length;
  /* Stall watchdog: a broken decoder accepts a <video> src and then does
     NOTHING — no loadeddata, no error (that is precisely how the lying
     canPlayType engines treat real files; a wedged network load looks the
     same). onError alone would never advance the source chain, so if the
     element on screen has not produced a decodable frame within 4 s we move
     to the next source ourselves — the WebM copy loads where the original
     stalled. */
  useEffect(() => {
    if (!view || view.kind !== 'video' || playFailed) return;
    const t = setTimeout(() => {
      const el = vidRef.current;
      if (!el || el.readyState >= 2) return;
      // Chain left to try? walk it. Chain exhausted but still MP4 with no
      // fallback? promote to the WebM copy and retry once (the probe passed,
      // yet THIS file will not decode — often a profile/hardware-decode gap).
      if (srcIdx < srcs.length - 1) setSrcTry((n) => n + 1);
      else if (!forcePreview && ['mp4', 'm4v', 'mov'].includes((view.name.split('.').pop() || '').toLowerCase())) setForcePreview(true);
    }, 4000);
    return () => clearTimeout(t);
  }, [view?.path, srcIdx, playFailed, srcs.length, forcePreview]);
  /* Lightbox sound, OFF until the user asks for it — the video element has to
     start muted or no browser will start it by itself at all (see the lightbox
     below). Remembered per browser so an unmuted session stays unmuted. */
  const [sound, setSound] = useState(() => {
    try { return localStorage.getItem(SOUND_KEY) === '1'; } catch { return false; }
  });
  const vidRef = useRef<HTMLVideoElement | null>(null);
  const debounce = useRef<ReturnType<typeof setTimeout> | null>(null);

  const toggle = () => setOpen((v) => {
    localStorage.setItem(OPEN_KEY, v ? '0' : '1');
    return !v;
  });

  const load = useCallback(async (refresh = false) => {
    setLoading(true);
    setErr('');
    try {
      const p = new URLSearchParams({
        limit: String(PAGE),
        sort,
        ...(type !== 'all' ? { type } : {}),
        ...(app ? { app } : {}),
        ...(q ? { q } : {}),
        ...(refresh ? { refresh: '1' } : {}),
      });
      const r = await fetch(getApiUrl(`/api/media/gallery?${p}`));
      const d = await r.json();
      if (!d.success) throw new Error(d.message || 'scan failed');
      setData(d);
      setShown(BATCH);
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e));
    } finally {
      setLoading(false);
    }
  }, [type, app, sort, q]);

  // The gallery is paginated server-side (offset/limit, capped at 1000/page),
  // but the box pages through ALL matching files: scrolling to the end of the
  // loaded window fetches the next PAGE and appends it.
  const loadMoreFiles = useCallback(async () => {
    const loaded = (data?.files || []).length;
    if (!data || loadingMore || loaded >= data.filtered) return;
    setLoadingMore(true);
    try {
      const p = new URLSearchParams({
        limit: String(PAGE),
        offset: String(loaded),
        sort,
        ...(type !== 'all' ? { type } : {}),
        ...(app ? { app } : {}),
        ...(q ? { q } : {}),
      });
      const r = await fetch(getApiUrl(`/api/media/gallery?${p}`));
      const d = await r.json();
      if (!d.success) throw new Error(d.message || 'scan failed');
      setData((cur) => cur ? { ...cur, files: [...cur.files, ...d.files], filtered: d.filtered } : cur);
      setShown((n) => n + BATCH);
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e));
    } finally {
      setLoadingMore(false);
    }
  }, [data, loadingMore, type, app, sort, q]);

  useEffect(() => {
    if (open && !data && !loading) void load(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // Filters/sort re-query, debounced for the search box.
  useEffect(() => {
    if (!open) return;
    if (debounce.current) clearTimeout(debounce.current);
    debounce.current = setTimeout(() => void load(false), q ? 350 : 0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [type, app, sort, q]);

  const trash = async (paths: string[]) => {
    try {
      const r = await fetch(getApiUrl('/api/media/gallery/trash'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths }),
      });
      const d = await r.json();
      if (!d.success) throw new Error(d.message || 'trash failed');
      setSelected((s) => {
        const n = new Set(s);
        paths.forEach((p) => n.delete(p));
        return n;
      });
      if (view && paths.includes(view.path)) setView(null);
      await load(false);
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e));
    }
  };

  const reveal = async (path: string) => {
    try {
      const r = await fetch(getApiUrl('/api/media/gallery/reveal'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path }),
      });
      const d = await r.json();
      if (!d.success) setErr(t('mc.revealFail') + ': ' + (d.message || ''));
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e));
    }
  };

  const toggleSelect = (p: string) => setSelected((s) => {
    const n = new Set(s);
    if (n.has(p)) n.delete(p); else n.add(p);
    return n;
  });

  const apps = useMemo(() => Array.from(new Set((data?.roots || []).map((r) => r.app))), [data]);
  const files = data?.files || [];
  const seqs = data?.sequences || [];
  const lightboxList = useMemo(
    () => files.filter((f) => f.kind !== 'audio' || true),
    [files],
  );
  const viewIdx = view ? lightboxList.findIndex((f) => f.path === view.path) : -1;
  const step = (d: number) => {
    if (viewIdx === -1) return;
    const n = lightboxList[viewIdx + d];
    if (n) setView(n);
  };
  /* Volume lives outside the player on purpose. The element starts muted so it
     starts at all; this button is the user gesture that makes audible playback
     stick, so it flips the live element (already playing) instead of waiting for
     the next render — a re-render alone would be outside the gesture, which is
     exactly the situation browsers refuse. */
  const toggleSound = () => {
    const next = !sound;
    setSound(next);
    try { localStorage.setItem(SOUND_KEY, next ? '1' : '0'); } catch { /* private mode */ }
    const v = vidRef.current;
    if (v) {
      v.muted = !next;
      if (next) v.play().catch(() => undefined);
    }
  };
  useEffect(() => {
    if (!view) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'ArrowRight') step(1);
      if (e.key === 'ArrowLeft') step(-1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view]);

  const chip = (active: boolean) =>
    `rounded-md border px-2 py-0.5 text-[11px] transition-colors cursor-pointer ${
      active ? 'border-primary text-primary bg-primary/10' : 'border-input text-muted-foreground hover:text-foreground'}`;

  const totalLabel = data
    ? t('mc.count').replace('{{m}}', String(data.totals.files)).replace('{{s}}', String(data.totals.sequences)).replace('{{g}}', (data.totals.size / 2 ** 30).toFixed(1))
    : '';

  return (
    <>
      <CollapsibleCard
        icon={<Film className="h-4 w-4 shrink-0 text-primary" />}
        /* min-w pins the search box's LEFT edge onto the installer cards'
           search boxes (their header spends more on icon+title: 10.5em+12px
           lands the search at the same x), and the search span's mr-3 pulls
           its right edge back to theirs. The pl-2 shifts only the TITLE TEXT
           (not the pinned box) so "Media Curation" lines up with the
           installer titles above. em units track the font size; nowrap stops
           titles ever folding. */
        title={<span className="inline-block min-w-[calc(10.5em+12px)] pl-3 whitespace-nowrap">{t('mc.title')}</span>}
        statusBadges={null}
        headerMiddle={
          /* Search box growing into the leftover width — same look as the
             installer pickers' search bars. stopPropagation keeps clicks
             from toggling the card. (Rescan moved to the sort row below,
             per request — the collapsed header stays quiet.) */
          <span
            className="mr-3 flex min-w-[90px] flex-1 items-center gap-1.5 rounded-md border border-border bg-background px-2"
              onClick={(e) => e.stopPropagation()}
            >
              <Search className="h-3 w-3 shrink-0 text-muted-foreground" />
              <input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder={t('mc.search')}
                className="h-6 min-w-0 flex-1 bg-transparent text-xs outline-none placeholder:text-muted-foreground"
              />
              {q && (
                <button type="button" onClick={() => setQ('')} className="text-muted-foreground hover:text-foreground">
                  <X className="h-3 w-3" />
                </button>
              )}
            </span>
        }
        expanded={open}
        onToggle={toggle}
      >
        {/* Filters row */}
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={chip(type === 'all')} onClick={() => setType('all')}>{t('mc.all')}</button>
          <button type="button" className={chip(type === 'image')} onClick={() => setType('image')}>{t('mc.images')}</button>
          <button type="button" className={chip(type === 'video')} onClick={() => setType('video')}>{t('mc.videos')}</button>
          <button type="button" className={chip(type === 'audio')} onClick={() => setType('audio')}>{t('mc.audio')}</button>
          <button type="button" className={chip(app === '')} onClick={() => setApp('')}>{t('mc.apps')}</button>
          {apps.map((a) => (
            <button key={a} type="button" className={chip(app === a)} onClick={() => setApp(app === a ? '' : a)}>{a}</button>
          ))}
          <CustomSelect
            value={sort}
            onChange={(v) => setSort(v as typeof sort)}
            triggerClassName="h-6 border border-input bg-transparent px-2 text-[11px]"
            items={[
              { value: 'newest', label: t('mc.newest') },
              { value: 'oldest', label: t('mc.oldest') },
              { value: 'largest', label: t('mc.largest') },
            ]}
          />
          {/* Rescan lives next to the sort dropdown (not the collapsed
              header any more). Spins while a scan runs. */}
          <button
            type="button"
            onClick={() => void load(true)}
            className="shrink-0 rounded-md p-1 text-muted-foreground transition-colors hover:text-foreground"
            title={t('mc.rescan')}
          >
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
          </button>
        </div>

        {/* Count + per-app badges live under the filter chips (the header
            carries search instead, so it stays reachable collapsed). */}
        {data && (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="rounded-md border border-input px-2 py-0.5 text-[11px] text-muted-foreground">{totalLabel}</span>
            {data && data.ffmpeg === false && (
              /* No ffmpeg (a fresh Windows install): video tiles cannot be
                 previewed. Say it rather than leaving the user with blanks —
                 images still show, served full size. */
              <span className="rounded-md border border-input px-2 py-0.5 text-[11px] text-muted-foreground">{t('mc.noFfmpeg')}</span>
            )}
            {data.roots.map((r) => (
              <span key={r.path} className="rounded-md border border-input px-2 py-0.5 text-[11px] text-muted-foreground" title={r.path}>
                {r.app} {(r.size / 2 ** 30).toFixed(1)} GB
              </span>
            ))}
          </div>
        )}

        {(err || (loading && !data)) && (
          <div className={`text-[11px] ${err ? 'text-destructive' : 'text-muted-foreground'}`}>
            {err || t('mc.scanning')}
          </div>
        )}

        {/* Selection bar */}
        {selected.size > 0 && (
          <div className="flex items-center gap-2 rounded-md border border-primary/40 bg-primary/5 px-2 py-1.5">
            <span className="text-[11px]">{selected.size} {t('mc.selected')}</span>
            <Button size="sm" variant="destructive" className="h-6 gap-1 px-2 text-[11px]" onClick={() => void trash(Array.from(selected))}>
              <Trash2 className="h-3 w-3" /> {t('mc.toTrash')}
            </Button>
            <Button size="sm" variant="ghost" className="h-6 px-2 text-[11px]" onClick={() => setSelected(new Set())}>{t('mc.clear')}</Button>
          </div>
        )}

        {/* Frame sequences — collapsible section header (fold persisted) */}
        {seqs.length > 0 && (
          <div className="space-y-1">
            <button
              type="button"
              onClick={toggleSeq}
              className="flex w-full cursor-pointer select-none items-center gap-1.5 text-left text-[11px] font-medium text-muted-foreground hover:text-foreground"
            >
              <ChevronDown className={`h-3.5 w-3.5 shrink-0 transition-transform ${seqOpen ? '' : '-rotate-90'}`} />
              {t('mc.sequences')} <span className="opacity-70">— {t('mc.seqHint')} ({seqs.length})</span>
            </button>
            {seqOpen && seqs.map((s) => (
              <div key={s.path} className="group flex items-center gap-3 rounded-md border border-input/60 px-2 py-1.5 hover:bg-accent/40">
                <button type="button" className="h-10 w-14 shrink-0 overflow-hidden rounded bg-black/30" onClick={() => {
                  setView({ path: s.sample, name: s.name, folder: s.folder, app: s.app, kind: s.kind, size: s.size, mtime: s.mtime, ext: s.ext });
                }}>
                  {s.kind !== 'audio' ? (
                    <img src={thumbUrl(s.sample, s.mtime)} alt={s.name} loading="lazy" className="h-full w-full object-cover"
                      onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }} />
                  ) : <Mic className="mx-auto h-4 w-4 text-muted-foreground" />}
                </button>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-xs">{s.name}</div>
                  <div className="truncate text-[10px] text-muted-foreground">{s.folder} · {s.count} {s.kind === 'image' ? 'frames' : 'files'}</div>
                </div>
                <div className="shrink-0 text-right text-[10px] text-muted-foreground">
                  <div>{fmtSize(s.size)}</div>
                  <div>{fmtDate(s.mtime)}</div>
                </div>
                <div className="flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100">
                  <button type="button" title={t('mc.openFolder')} className="rounded p-1 text-muted-foreground hover:text-foreground" onClick={() => void reveal(s.path)}>
                    <FolderOpen className="h-3.5 w-3.5" />
                  </button>
                  <button type="button" title={t('mc.toTrash')} className="rounded p-1 text-muted-foreground hover:text-destructive" onClick={() => void trash([s.path])}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* Files grid */}
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[11px] text-muted-foreground">
            <span>{t('mc.files')}</span>
            {data && data.filtered > files.length && (
              <span>{t('mc.showing').replace('{{a}}', String(files.length)).replace('{{b}}', String(data.filtered))}</span>
            )}
          </div>
          {/* Scroll box: renders BATCH tiles at a time, extends as you
              scroll, and pages the server (offset/limit) once the loaded
              window runs out — so all matching media is reachable.
              overscroll-contain stops the wheel chaining to the page. */}
          <div
            className="max-h-[29rem] overflow-y-auto overscroll-contain pr-1"
            onScroll={(e) => {
              const el = e.currentTarget;
              if (el.scrollTop + el.clientHeight >= el.scrollHeight - 160) {
                if (shown < files.length) setShown((n) => Math.min(n + BATCH, files.length));
                else if (files.length < (data?.filtered ?? 0)) void loadMoreFiles();
              }
            }}
          >
          <div className="grid grid-cols-[repeat(auto-fill,minmax(120px,1fr))] gap-2">
            {files.slice(0, shown).map((f) => (
              <div key={f.path} className="group relative aspect-square overflow-hidden rounded-md border border-input/60 bg-black/20">
                <button type="button" className="h-full w-full" onClick={() => setView(f)}>
                  {f.kind !== 'audio' ? (
                    <img src={thumbUrl(f.path, f.mtime)} alt={f.name} loading="lazy" className="h-full w-full object-cover"
                      onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }} />
                  ) : (
                    <span className="flex h-full w-full flex-col items-center justify-center gap-1 text-muted-foreground">
                      <Mic className="h-6 w-6" />
                      <span className="text-[9px] uppercase">{f.ext.slice(1)}</span>
                    </span>
                  )}
                  {f.kind === 'video' && (
                    <Play className="pointer-events-none absolute left-1/2 top-1/2 h-6 w-6 -translate-x-1/2 -translate-y-1/2 text-white/85 drop-shadow" />
                  )}
                </button>
                <button
                  type="button"
                  onClick={(e) => { e.stopPropagation(); toggleSelect(f.path); }}
                  className={`absolute left-1 top-1 h-4 w-4 rounded border text-[10px] leading-none transition-opacity ${
                    selected.has(f.path) ? 'border-primary bg-primary text-primary-foreground opacity-100' : 'border-white/60 bg-black/40 opacity-0 group-hover:opacity-100'}`}
                  title={t('mc.select')}
                >{selected.has(f.path) ? '✓' : ''}</button>
                <div className="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 to-transparent px-1.5 pb-1 pt-4 opacity-0 transition-opacity group-hover:opacity-100">
                  <div className="truncate text-[10px] text-white">{f.name}</div>
                  <div className="text-[9px] text-white/70">{fmtSize(f.size)} · {fmtDate(f.mtime)}</div>
                </div>
              </div>
            ))}
          </div>
          </div>
          {(shown < files.length || (data?.filtered ?? 0) > files.length) && (
            <div className="flex items-center justify-between pt-1 text-[11px] text-muted-foreground">
              <span>{t('mc.showing').replace('{{a}}', String(Math.min(shown, files.length))).replace('{{b}}', String(data?.filtered ?? files.length))}{loadingMore ? ' …' : ''}</span>
              <Button size="sm" variant="outline" className="h-6 px-3 text-[11px]" disabled={loadingMore}
                onClick={() => shown < files.length ? setShown((n) => Math.min(n + BATCH, files.length)) : void loadMoreFiles()}>
                {t('mc.loadMore')}
              </Button>
            </div>
          )}
          {data && !loading && files.length === 0 && seqs.length === 0 && (
            <div className="py-6 text-center text-[11px] text-muted-foreground">{t('mc.empty')}</div>
          )}
        </div>
      </CollapsibleCard>

      {/* Lightbox */}
      <Dialog open={view !== null} onOpenChange={(o) => { if (!o) setView(null); }}>
        <DialogContent className="max-w-5xl bg-background/95 backdrop-blur-xl border-border shadow-2xl">
          <div className="flex items-center gap-2">
            <DialogTitle className="min-w-0 flex-1 truncate text-sm">{view?.name}</DialogTitle>
            {viewIdx > 0 && (
              <Button size="sm" variant="ghost" className="h-6 px-2" onClick={() => step(-1)}><ChevronLeft className="h-4 w-4" /></Button>
            )}
            {viewIdx !== -1 && viewIdx < lightboxList.length - 1 && (
              <Button size="sm" variant="ghost" className="h-6 px-2" onClick={() => step(1)}><ChevronRight className="h-4 w-4" /></Button>
            )}
          </div>
          {view && (
            <>
              <div className="flex max-h-[62vh] min-w-0 items-center justify-center overflow-hidden rounded-lg bg-black/60">
                {view.kind === 'image' && <img src={fileUrl(view.path)} alt={view.name} className="max-h-[62vh] w-auto max-w-full object-contain" />}
                {/* Autoplay policy is the whole story: no browser lets a media element
                    WITH sound begin on its own — Firefox and Brave block it outright,
                    Chrome allows it only when the element is created inside a user
                    gesture, and React creates it in the render after the click, not in
                    the click. So an audible autoPlay video just sits paused on frame 0
                    and every video tile in the grid reads as a dead poster. `muted` is
                    what makes it start, `playsInline` is the same rule on the phone
                    (iOS), and key= gives each open a fresh element to re-trigger it. */}
                {view.kind === 'video' && (
                  <video key={`${view.path}:${srcs[srcIdx] || ''}`} ref={vidRef} src={srcs[srcIdx]} controls
                         autoPlay muted={!sound} playsInline
                         onError={() => setSrcTry((n) => n + 1)}
                         className="max-h-[62vh] w-auto max-w-full" />
                )}
                {view.kind === 'audio' && (
                  <div className="flex w-full max-w-xl flex-col items-center gap-4 p-6">
                    <Mic className="h-12 w-12 text-muted-foreground" />
                    <audio key={`${view.path}:${srcs[srcIdx] || ''}`} src={srcs[srcIdx]}
                           onError={() => setSrcTry((n) => n + 1)}
                           controls className="w-full" />
                  </div>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                <span className="truncate">{view.folder}</span>
                <span>·</span><span>{fmtSize(view.size)}</span>
                <span>·</span><span>{fmtDate(view.mtime)}</span>
                <span>·</span><span>{view.app}</span>
                <span className="flex-1" />
                {/* Only ever shown to a window that needed the WebM copy (or that
                    needed both and got neither) — a browser playing the original
                    says nothing about codecs. */}
                {isMedia && playFailed && (
                  <span className="text-[11px] text-destructive">{t('mc.noplay')}</span>
                )}
                {isMedia && !playFailed && srcs.length > 1 && (
                  <span className="text-[11px] text-muted-foreground">{t('mc.converted')}</span>
                )}
                {view.kind === 'video' && (
                  <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                          onClick={toggleSound} title={t(sound ? 'mc.mute' : 'mc.unmute')}>
                    {sound ? <Volume2 className="h-3 w-3" /> : <VolumeX className="h-3 w-3" />} {t(sound ? 'mc.mute' : 'mc.unmute')}
                  </Button>
                )}
                <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]" onClick={() => void reveal(view.path)}>
                  <FolderOpen className="h-3 w-3" /> {t('mc.openFolder')}
                </Button>
                <Button size="sm" variant="destructive" className="h-6 gap-1 px-2 text-[11px]" onClick={() => void trash([view.path])}>
                  <Trash2 className="h-3 w-3" /> {t('mc.toTrash')}
                </Button>
              </div>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
