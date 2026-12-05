import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { runInNewContext } from 'node:vm';
import { describe, expect, it, vi } from 'vitest';

const worker = readFileSync(resolve(__dirname, '../../../public/sw.js'), 'utf8');

function dispatchRequest(path: string, mode = 'navigate', referrer = '') {
  const self = Object.assign(new EventTarget(), { location: new URL('https://bambuddy.test') });
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 503 }));
  const respondWith = vi.fn();
  runInNewContext(worker, { self, URL, fetch });
  const request = { url: new URL(path, self.location).href, mode, referrer, method: 'GET' };
  self.dispatchEvent(Object.assign(new Event('fetch'), { request, respondWith }));
  return { fetch, respondWith };
}

describe('service worker navigation during OIDC sign-in', () => {
  it.each([
    '/api/v1/auth/oidc/callback?code=example&state=example',
    '/api/v1/auth/oidc/callback/?error=access_denied',
    '/login',
    '/login#oidc_token=example',
    '/login/?oidc_error=no_linked_account',
  ])('leaves %s to the browser', (path) => {
    const { fetch, respondWith } = dispatchRequest(path);
    expect(respondWith).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each(['/login', '/login/?oidc_error=no_linked_account'])(
    'leaves concurrent API requests from %s to the browser',
    (loginPath) => {
      const { fetch, respondWith } = dispatchRequest(
        '/api/v1/auth/advanced-auth/status', 'cors', new URL(loginPath, 'https://bambuddy.test').href,
      );
      expect(respondWith).not.toHaveBeenCalled();
      expect(fetch).not.toHaveBeenCalled();
    },
  );

  it.each(['https://bambuddy.test/printers', 'https://provider.test/login', 'about:client', ''])(
    'keeps the existing API handler for other referrers (%s)',
    (referrer) => {
      expect(dispatchRequest('/api/v1/auth/status', 'cors', referrer).respondWith).toHaveBeenCalledOnce();
    },
  );

  it('still handles regular page navigations', () => {
    expect(dispatchRequest('/printers').respondWith).toHaveBeenCalledOnce();
  });
});
