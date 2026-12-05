'use client';

/*
 * Orderable — thin reorder wrapper for the main-window cards. The ↑ handle
 * (same idea as the sidebar chat rows) floats INSIDE the card's top-left
 * corner, just below the header icon — cards whose first body row sits flush
 * left get a small left pad so nothing hides under it. canMoveUp=false (first
 * position) hides the handle entirely. min-h on the card child keeps even a
 * collapsed header-only card tall enough to hold the handle (89px = the
 * Total Generation card's collapsed height — every collapsed card matches
 * it). COLLAPSE/EXPAND MOVEMENT RULE: a collapsed card's header content is
 * centered inside a header zone that is exactly as tall as the collapsed box
 * (89px), and the SAME zone height is kept when expanded — expansion grows
 * the card DOWNWARD only, titles/search fields/chevrons never move. For
 * shadcn cards (py-2 + grid header) that zone is min-h-[73px] +
 * content-center on the card header; custom-root cards set the matching
 * min-h on their own header row (picker headers: 89px, throughput: 65px +
 * 8px mb inside a py-2 root).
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
      className="relative [&>div:last-child]:pl-8 [&>div:last-child]:min-h-[89px] [&>div:last-child]:flex [&>div:last-child]:flex-col [&>div:last-child>[data-slot=card-header]]:pl-1 [&>div:last-child>[data-slot=card-header]]:relative [&>div:last-child>[data-slot=card-header]]:min-h-[73px] [&>div:last-child>[data-slot=card-header]]:content-center"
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
