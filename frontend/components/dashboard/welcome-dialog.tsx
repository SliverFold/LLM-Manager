"use client";

import * as React from "react";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Brain, MessageSquare, AlertTriangle } from "lucide-react";
import { useLang } from "@/lib/i18n";

const STORAGE_KEY = "dashboard.welcomeShown";

/**
 * First-connection welcome popup. Explains the per-service chat integration
 * (the chat buttons open a Hermes chat bound to that service's model) and
 * notes that Hermes must be installed. Shown once per browser (persisted in
 * localStorage); dismissible.
 */
export function WelcomeDialog() {
  const { t } = useLang();
  const [open, setOpen] = React.useState(false);
  const [hermesInstalled, setHermesInstalled] = React.useState<boolean | null>(null);

  // Show the dialog on first load (if not already dismissed) and check
  // whether Hermes is installed so we can show the right message.
  React.useEffect(() => {
    let alreadyShown = false;
    let hermes = null as boolean | null;
    try {
      alreadyShown = localStorage.getItem(STORAGE_KEY) === "true";
    } catch {
      // ignore
    }
    if (!alreadyShown) {
      setOpen(true);
      // Check the installer status to see if Hermes is installed
      fetch("/api/installer/status")
        .then(r => r.json())
        .then(d => {
          const h = d.hermes;
          if (h && typeof h.installed === "boolean") {
            setHermesInstalled(h.installed);
          }
        })
        .catch(() => {});
    }
  }, []);

  const handleDismiss = () => {
    setOpen(false);
    try {
      localStorage.setItem(STORAGE_KEY, "true");
    } catch {
      // ignore
    }
  };

  return (
    <Dialog open={open} onOpenChange={open => { if (!open) handleDismiss(); }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <MessageSquare className="h-5 w-5" />
            Chat with your models
          </DialogTitle>
          <DialogDescription>
            Each service card has a <strong>chat button</strong> (in the sidebar
            under "Model chats"). Clicking it opens a Hermes chat bound to
            <em> that service's specific model</em> — so you can talk to the
            exact model running on that card.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 py-2">
          {hermesInstalled === false && (
            <div className="flex items-start gap-2 rounded-md bg-amber-500/10 p-3 text-sm">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
              <div>
                <p className="font-medium">Hermes Agent is not installed</p>
                <p className="text-muted-foreground">
                  The chat buttons need Hermes to work. Install it from the
                  <strong> Hermes card</strong> in the installer section below.
                </p>
              </div>
            </div>
          )}

          {hermesInstalled === true && (
            <div className="flex items-start gap-2 rounded-md bg-emerald-500/10 p-3 text-sm">
              <Brain className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
              <div>
                <p className="font-medium">Hermes is installed</p>
                <p className="text-muted-foreground">
                  The chat buttons are ready. Click the chat icon next to any
                  service to start talking to its model.
                </p>
              </div>
            </div>
          )}

          {hermesInstalled === null && (
            <div className="flex items-start gap-2 rounded-md bg-muted p-3 text-sm">
              <Brain className="mt-0.5 h-4 w-4 shrink-0" />
              <p className="text-muted-foreground">
                The chat buttons open a Hermes chat bound to each service's
                model. If Hermes is not installed, install it from the Hermes
                card in the installer section.
              </p>
            </div>
          )}
        </div>

        <div className="flex justify-end">
          <Button onClick={handleDismiss}>Got it</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
