'use client';
// Rolling tail of console warnings/errors plus uncaught errors, embedded in
// the diagnostics bundle so browser-side failures reach bug reports too.

const MAX = 400;
const buf: string[] = [];
let installed = false;

function safe(a: unknown): string {
  try {
    return JSON.stringify(a) ?? String(a);
  } catch {
    return String(a);
  }
}

function push(level: string, parts: unknown[]) {
  if (buf.length >= MAX) buf.shift();
  const msg = parts.map(p => (typeof p === 'string' ? p : safe(p))).join(' ');
  buf.push(`${new Date().toISOString()} ${level}: ${msg.slice(0, 600)}`);
}

export function installClientConsole() {
  if (installed || typeof window === 'undefined') return;
  installed = true;
  (['error', 'warn'] as const).forEach(level => {
    const orig = console[level];
    console[level] = (...args: unknown[]) => {
      push(level.toUpperCase(), args);
      return orig.apply(console, args);
    };
  });
  window.addEventListener('error', e =>
    push('UNCAUGHT', [`${e.message} @ ${e.filename || ''}:${e.lineno}`]));
  window.addEventListener('unhandledrejection', e =>
    push('REJECTION', [safe((e as PromiseRejectionEvent).reason)]));
}

export function clientConsoleTail(): string {
  return buf.join('\n');
}
