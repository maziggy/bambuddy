if ('serviceWorker' in navigator) {
  if (location.pathname.startsWith('/spoolbuddy')) {
    navigator.serviceWorker.getRegistrations().then((regs) => {
      if (regs.length > 0) {
        Promise.all([
          ...regs.map((r) => r.unregister()),
          caches.keys().then((names) => Promise.all(names.map((n) => caches.delete(n)))),
        ]).then(() => location.reload());
      }
    });
  } else {
    // Capture controller state at script-load. Used to decide whether a
    // subsequent `controllerchange` is a deploy-pickup (had a prior SW →
    // the new bundle takes over) or a first install (no prior SW → skip
    // the reload; the in-flight React mount would otherwise race the
    // forced navigation, leaving the page wedged on a spinner. The previous
    // approach — `client.navigate(client.url)` from the SW's activate
    // handler — exhibited that race in Chromium and a waitUntil hang in
    // Firefox, both surfaced on every fresh demo subdomain).
    const hadController = !!navigator.serviceWorker.controller;
    let reloading = false;
    let registrationPromise = null;

    // Unattended, screen-only routes keep the automatic deploy-pickup reload
    // so a kiosk/overlay picks up new builds without anyone tapping anything.
    // Interactive pages instead get the `printops:update-ready` event; the
    // app shows an update banner and the user decides when to reload, so a
    // deploy cannot hard-reload the UI in the middle of an input.
    const autoReloadRoute = /^\/(camwall|overlay)(\/|$)/.test(location.pathname);
    const UPDATE_FLAG = 'printopsUpdateReady';
    const notifyUpdateReady = () => {
      // The banner lives in the main Layout, but a deploy can take over while
      // the user is on a route without it (e.g. /login). The flag lets the
      // banner catch up once the Layout mounts.
      try {
        sessionStorage.setItem(UPDATE_FLAG, '1');
      } catch (error) {
        // Storage can be unavailable; the event still fires.
      }
      window.dispatchEvent(new CustomEvent('printops:update-ready'));
    };
    const checkForUpdate = () => {
      if (!registrationPromise) return;
      registrationPromise
        .then((registration) => {
          if (registration.waiting && navigator.serviceWorker.controller) {
            notifyUpdateReady();
          }
        })
        .catch(() => {});
    };

    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (!hadController || reloading) return;
      if (autoReloadRoute) {
        reloading = true;
        location.reload();
        return;
      }
      notifyUpdateReady();
    });
    window.addEventListener('load', () => {
      registrationPromise = navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' });
      registrationPromise
        .then((registration) => {
          console.log('SW registered:', registration.scope);
          checkForUpdate();
        })
        .catch((error) => {
          console.log('SW registration failed:', error);
        });
    });
    // A worker that downloaded while the app was backgrounded (iOS freezes
    // timers while suspended) is picked up when the app becomes visible
    // again, not only on the next full load.
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') checkForUpdate();
    });
  }
}
