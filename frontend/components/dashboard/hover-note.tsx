'use client';

import type { ReactNode } from 'react';

// Shared hover pop-out for a field label — same look as the Total card's token
// hover (bordered popover under the label). Used for the %VRAM and Context
// Window labels, whose explanations used to print as 2-3 wrapped paragraphs
// each under the control: the detail now rides on a hover, so the card keeps
// the information without paying a line of height per note.
//
// Notes:
// - group-focus-within is included so the popover also opens when the adjacent
//   control is focused by keyboard, not just on mouse hover.
// - pointer-events-none means the popover can't swallow clicks on the control
//   underneath it (and can't trap the cursor while it fades out).
// - width is capped by the viewport (80vw) so a narrow card column can't push
//   the text off-screen.
export function HoverNote({
  label,
  text,
  className,
}: {
  label: ReactNode;
  text: ReactNode;
  className?: string;
}) {
  return (
    <span className="group relative inline-flex items-center">
      <span
        className={`cursor-help decoration-dotted underline-offset-4 group-hover:underline ${className ?? 'text-sm font-medium'}`}
      >
        {label}
      </span>
      {/* text-muted-foreground (not popover-foreground) on purpose: the note
          text should read at the same weight as the short inline hints on the
          cards, not as bright body text competing with the label above it. */}
      <span className="pointer-events-none invisible absolute left-0 top-full z-30 mt-1 w-[min(360px,80vw)] rounded-md border border-border bg-popover p-2.5 text-xs font-normal leading-snug text-muted-foreground opacity-0 shadow-md transition-opacity group-focus-within:visible group-focus-within:opacity-100 group-hover:visible group-hover:opacity-100">
        {text}
      </span>
    </span>
  );
}
