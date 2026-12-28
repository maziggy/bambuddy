/**
 * Tests for the AuthContext permission helpers.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter } from 'react-router';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { AuthProvider, useAuth } from '../../contexts/AuthContext';
import { ThemeProvider } from '../../contexts/ThemeContext';
import { ToastProvider } from '../../contexts/ToastContext';
import { api, getAuthToken, getBrowserSessionExpiry, setAuthToken, type LoginResponse, type Permission } from '../../api/client';

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

  return function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          {/* ThemeProvider sits inside AuthProvider (matches App.tsx
              after the GHSA-r2qv login-page-quiet fix) so its
              useAuth() call resolves. */}
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>{children}</ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>
    );
  };
}

describe('AuthContext', () => {
  it.each(['/overlay/1', '/camera/1', '/camwall'])('preserves the streaming token on %s across bootstrap without importing login auth', async (path) => {
    setAuthToken(null);
    window.history.replaceState({}, '', `${path}?token=bblt_fixture&fps=20`);
    server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })));
    const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.loading).toBe(false));
    try {
      expect(window.location.search).toBe('?token=bblt_fixture&fps=20');
      expect(getAuthToken()).toBeNull();
    } finally {
      window.history.replaceState({}, '', '/');
      setAuthToken(null);
    }
  });

  it.each([
    ['/dashboard?token=bb_fixture&tab=printers', 'bb_fixture', '?tab=printers', ''],
    ['/spoolbuddy#token=bb_fragment_kiosk', 'bb_fragment_kiosk', '', ''],
    ['/spoolbuddy#token=bb_frag&view=kiosk', 'bb_frag', '', '#view=kiosk'],
  ])('exchanges the URL credential for a cookie at %s', async (path, apiKey, search, hash) => {
    setAuthToken(null);
    const expiry = Math.floor(Date.now() / 1000) + 3600;
    const exchange = vi.fn(({ request }: { request: Request }) => {
      expect(request.headers.get('X-API-Key')).toBe(apiKey);
      expect(request.headers.get('X-PrintOps-Session')).toBe('persistent');
      return HttpResponse.json({ session_expires_at: expiry });
    });
    window.history.replaceState({}, '', path);
    server.use(
      http.post('/api/v1/auth/browser-session', exchange),
      http.get('/api/v1/auth/status', () => HttpResponse.json({
        auth_enabled: true, requires_setup: false, session_expires_at: expiry,
      })),
      http.get('/api/v1/auth/me', ({ request }) => {
        expect(request.headers.get('Authorization')).toBeNull();
        return HttpResponse.json({ id: 0, username: 'api-key', is_active: true, permissions: [], groups: [] });
      }),
    );
    try {
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.user?.username).toBe('api-key'));
      expect(exchange).toHaveBeenCalledOnce();
      expect(getAuthToken()).toBeNull();
      expect(getBrowserSessionExpiry()).toBe(expiry);
      expect(window.location.search).toBe(search);
      expect(window.location.hash).toBe(hash);
    } finally {
      window.history.replaceState({}, '', '/');
      setAuthToken(null);
    }
  });

  describe('when auth is disabled', () => {
    beforeEach(() => {
      server.use(
        http.get('/api/v1/auth/status', () => {
          return HttpResponse.json({
            auth_enabled: false,
            requires_setup: false,
          });
        })
      );
    });

    it('authEnabled is false', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(false);
      });
    });

    it('hasPermission returns true for any permission when auth disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(false);
      });

      // When auth is disabled, all permissions should be granted
      expect(result.current.hasPermission('printers:read' as Permission)).toBe(true);
      expect(result.current.hasPermission('settings:update' as Permission)).toBe(true);
      expect(result.current.hasPermission('users:delete' as Permission)).toBe(true);
    });

    it('hasAnyPermission returns true for any permissions when auth disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(false);
      });

      expect(
        result.current.hasAnyPermission('printers:read' as Permission, 'settings:update' as Permission)
      ).toBe(true);
    });

    it('hasAllPermissions returns true for any permissions when auth disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(false);
      });

      expect(
        result.current.hasAllPermissions('printers:read' as Permission, 'settings:update' as Permission)
      ).toBe(true);
    });
  });

  describe('when auth requires setup', () => {
    beforeEach(() => {
      server.use(
        http.get('/api/v1/auth/status', () => {
          return HttpResponse.json({
            auth_enabled: false,
            requires_setup: true,
          });
        })
      );
    });

    it('requiresSetup is true', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.requiresSetup).toBe(true);
      });
    });
  });

  describe('when auth is enabled but not logged in', () => {
    beforeEach(() => {
      // Clear any stored token
      localStorage.removeItem('auth_token');

      server.use(
        http.get('/api/v1/auth/status', () => {
          return HttpResponse.json({
            auth_enabled: true,
            requires_setup: false,
          });
        })
      );
    });

    it('user is null when not logged in', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(true);
      });

      // User should be null when not logged in
      expect(result.current.user).toBeNull();
    });

    it('hasPermission returns false when not logged in', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.authEnabled).toBe(true);
      });

      // Without a user, permissions should be denied
      expect(result.current.hasPermission('printers:read' as Permission)).toBe(false);
    });
  });

  describe('CVE-2026-25505 fix: auth disabled grants all access', () => {
    beforeEach(() => {
      server.use(
        http.get('/api/v1/auth/status', () => {
          return HttpResponse.json({
            auth_enabled: false,
            requires_setup: false,
          });
        })
      );
    });

    it('isAdmin is true when auth is disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.loading).toBe(false);
      });

      // When auth disabled, user is treated as admin
      expect(result.current.isAdmin).toBe(true);
    });

    it('canModify allows all modifications when auth disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.loading).toBe(false);
      });

      // All canModify checks should pass when auth is disabled
      expect(result.current.canModify('queue', 'update', 1)).toBe(true);
      expect(result.current.canModify('queue', 'update', 999)).toBe(true);
      expect(result.current.canModify('queue', 'update', null)).toBe(true);
      expect(result.current.canModify('archives', 'delete', 1)).toBe(true);
      expect(result.current.canModify('library', 'update', null)).toBe(true);
    });

    it('all permissions are granted when auth is disabled', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.loading).toBe(false);
      });

      // All permission checks should pass
      expect(result.current.hasPermission('archives:read' as Permission)).toBe(true);
      expect(result.current.hasPermission('archives:delete_all' as Permission)).toBe(true);
      expect(result.current.hasPermission('settings:update' as Permission)).toBe(true);
      expect(result.current.hasPermission('api_keys:create' as Permission)).toBe(true);
      expect(result.current.hasPermission('groups:delete' as Permission)).toBe(true);
    });

    it('hasAnyPermission returns true for protected permissions', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.loading).toBe(false);
      });

      expect(
        result.current.hasAnyPermission(
          'api_keys:create' as Permission,
          'groups:delete' as Permission
        )
      ).toBe(true);
    });

    it('hasAllPermissions returns true for any combination', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.loading).toBe(false);
      });

      expect(
        result.current.hasAllPermissions(
          'settings:update' as Permission,
          'api_keys:create' as Permission,
          'groups:delete' as Permission
        )
      ).toBe(true);
    });
  });

  describe('auth:expired event (#1698)', () => {
    beforeEach(() => {
      // authToken is a module-level variable initialised once at import time;
      // writing to sessionStorage after import doesn't propagate. Use the
      // canonical setter so checkAuthStatus() finds the token and loads /me.
      setAuthToken('valid-token');
      server.use(
        http.get('/api/v1/auth/status', () => {
          return HttpResponse.json({
            auth_enabled: true,
            requires_setup: false,
          });
        })
      );
    });

    afterEach(() => {
      setAuthToken(null);
    });

    it('clears user when an auth:expired event is dispatched', async () => {
      const { result } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      // Wait for the initial user load from /auth/me.
      await waitFor(() => {
        expect(result.current.user).not.toBeNull();
      });

      // Simulate client.ts dispatching the event after a 401 + token clear.
      act(() => {
        window.dispatchEvent(new CustomEvent('auth:expired'));
      });

      // User is cleared synchronously — ProtectedRoute (App.tsx:101) sees
      // user === null and redirects to /login on the next render.
      await waitFor(() => {
        expect(result.current.user).toBeNull();
      });
    });

    it('does not crash when the event fires after unmount', async () => {
      const { result, unmount } = renderHook(() => useAuth(), {
        wrapper: createWrapper(),
      });

      await waitFor(() => {
        expect(result.current.user).not.toBeNull();
      });

      unmount();

      // mountedRef guards setUser; dispatching after unmount must be a no-op,
      // not a React state-update-after-unmount warning.
      expect(() => {
        window.dispatchEvent(new CustomEvent('auth:expired'));
      }).not.toThrow();
    });
  });

  describe('browser session validation on mount', () => {
    const expiry = Math.floor(Date.now() / 1000) + 3600;
    beforeEach(() => {
      setAuthToken(null);
      server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({
        auth_enabled: true, requires_setup: false, session_expires_at: expiry,
      })));
    });
    afterEach(() => { setAuthToken(null); });

    it('keeps session metadata when the current user endpoint fails transiently', async () => {
      server.use(http.get('/api/v1/auth/me', () => new HttpResponse(null, { status: 500 })));
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.loading).toBe(false), { timeout: 4000 });
      expect(result.current.user).toBeNull();
      expect(result.current.authRetrying).toBe(true);
      expect(getBrowserSessionExpiry()).toBe(expiry);
    });

    it('clears session metadata after a definitive rejection', async () => {
      server.use(http.get('/api/v1/auth/me', () =>
        HttpResponse.json({ detail: 'Could not validate credentials' }, { status: 401 })));
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.loading).toBe(false));
      expect(result.current.user).toBeNull();
      expect(getBrowserSessionExpiry()).toBeNull();
    });

    it('loads the user when the session is valid', async () => {
      server.use(http.get('/api/v1/auth/me', () => HttpResponse.json({
        id: 1, username: 'alice', is_active: true, permissions: [], groups: [],
      })));
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.user?.username).toBe('alice'));
      expect(getBrowserSessionExpiry()).toBe(expiry);
    });

    it('renews an open session long before it expires and backs off after a failure', async () => {
      const now = Math.floor(Date.now() / 1000);
      const day = 24 * 3600;
      const refresh = vi.spyOn(api, 'refreshToken')
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValue({ session_expires_at: now + day, session_renew_at: now + day / 12 });
      const timers = vi.spyOn(globalThis, 'setTimeout');
      const scheduled = (min: number, max: number) => timers.mock.calls
        .find(([, delay]) => delay !== undefined && delay >= min && delay <= max)?.[0] as (() => void) | undefined;
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({
          auth_enabled: true, requires_setup: false, session_expires_at: now + day / 2, session_renew_at: now - 60,
        })),
        http.get('/api/v1/auth/me', () => HttpResponse.json({
          id: 1, username: 'alice', is_active: true, permissions: [], groups: [],
        })),
      );
      try {
        const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
        await waitFor(() => expect(result.current.user?.username).toBe('alice'));
        await waitFor(() => expect(scheduled(5000, 5000)).toBeDefined());
        act(() => { scheduled(5000, 5000)!(); });
        expect(refresh).toHaveBeenCalledTimes(1);

        // The failed attempt is retried after five minutes, not every five seconds.
        await waitFor(() => expect(scheduled(280_000, 300_000)).toBeDefined());
        const retry = scheduled(280_000, 300_000)!;
        const clock = vi.spyOn(Date, 'now').mockReturnValue((now + 301) * 1000);
        await act(async () => { retry(); });
        clock.mockRestore();
        expect(refresh).toHaveBeenCalledTimes(2);
        await waitFor(() => expect(getBrowserSessionExpiry()).toBe(now + day));
      } finally {
        timers.mockRestore();
        refresh.mockRestore();
      }
    });
  });

  it('recovers the kiosk cookie session when the auth status endpoint returns', async () => {
    setAuthToken(null);
    vi.mocked(localStorage.setItem).mockClear();
    window.history.replaceState({}, '', '/spoolbuddy?token=bb_new_kiosk');
    let statusAvailable = false;
    const expiry = Math.floor(Date.now() / 1000) + 3600;
    server.use(
      http.post('/api/v1/auth/browser-session', () => HttpResponse.json({ session_expires_at: expiry })),
      http.get('/api/v1/auth/status', () => statusAvailable
        ? HttpResponse.json({ auth_enabled: true, requires_setup: false, session_expires_at: expiry })
        : HttpResponse.json({ detail: 'Temporary outage' }, { status: 503 })),
      http.get('/api/v1/auth/me', () => HttpResponse.json({
        id: 0, username: 'api-key', is_active: true, permissions: [], groups: [],
      })),
    );
    try {
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.authRetrying).toBe(true));
      expect(result.current.authStatusVerified).toBe(false);
      expect(getAuthToken()).toBeNull();
      expect(window.location.search).toBe('');

      statusAvailable = true;
      await waitFor(() => expect(result.current.user?.username).toBe('api-key'), { timeout: 4000 });
      expect(result.current.authRetrying).toBe(false);
      expect(result.current.authStatusVerified).toBe(true);
      expect(localStorage.setItem).not.toHaveBeenCalledWith('auth_token', expect.any(String));
    } finally {
      window.history.replaceState({}, '', '/');
      setAuthToken(null);
    }
  });

  it('waits without opening an anonymous dashboard when authentication discovery fails', async () => {
    setAuthToken(null);
    let statusAvailable = false;
    server.use(http.get('/api/v1/auth/status', () => statusAvailable
      ? HttpResponse.json({ auth_enabled: true, requires_setup: false })
      : HttpResponse.json({}, { status: 503 })));
    const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.authRetrying).toBe(true));
    expect(result.current.authStatusVerified).toBe(false);

    statusAvailable = true;
    await waitFor(() => expect(result.current.authRetrying).toBe(false), { timeout: 4000 });
    expect(result.current.authEnabled).toBe(true);
    expect(result.current.user).toBeNull();
  });

  it('uses the renewed JWT when a live socket closes during silent renewal', async () => {
    const initialJwt = `fixture.${btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 60 }))}.signature`;
    const replacementJwt = 'renewed-session';
    setAuthToken(initialJwt);
    const status = vi.fn(() => HttpResponse.json({ auth_enabled: true, requires_setup: false }));
    const currentUser = vi.fn(({ request }: { request: Request }) => {
      const authorization = request.headers.get('Authorization');
      return HttpResponse.json({ id: 1, username: authorization === `Bearer ${initialJwt}` ? 'original' : 'renewed', is_active: true });
    });
    let finishRenewal!: (value: LoginResponse) => void;
    const pending = new Promise<LoginResponse>(resolve => { finishRenewal = resolve; });
    const refresh = vi.spyOn(api, 'refreshToken').mockReturnValue(pending);
    const timers = vi.spyOn(globalThis, 'setTimeout');
    server.use(http.get('/api/v1/auth/status', status), http.get('/api/v1/auth/me', currentUser));
    try {
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.user?.username).toBe('original'));
      const scheduled = timers.mock.calls.find(([callback, delay]) => typeof callback === 'function' && delay === 5000);
      expect(scheduled).toBeDefined();
      act(() => { (scheduled![0] as () => void)(); });
      expect(refresh).toHaveBeenCalledTimes(1);

      await act(async () => { window.dispatchEvent(new Event('auth:recheck')); });
      expect(status).toHaveBeenCalledTimes(1);
      finishRenewal({ access_token: replacementJwt });
      await waitFor(() => expect(result.current.user?.username).toBe('renewed'));
      expect(getAuthToken()).toBe(replacementJwt);
      expect(status).toHaveBeenCalledTimes(2);
    } finally {
      timers.mockRestore();
      refresh.mockRestore();
      setAuthToken(null);
    }
  });

  it('sends the issuing JWT for revocation before clearing the browser session', async () => {
    setAuthToken('session-to-revoke');
    const revoke = vi.fn(({ request }: { request: Request }) => {
      expect(request.headers.get('Authorization')).toBe('Bearer session-to-revoke');
      expect(request.keepalive).toBe(true);
      return HttpResponse.json({ message: 'Logged out' });
    });
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', () => HttpResponse.json({
        id: 1, username: 'alice', is_active: true, permissions: [], groups: [],
      })),
      http.post('/api/v1/auth/logout', revoke),
    );
    const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.user?.username).toBe('alice'));
    await act(async () => { await result.current.logout(); });
    expect(getAuthToken()).toBeNull();
    expect(result.current.user).toBeNull();
    await waitFor(() => expect(revoke).toHaveBeenCalledTimes(1));
  });

  describe('live connection auth recheck', () => {
    const user = { id: 1, username: 'alice', sub: 'alice-sub', is_active: true, permissions: [], groups: [] };

    afterEach(() => setAuthToken(null));

    it('updates an open anonymous tab when the server enables login', async () => {
      let enabled = false;
      setAuthToken(null);
      server.use(http.get('/api/v1/auth/status', () =>
        HttpResponse.json({ auth_enabled: enabled, requires_setup: false })));
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.authStatusVerified).toBe(true));
      expect(result.current.authEnabled).toBe(false);

      enabled = true;
      act(() => { window.dispatchEvent(new Event('auth:recheck')); });
      await waitFor(() => expect(result.current.authEnabled).toBe(true));
      expect(result.current.user).toBeNull();
      expect(result.current.authStatusVerified).toBe(true);
    });

    it.each([401, 403])('clears the active user after a definitive %s from the server', async (status) => {
      let denied = false;
      const token = status === 403 ? 'bb_kiosk' : 'valid-token';
      setAuthToken(token);
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/auth/me', () => denied
          ? HttpResponse.json({ detail: 'Token has been revoked' }, { status })
          : HttpResponse.json(user)),
      );
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.user?.username).toBe('alice'));

      denied = true;
      act(() => { window.dispatchEvent(new Event('auth:recheck')); });
      await waitFor(() => expect(result.current.user).toBeNull());
      expect(result.current.authEnabled).toBe(true);
      expect(result.current.preferenceSubject).toBeNull();
      expect(getAuthToken()).toBe(status === 403 ? token : null);
    });

    it('keeps the active session during a failed status probe and retries when the server returns', async () => {
      setAuthToken('valid-token');
      const statusReply = vi.fn(() => HttpResponse.json({ auth_enabled: true, requires_setup: false }));
      server.use(
        http.get('/api/v1/auth/status', statusReply),
        http.get('/api/v1/auth/me', () => HttpResponse.json(user)),
      );
      const { result } = renderHook(() => useAuth(), { wrapper: createWrapper() });
      await waitFor(() => expect(result.current.user?.username).toBe('alice'));

      statusReply.mockClear();
      statusReply.mockImplementationOnce(() => HttpResponse.json({}, { status: 503 }));
      statusReply.mockImplementationOnce(() => HttpResponse.json({ auth_enabled: false, requires_setup: false }));
      act(() => { window.dispatchEvent(new Event('auth:recheck')); });
      await waitFor(() => expect(statusReply).toHaveBeenCalledTimes(1));
      expect(result.current.authEnabled).toBe(true);
      expect(result.current.user?.username).toBe('alice');
      expect(getAuthToken()).toBe('valid-token');

      await waitFor(() => expect(result.current.authEnabled).toBe(false), { timeout: 4000 });
      expect(statusReply).toHaveBeenCalledTimes(2);
      expect(result.current.authStatusVerified).toBe(true);
    });
  });
});
