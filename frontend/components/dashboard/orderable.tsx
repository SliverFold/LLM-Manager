'use client';

/*
 * Orderable — thin reorder wrapper for the main-window cards. The ↑ handle
 * (same idea as the sidebar chat rows) floats INSIDE the card's top-left
 * corner, just below the header icon — cards whose first body row sits flush
 * left get a small left pad so nothing hides under it. canMoveUp=false (first
 * position) hides the handle entirely. min-h on the card child keeps even a
 * collapsed header-only card tall enough to hold the handle (89px = the
 * Total Generation card's collapsed height — every collapsed card matches
 * it) and its content centered on the y-axis, so a collapsed card's header
 * floats in the middle instead of hugging the top with dead space below.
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
    <div
      className="relative [&>div:last-child]:pl-8 [&>div:last-child]:min-h-[89px] [&>div:last-child]:flex [&>div:last-child]:flex-col [&>div:last-child]:justify-center [&>div:last-child>[data-slot=card-header]]:pl-1"
      data-card-id={id}
    >
      {canMoveUp && (
        <Button
          variant="ghost"
          size="icon"
          aria-label={t('card.moveUp')}
          title={t('card.moveUp')}
          className="absolute left-1.5 top-[35px] z-20 h-6 w-6 text-muted-foreground hover:text-foreground"
          onClick={() => onMoveUp(id)}
        >
          <ArrowUp className="h-3.5 w-3.5" />
        </Button>
      )}
      {children}
    </div>
  );
}
