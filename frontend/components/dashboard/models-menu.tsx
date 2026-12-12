'use client';

// Shared model-download sources. Used by the Getting Started card and by the
// 'Models' dropdown in the Model Services header (0.5.370), so the two lists
// can never drift apart.
export const MODEL_SOURCES: [string, string][] = [
  ['Hugging Face', 'https://huggingface.co/models'],
  ['ModelScope', 'https://modelscope.cn'],
  ['Civitai', 'https://civitai.com'],
  ['Ollama Library', 'https://ollama.com/library'],
  ['Kaggle Models', 'https://www.kaggle.com/models'],
  ['GitHub', 'https://github.com'],
  ['NVIDIA NGC Catalog', 'https://catalog.ngc.nvidia.com'],
  ['LiblibAI', 'https://www.liblib.art'],
  ['Tensor.Art', 'https://tensor.art'],
];

import { useEffect, useRef, useState } from 'react';
import { Brain, ChevronDown } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useLang } from '@/lib/i18n';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

// Header dropdown: 'Models' button opens the source list; each entry opens in
// a new tab. Hugging Face stays first (it was the old one-click destination).
export function ModelsMenu() {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  // Never share the corner with another header popout.
  useEffect(() => onCloseOtherMenus('models', () => setOpen(false)), []);

  return (
    <div ref={ref} className="relative">
      <Button
        size="sm"
        variant="outline"
        onClick={() => { if (!open) { announceMenuOpen('models'); announceMenuOpen('models', 'settings'); } setOpen(!open); }}
        title={t('page.models')}
        className="h-6 gap-1 px-1.5 text-[10px]"
      >
        <Brain className="h-3 w-3" />
        {t('page.models')}
        <ChevronDown className={`h-3 w-3 transition-transform ${open ? 'rotate-180' : ''}`} />
      </Button>
      {open && (
        <div className="absolute right-0 top-full mt-1 z-50 w-44 rounded-md border border-border bg-card shadow-lg py-1">
          {MODEL_SOURCES.map(([name, url], i) => (
            <button
              key={url}
              onClick={() => {
                window.open(url, '_blank', 'noopener');
                setOpen(false);
              }}
              className={`w-full text-left px-3 py-1.5 text-xs hover:bg-accent hover:text-accent-foreground ${
                i === 0 ? 'font-medium border-b border-border mb-1 pb-2' : 'text-muted-foreground'
              }`}
            >
              {name}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
