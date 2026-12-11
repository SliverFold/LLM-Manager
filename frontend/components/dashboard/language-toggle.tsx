'use client';

import { useEffect, useState } from 'react';
import { Globe, Check } from 'lucide-react';
import { LANGS, useLang } from '@/lib/i18n';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

// Language picker. Since 2026-12-10 it lives in the sidebar under the
// Getting Started pill (before that: the top header row beside the style
// pickers). The chosen language is persisted in localStorage (by the
// LanguageProvider) and applied to every UI string via t(). The pill styling
// is kept either way so it never looks out of place.
export function LanguageToggle({ menuChannel }: { menuChannel?: string } = {}) {
  const { lang, setLang, t } = useLang();
  const [open, setOpen] = useState(false);
  const current = LANGS.find((l) => l.code === lang) ?? LANGS[0];

  // Never share the corner with another header popout.
  useEffect(() => onCloseOtherMenus('language', () => setOpen(false), menuChannel), [menuChannel]);

  return (
    <div className="relative">
      <button
        onClick={() => { if (!open) { announceMenuOpen('language', menuChannel); if (!menuChannel) announceMenuOpen('language', 'settings'); } setOpen(!open); }}
        className="flex items-center gap-1 rounded-full border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:text-foreground"
        title="Language"
      >
        <Globe className="h-3 w-3 text-primary" />
        {current.label}
      </button>
      {open && (
        <>
          {/* backdrop so a click outside closes the menu */}
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} />
          <div className="absolute right-0 top-full mt-1 z-50 w-36 bg-background border border-border rounded-lg shadow-lg p-1">
            {LANGS.map((l) => (
              <button
                key={l.code}
                onClick={() => {
                  setLang(l.code);
                  setOpen(false);
                }}
                className={`w-full flex items-center justify-between gap-2 px-2.5 py-1.5 text-xs rounded-md ${
                  l.code === lang
                    ? 'bg-primary/10 text-primary font-semibold'
                    : 'text-foreground hover:bg-sidebar-accent'
                }`}
              >
                {l.label}
                {l.code === lang && <Check className="h-3 w-3" />}
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
