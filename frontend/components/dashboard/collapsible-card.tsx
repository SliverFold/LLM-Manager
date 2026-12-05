import type { ReactNode } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ChevronDown } from 'lucide-react';

// Shared collapsible card — the installer cards' look: one clickable title row
// (icon + title + the Installed / Not-installed badge right beside the name +
// optional right-hand controls + chevron), with the body rendered only while
// expanded. The badge used to sit on its own second header row; folding it into
// the title row is one line of height back per card, which is why the title
// text drops to text-sm — the badge fits without the row wrapping on a normal
// card width. Used by the installer section and the Model Map card. The frame
// comes from the shared Card defaults (now py-2 / gap-2 / header gap-1.5),
// which were tightened to match the service card, and the expanded body uses
// space-y-2.5 instead of space-y-4 — the whole dashboard condenses vertically
// so more fits on screen.
export function CollapsibleCard({
  icon,
  title,
  headerRight,
  statusBadges,
  headerMiddle,
  expanded,
  onToggle,
  bare,
  children,
}: {
  icon: ReactNode;
  title: ReactNode;
  headerRight?: ReactNode;
  statusBadges: ReactNode;
  // Growing, non-wrapping slot between the title and the right-hand controls
  // — for header content (a search field, say) that must take the leftover
  // width instead of joining the badge wrap or dropping to a second line.
  headerMiddle?: ReactNode;
  expanded: boolean;
  onToggle: () => void;
  // Render without card chrome (border/background/shadow) — for cards that
  // attach inside a group header that carries the card background itself.
  bare?: boolean;
  children: ReactNode;
}) {
  return (
    <Card className={`min-w-0 ${bare ? 'gap-0 border-0 bg-transparent py-0 shadow-none' : expanded ? '' : 'min-h-[88px]'}`}>
      <CardHeader
        className="cursor-pointer select-none"
        onClick={onToggle}
      >
        <CardTitle className="flex items-center gap-2 justify-between">
          <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1">
            {icon}
            <span className="break-words font-display font-bold text-foreground">{title}</span>
            {headerMiddle ? (
              <span className="flex min-w-0 flex-1 items-center gap-2">{headerMiddle}</span>
            ) : null}
            {statusBadges ? (
              <span className="flex min-w-0 flex-wrap items-center gap-1.5">{statusBadges}</span>
            ) : null}
          </span>
          <span className="flex shrink-0 items-center gap-2">
            {headerRight}
            {/* Bare cards hang inside a picker group that already carries its
                own collapse chevron — the second one here is redundant. */}
            {!bare && (
              <ChevronDown className={`h-4 w-4 text-muted-foreground transition-transform ${expanded ? 'rotate-180' : ''}`} />
            )}
          </span>
        </CardTitle>
      </CardHeader>
      {expanded && (
        <CardContent className="min-w-0 break-words space-y-2.5">
          {children}
        </CardContent>
      )}
    </Card>
  );
}
