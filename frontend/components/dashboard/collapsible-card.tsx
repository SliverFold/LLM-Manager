import type { ReactNode } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ChevronDown } from 'lucide-react';

// Shared collapsible card — the installer cards' look: a clickable title row
// (icon + title + optional right-hand controls + chevron) over a badges row,
// with the body rendered only while expanded. All cards collapse to the same
// 106px title-card size; expanded they grow to their own content. Used by
// the installer section and the Model Map card.
export function CollapsibleCard({
  icon,
  title,
  headerRight,
  statusBadges,
  expanded,
  onToggle,
  bare,
  children,
}: {
  icon: ReactNode;
  title: ReactNode;
  headerRight?: ReactNode;
  statusBadges: ReactNode;
  expanded: boolean;
  onToggle: () => void;
  // Render without card chrome (border/background/shadow) — for cards that
  // attach inside a group header that carries the card background itself.
  bare?: boolean;
  children: ReactNode;
}) {
  return (
    <Card className={`min-w-0 ${bare ? 'gap-0 border-0 bg-transparent py-0 shadow-none' : expanded ? '' : 'min-h-[106px]'}`}>
      <CardHeader className="cursor-pointer select-none" onClick={onToggle}>
        <CardTitle className="flex items-center gap-2 justify-between">
          <span className="flex min-w-0 items-center gap-2">
            {icon}
            <span className="break-words">{title}</span>
          </span>
          <span className="flex shrink-0 items-center gap-2">
            {headerRight}
            <ChevronDown className={`h-4 w-4 text-muted-foreground transition-transform ${expanded ? 'rotate-180' : ''}`} />
          </span>
        </CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          {statusBadges}
        </div>
      </CardHeader>
      {expanded && (
        <CardContent className="min-w-0 break-words space-y-4">
          {children}
        </CardContent>
      )}
    </Card>
  );
}
