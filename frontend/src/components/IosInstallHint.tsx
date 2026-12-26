import { useEffect, useState } from 'react';
import { Download, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

const DISMISSED_KEY = 'iosInstallHintDismissed';

function isIosDevice(): boolean {
  const ua = navigator.userAgent;
  const isIosUa = /iPhone|iPad|iPod/.test(ua);
  const isIpadOs = /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;
  return isIosUa || isIpadOs;
}

function isStandaloneMode(): boolean {
  return (
    window.matchMedia('(display-mode: standalone)').matches ||
    (window.navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

/**
 * Dismissible install hint for iOS Safari visitors who have not added PrintOps
 * to their home screen yet. The Share-sheet instructions only lived behind a
 * small menu icon (InstallAppButton toast); this banner surfaces them once
 * per browser until dismissed or the app runs standalone. Rendering stays
 * with the caller (Layout) so positioning fits the app shell.
 */
export function IosInstallHint() {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (localStorage.getItem(DISMISSED_KEY) === '1') return;
    if (!isIosDevice() || isStandaloneMode()) return;
    setVisible(true);
  }, []);

  if (!visible) return null;

  return (
    <div
      role="status"
      className="fixed left-2 right-2 z-40 rounded-xl border border-bambu-green/30 bg-bambu-dark-secondary p-3 shadow-lg bottom-[calc(var(--bottom-chrome,0px)+0.5rem)] mx-auto max-w-md flex items-start gap-3"
    >
      <Download className="mt-0.5 h-5 w-5 shrink-0 text-bambu-green" aria-hidden="true" />
      <p className="min-w-0 flex-1 text-sm text-white">
        {t('nav.installAppIosHint')}
      </p>
      <button
        onClick={() => {
          localStorage.setItem(DISMISSED_KEY, '1');
          setVisible(false);
        }}
        className="shrink-0 rounded p-1 text-bambu-gray transition-colors hover:bg-bambu-dark-tertiary hover:text-white"
        title={t('common.dismiss', { defaultValue: 'Dismiss' })}
      >
        <X className="h-4 w-4" />
      </button>
    </div>
  );
}
