'use client';

// 0.5.549: Next's built-in global error wall ("This page couldn't load")
// used to be what a tailnet/LAN user saw when the API gate simply 403'd
// (no or stale pairing token): the dashboard threw, everything unmounted,
// and no login path existed. This boundary keeps the recovery honest —
// an auth-shaped crash re-presents the Manager sign-in card (the
// token-catcher overlay), everything else gets a plain retry.
import { useEffect } from 'react';
import { ensureSignInOverlay } from '../lib/token-catcher';

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    // Only an actual auth wall earns the password card. This used to run for
    // every crash, so on the Windows install a 500 from /api/media/status (it
    // asked for a docker that a Windows box does not have) rendered a sign-in
    // card demanding a network password the install never created — a dead
    // route dressed up as a login problem. token-catcher sets the witness flag
    // when a /api call really did answer 403.
    if ((window as unknown as { __mgrSaw403?: boolean }).__mgrSaw403) {
      ensureSignInOverlay(true);
    }
  }, [error]);

  return (
    <html lang="en">
      <body
        style={{
          background: 'var(--background, #0b0d12)',
          color: 'var(--foreground, #e6e8ee)',
          fontFamily: 'ui-sans-serif, system-ui, sans-serif',
          margin: 0,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '100vh',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 10,
            padding: 24,
            borderRadius: 12,
            border: '1px solid var(--border, #2a2f3a)',
            background: 'var(--card, #12151c)',
            maxWidth: '90vw',
          }}
        >
          <div style={{ fontWeight: 600, fontSize: 16 }}>
            The dashboard hit an error
          </div>
          <div style={{ fontSize: 13, opacity: 0.75, lineHeight: 1.45 }}>
            If a sign-in card is showing, enter the network password (the same
            one as the Hermes chat sign-in). Otherwise retry below — if it
            keeps failing, check the Manager backend on the host machine.
          </div>
          <button
            onClick={() => reset()}
            style={{
              padding: '8px 12px',
              borderRadius: 8,
              border: 'none',
              background: 'var(--primary, #3b82f6)',
              color: 'var(--primary-foreground, #fff)',
              fontSize: 14,
              cursor: 'pointer',
            }}
          >
            Retry
          </button>
        </div>
      </body>
    </html>
  );
}
