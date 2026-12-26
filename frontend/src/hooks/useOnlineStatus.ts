import { useSyncExternalStore } from 'react';

const subscribe = (onChange: () => void) => {
  window.addEventListener('online', onChange);
  window.addEventListener('offline', onChange);
  return () => {
    window.removeEventListener('online', onChange);
    window.removeEventListener('offline', onChange);
  };
};

/**
 * True while the browser reports a network connection.
 *
 * Drives the offline banner in the app shell: the service worker keeps the
 * cached UI usable and the API surfaces synthetic offline errors, so the
 * user needs an explicit signal why nothing is updating.
 */
export function useOnlineStatus(): boolean {
  return useSyncExternalStore(
    subscribe,
    () => navigator.onLine,
    () => true,
  );
}
