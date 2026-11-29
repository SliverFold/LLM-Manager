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
            {t('welcome.title')}
          </DialogTitle>
          <DialogDescription>
            {t('welcome.desc')}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 py-2">
          {hermesInstalled === false && (
            <div className="flex items-start gap-2 rounded-md bg-amber-500/10 p-3 text-sm">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
              <div>
                <p className="font-medium">{t('welcome.hermesNotInstalled')}</p>
                <p className="text-muted-foreground">
                  {t('welcome.hermesNotInstalledDesc')}
                </p>
              </div>
            </div>
          )}

          {hermesInstalled === true && (
            <div className="flex items-start gap-2 rounded-md bg-emerald-500/10 p-3 text-sm">
              <Brain className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
              <div>
                <p className="font-medium">{t('welcome.hermesInstalled')}</p>
                <p className="text-muted-foreground">
                  {t('welcome.hermesInstalledDesc')}
                </p>
              </div>
            </div>
          )}

          {hermesInstalled === null && (
            <div className="flex items-start gap-2 rounded-md bg-muted p-3 text-sm">
              <Brain className="mt-0.5 h-4 w-4 shrink-0" />
              <p className="text-muted-foreground">
                {t('welcome.hermesUnknown')}
              </p>
            </div>
          )}
        </div>

        <div className="flex justify-end">
          <Button onClick={handleDismiss}>{t('welcome.gotIt')}</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
