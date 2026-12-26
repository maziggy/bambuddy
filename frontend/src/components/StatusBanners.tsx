import { useEffect, useState } from 'react';
import { ArrowUpCircle, CloudOff, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useOnlineStatus } from '../hooks/useOnlineStatus';

const DISMISSED_KEY = 'dismissedSwUpdate';
const MISSED_FLAG = 'printopsUpdateReady';

/**
 * Service-worker update banner. `sw-register.js` dispatches
 * `printops:update-ready` when a new build has taken over (or is waiting);
 * the user decides when to reload, so a deploy cannot interrupt an input.
 * The kiosk/overlay routes never dispatch the event — they keep reloading
 * automatically.
 */
export function SwUpdateBanner() {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (sessionStorage.getItem(DISMISSED_KEY) === '1') return undefined;
    const onUpdateReady = () => setVisible(true);
    window.addEventListener('printops:update-ready', onUpdateReady);
    // A deploy may have been announced before this Layout mounted (routes
    // outside it, like /login) or downloaded while the app was backgrounded.
    if (sessionStorage.getItem(MISSED_FLAG) === '1') {
      sessionStorage.removeItem(MISSED_FLAG);
      setVisible(true);
    }
    return () => window.removeEventListener('printops:update-ready', onUpdateReady);
  }, []);

  if (!visible) return null;

  const dismiss = () => {
    sessionStorage.setItem(DISMISSED_KEY, '1');
    setVisible(false);
  };

  return (
    <div className="bg-bambu-green/20 border-b border-bambu-green/30 px-4 py-2 flex items-center justify-between">
      <div className="flex items-center gap-2 text-sm">
        <ArrowUpCircle className="w-4 h-4 text-bambu-green shrink-0" />
        <span>{t('nav.swUpdateReady', { defaultValue: 'A new app version is ready.' })}</span>
        <button
          onClick={() => {
            // Consume the missed-event flag so the fresh bundle does not
            // re-prompt after the reload.
            sessionStorage.removeItem(MISSED_FLAG);
            window.location.reload();
          }}
          className="text-bambu-green hover:text-bambu-green/80 font-medium underline"
        >
          {t('nav.swUpdateReload', { defaultValue: 'Reload' })}
        </button>
      </div>
      <button
        onClick={dismiss}
        className="p-1 hover:bg-bambu-dark-tertiary rounded transition-colors"
        title={t('common.dismiss', { defaultValue: 'Dismiss' })}
      >
        <X className="w-4 h-4" />
      </button>
    </div>
  );
}

/**
 * Offline banner for the app shell. The service worker serves the cached UI
 * while the API fails with synthetic offline errors; without this banner the
 * user only sees stale data and failing actions with no explanation.
 */
export function OfflineBanner() {
  const { t } = useTranslation();
  const online = useOnlineStatus();

  if (online) return null;

  return (
    <div className="bg-orange-100 dark:bg-orange-500/20 border-b border-orange-300 dark:border-orange-500/30 px-4 py-2 flex items-center gap-2 text-sm">
      <CloudOff className="w-4 h-4 text-orange-500 shrink-0" />
      <span className="text-orange-800 dark:text-orange-200">
        {t('nav.offlineBanner', {
          defaultValue: 'No connection — PrintOps is offline and showing cached data.',
        })}
      </span>
    </div>
  );
}
