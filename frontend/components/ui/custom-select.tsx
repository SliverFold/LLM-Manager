"use client";

// Theme-aware dropdown that replaces native <select> everywhere. Native
// option lists are painted by the browser (white/tiny in Chromium and
// QtWebEngine regardless of CSS); this is the same custom-listbox pattern
// the installer log picker proved out: button trigger + themed popover.
import { useEffect, useRef, useState } from "react";
import { ChevronDown } from "lucide-react";

export type SelectItem = {
  value: string;
  label?: React.ReactNode;
  disabled?: boolean;
  title?: string;
};

export function CustomSelect({
  items,
  value,
  onChange,
  className = "",
  triggerClassName,
  menuClassName = "",
  itemClassName = "",
  align = "left",
  placeholder = "",
  title,
  disabled = false,
}: {
  items: SelectItem[];
  value: string;
  onChange: (value: string) => void;
  /** Classes for the wrapper (sizing/positioning in the layout). */
  className?: string;
  /** Visual look of the trigger (size/border/bg). Passing it replaces the
      default recipe entirely, so callers can match any select size without
      fighting the base classes. */
  triggerClassName?: string;
  /** Extra classes on the dropdown panel (min-width, max-height...). */
  menuClassName?: string;
  /** Extra classes on each option row (bigger padding/text for large pickers). */
  itemClassName?: string;
  align?: "left" | "right";
  placeholder?: string;
  title?: string;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const current = items.find((i) => i.value === value);

  return (
    <div ref={rootRef} className={`relative min-w-0 ${className}`}>
      <button
        type="button"
        disabled={disabled}
        title={title}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={(e) => {
          // A <button> is a labelable element: if the picker is wrapped in a
          // <label>, every click inside would be re-forwarded to the trigger
          // (options/scrim clicks re-opening the list). Cut that off at the source.
          e.stopPropagation();
          setOpen((o) => !o);
        }}
        className={`flex items-center justify-between gap-1.5 rounded-md px-2 text-foreground disabled:opacity-50 ${
          triggerClassName ??
          "h-7 w-full min-w-0 border border-border/60 bg-muted/40 text-xs hover:bg-muted/60"
        }`}
      >
        <span className="truncate">{current?.label ?? placeholder}</span>
        <ChevronDown
          className={`h-3.5 w-3.5 shrink-0 opacity-70 transition-transform ${open ? "rotate-180" : ""}`}
        />
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-10" onClick={(e) => { e.stopPropagation(); setOpen(false); }} />
          <div
            role="listbox"
            className={`custom-scrollbar absolute top-full z-20 mt-1 max-h-56 overflow-y-auto rounded-md border border-border bg-popover py-1 shadow-xl ring-1 ring-black/5 ${align === "right" ? "right-0" : "left-0"} min-w-full ${menuClassName}`}
          >
            {items.map((i) => (
              <button
                key={i.value}
                type="button"
                disabled={i.disabled}
                title={i.title}
                role="option"
                aria-selected={i.value === value}
                onClick={(e) => {
                  e.stopPropagation();
                  onChange(i.value);
                  setOpen(false);
                }}
                className={`block w-full whitespace-nowrap px-2.5 py-1.5 text-left text-xs ${itemClassName} ${
                  i.value === value
                    ? "bg-primary text-primary-foreground"
                    : "text-popover-foreground hover:bg-muted"
                } ${i.disabled ? "pointer-events-none opacity-50" : ""}`}
              >
                {i.label ?? i.value}
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
