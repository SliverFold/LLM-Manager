'use client';

/*
 * Orderable — thin reorder wrapper for the main-window cards. Renders a small
 * ↑ handle (same idea as the sidebar chat rows) in a right-aligned strip
 * ABOVE the card, then the card itself. The wrapper never restyles the card;
 * canMoveUp=false (first position) hides the handle entirely.
 */
import { ArrowUp } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useLang } from '@/lib/i18n';

export function Orderable({ id, canMoveUp, onMoveUp, children }: {
  id: string;
  canMoveUp: boolean;
  onMoveUp: (id: string) => void;
  children: React.ReactNode;
}) {
  const { t } = useLang();
  return (
    <div className="flex flex-col" data-card-id={id}>
      {canMoveUp && (
        <div className="flex justify-end pb-1">
          <Button
            variant="ghost"
            size="icon"
            aria-label={t('card.moveUp')}
            title={t('card.moveUp')}
            className="h-6 w-7 shrink-0 text-muted-foreground hover:text-foreground"
            onClick={() => onMoveUp(id)}
          >
            <ArrowUp className="h-3.5 w-3.5" />
          </Button>
        </div>
      )}
      {children}
    </div>
  );
}
