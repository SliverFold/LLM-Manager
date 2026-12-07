'use client';

import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { Skeleton } from '@/components/ui/skeleton';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { pollMs } from '@/hooks/use-dashboard-data';

interface LogsViewerProps {
  logUrl: string | null;
  serviceName: string;
  isOpen: boolean;
  onClose: () => void;
  pollSeconds?: number;
  // Optional controls next to the title (e.g. the manager log's unit switch).
  actions?: ReactNode;
}

export function LogsViewer({ logUrl, serviceName, isOpen, onClose, pollSeconds, actions }: LogsViewerProps) {
  const { t } = useLang();
  const [logs, setLogs] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  // Follow the tail unless the user scrolls up to read older lines.
  const stickRef = useRef(true);

  const fetchLogs = useCallback(() => {
    if (!logUrl) return Promise.resolve();
    return fetch(getApiUrl(logUrl))
      .then(res => res.json())
      .then(result => {
        if (result.success) {
          setLogs(result.logs || t('lv.empty'));
        } else {
          setLogs(t('lv.loadFailed', { msg: result.message }));
        }
      })
      .catch(error => {
        setLogs(t('lv.loadFailed', { msg: error.message }));
      });
  }, [logUrl, t]);

  // Open: fetch immediately, then poll (scaled off the refresh dial: 1.5x,
  // so the default dial shows it at its old 3 s) while the dialog is open —
  // a running service (vLLM, ComfyUI, …) streams new log lines live.
  useEffect(() => {
    if (!isOpen || !logUrl) return;
    stickRef.current = true;
    setIsLoading(true);
    fetchLogs().finally(() => setIsLoading(false));
    const iv = setInterval(fetchLogs, pollMs(pollSeconds, 1.5));
    return () => clearInterval(iv);
  }, [isOpen, logUrl, fetchLogs, pollSeconds]);

  // Auto-pin to the bottom while the tail grows — skipped when the user has
  // scrolled up (stickRef cleared in onScroll below).
  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logs]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
  };

  return (
    <Dialog open={isOpen} onOpenChange={onClose}>
      <DialogContent className="max-w-4xl max-h-[80vh] bg-background/95 backdrop-blur-xl border-border shadow-2xl">
        <DialogHeader>
          <div className="flex flex-wrap items-center justify-between gap-2 pr-8">
            <DialogTitle className="font-display">{t('lv.logsTitle', { name: serviceName })}</DialogTitle>
            {actions ? <div className="flex items-center gap-1">{actions}</div> : null}
          </div>
        </DialogHeader>
        <div ref={scrollRef} onScroll={onScroll} className="mt-4 min-w-0 overflow-x-auto bg-black/50 rounded-lg p-4 max-h-[60vh] overflow-y-auto border border-border/50 custom-scrollbar">
          {isLoading ? (
            <div className="space-y-2">
              {[...Array(10)].map((_, i) => (
                <Skeleton key={i} className="h-4 w-full" />
              ))}
            </div>
          ) : (
            <pre className="min-w-0 text-xs font-mono text-foreground whitespace-pre-wrap [overflow-wrap:anywhere]">
              {logs}
            </pre>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
