import { useEffect } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { AuthProvider, useAuth } from '../../contexts/AuthContext';
import { api, getAuthSessionId, getBrowserSessionExpiry, setAuthToken } from '../../api/client';
import { usePrinterCardTextScale } from '../../hooks/usePrinterCardTextScale';
import { PrinterCardTextScaleControl } from '../../pages/printers/PrinterCardTextScale';

const prefix = 'printops:card-text-scale:v1:http%3A%2F%2Flocalhost%3A3000:';
const account = { id: 7, sub: 'provider-account', username: 'viewer', role: 'user', is_active: true,
  is_admin: false, auth_source: 'local', groups: [], permissions: [], created_at: '2026-01-01T00:00:00Z' };
let refresh: () => Promise<void>;
let refreshUser: () => Promise<void>;
let signOut: () => Promise<void>;
let finishLogin: ReturnType<typeof useAuth>['completeLogin'];
function Probe({ onRefreshUser }: { onRefreshUser?: (result: Promise<void>) => void } = {}) {
  const auth = useAuth();
  const preference = usePrinterCardTextScale();
  useEffect(() => {
    refresh = auth.refreshAuth;
    finishLogin = auth.completeLogin;
    refreshUser = auth.refreshUser;
    signOut = auth.logout;
  }, [auth]);
  return <>
    <output data-testid="verified">{String(auth.authStatusVerified)}</output>
    <output data-testid="loading">{String(auth.loading)}</output>
    <output data-testid="account">{auth.user?.id}</output>
    <output data-testid="scale">{preference.scale}</output>
    <output data-testid="ready">{String(preference.ready)}</output>
    <button onClick={() => preference.setScale(90)}>Attempt preference write</button>
    {onRefreshUser && <button onClick={() => onRefreshUser(auth.refreshUser())}>Refresh current user</button>}
    <PrinterCardTextScaleControl />
  </>;
}
const expectUnavailable = () => {
  expect(screen.getByTestId('scale')).toHaveTextContent('100');
  expect(screen.getByTestId('ready')).toHaveTextContent('false');
  expect(screen.getByRole('combobox', { name: 'Card text and icons' })).toBeDisabled();
};

describe('card scale with real auth-status provenance', () => {
  let storage: Map<string, string>;
  beforeEach(() => {
    storage = new Map([[prefix + 'appliance', '120'], [prefix + 'user:provider-account', '110']]);
    vi.mocked(localStorage.getItem).mockImplementation(key => storage.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key, value) => { storage.set(key, value); });
    vi.mocked(localStorage.removeItem).mockImplementation(key => { storage.delete(key); });
    setAuthToken(null);
    window.history.replaceState({}, '', '/');
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    setAuthToken(null);
    vi.mocked(localStorage.getItem).mockReset();
    vi.mocked(localStorage.setItem).mockReset();
    vi.mocked(localStorage.removeItem).mockReset();
  });

  it('rejects the appliance preference after an actual status network failure, then recovers to the verified scope', async () => {
    let mode: 'error' | 'on' | 'off' = 'error';
    server.use(
      http.get('/api/v1/auth/status', () => mode === 'error' ? HttpResponse.error()
        : HttpResponse.json({ auth_enabled: mode === 'on', requires_setup: false })),
      http.get('/api/v1/auth/me', () => HttpResponse.json(account)),
    );
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
    expectUnavailable();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'appliance')).toBe('120');
    expect(storage.get(prefix + 'user:provider-account')).toBe('110');

    mode = 'on';
    setAuthToken('provider-test-session');
    await act(async () => { await refresh(); });
    expect(screen.getByTestId('scale')).toHaveTextContent('110');
    expect(screen.getByRole('combobox', { name: 'Card text and icons' })).toBeEnabled();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'user:provider-account')).toBe('90');
    expect(storage.get(prefix + 'appliance')).toBe('120');

    mode = 'off';
    await act(async () => { await refresh(); });
    expect(screen.getByTestId('scale')).toHaveTextContent('120');
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'appliance')).toBe('90');
  });

  it('clears previously verified auth-off provenance while refreshing and after a failed refresh', async () => {
    server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })));
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('scale')).toHaveTextContent('120'));
    let resolveStatus!: () => void;
    const pending = new Promise<void>(resolve => { resolveStatus = resolve; });
    server.use(http.get('/api/v1/auth/status', async () => { await pending; return HttpResponse.error(); }));
    let request!: Promise<void>;
    await act(async () => { request = refresh(); });
    expectUnavailable();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'appliance')).toBe('120');
    await act(async () => { resolveStatus(); await request; });
    expectUnavailable();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'appliance')).toBe('120');

    server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })));
    await act(async () => { await refresh(); });
    expect(screen.getByTestId('scale')).toHaveTextContent('120');
    expect(screen.getByRole('combobox', { name: 'Card text and icons' })).toBeEnabled();
  });
  it('keeps successful auth-on discovery verified without a user and accepts verified token-login identity', async () => {
    setAuthToken('expired-provider-session');
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', () => HttpResponse.json({ detail: 'Invalid token' }, { status: 401 })),
    );
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
    expect(screen.getByTestId('verified')).toHaveTextContent('true');
    expectUnavailable();
    act(() => finishLogin({ session_expires_at: Math.floor(Date.now() / 1000) + 3600, user: account }));
    expect(screen.getByTestId('scale')).toHaveTextContent('110');
    expect(screen.getByRole('combobox', { name: 'Card text and icons' })).toBeEnabled();
    act(() => window.dispatchEvent(new Event('auth:expired')));
    expectUnavailable();
    expect(storage.get(prefix + 'appliance')).toBe('120');
  });

  it.each(['error', 'off'] as const)('keeps the latest %s provenance when an older successful auth-off lookup arrives', async mode => {
    server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })));
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('scale')).toHaveTextContent('120'));
    let releaseOlder!: () => void;
    const pending = new Promise<void>(resolve => { releaseOlder = resolve; });
    let calls = 0;
    server.use(http.get('/api/v1/auth/status', async () => {
      calls += 1;
      if (calls === 1) {
        await pending;
        return HttpResponse.json({ auth_enabled: false, requires_setup: false });
      }
      return mode === 'error' ? HttpResponse.error() : HttpResponse.json({ auth_enabled: false, requires_setup: false });
    }));
    let older!: Promise<void>;
    await act(async () => { older = refresh(); });
    await waitFor(() => expect(calls).toBe(1));
    await act(async () => { await refresh(); });
    if (mode === 'error') expectUnavailable();
    else expect(screen.getByTestId('scale')).toHaveTextContent('120');
    await act(async () => { releaseOlder(); await older; });
    if (mode === 'error') {
      expectUnavailable();
      fireEvent.click(screen.getByText('Attempt preference write'));
      expect(storage.get(prefix + 'appliance')).toBe('120');
    } else {
      expect(screen.getByTestId('scale')).toHaveTextContent('120');
      expect(screen.getByRole('combobox', { name: 'Card text and icons' })).toBeEnabled();
    }
  });

  it.each([
    { source: 'mount', failed: false },
    { source: 'refreshUser', failed: false },
    { source: 'refreshUser', failed: true },
  ] as const)('preserves the active account after a later $source result (failed=$failed)', async ({ source, failed }) => {
    storage.set(prefix + 'user:account-b', '120');
    setAuthToken('token-a');
    let releaseA!: () => void;
    const pending = new Promise<void>(resolve => { releaseA = resolve; });
    let markStarted!: () => void;
    const requestStarted = new Promise<void>(resolve => { markStarted = resolve; });
    let requests = 0;
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', async ({ request }) => {
        expect(request.headers.get('Authorization')).toBe('Bearer token-a');
        requests++;
        if (source === 'mount' || requests > 1) {
          markStarted();
          await pending;
          if (failed) return HttpResponse.json({ detail: 'Refresh failed' }, { status: 503 });
        }
        return HttpResponse.json(account);
      }),
    );
    let refreshRequest: Promise<void> | undefined;
    render(<AuthProvider><Probe onRefreshUser={result => { refreshRequest = result; }} /></AuthProvider>);
    if (source === 'refreshUser') {
      await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
      expect(screen.getByTestId('scale')).toHaveTextContent('110');
      fireEvent.click(screen.getByRole('button', { name: 'Refresh current user' }));
    }
    await requestStarted;
    expect(requests).toBe(source === 'mount' ? 1 : 2);
    const sessionA = getAuthSessionId();
    const latestExpiry = Math.floor(Date.now() / 1000) + 3600;
    act(() => finishLogin({ session_expires_at: latestExpiry, user: { ...account, id: 8, sub: 'account-b' } }));
    expect(getAuthSessionId()).toBeGreaterThan(sessionA);
    await act(async () => { releaseA(); await refreshRequest; });
    await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
    await waitFor(() => expect(screen.getByTestId('scale')).toHaveTextContent('120'));
    expect(getBrowserSessionExpiry()).toBe(latestExpiry);
    expect(screen.getByTestId('account')).toHaveTextContent('8');
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'user:provider-account')).toBe('110');
    expect(storage.get(prefix + 'user:account-b')).toBe('90');
  });

  it.each(['expired', 'logout'] as const)('cannot revive preference identity after %s while /me is pending', async boundary => {
    setAuthToken('token-a');
    let releaseA!: () => void;
    const pending = new Promise<void>(resolve => { releaseA = resolve; });
    let requests = 0;
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', async () => { requests++; await pending; return HttpResponse.json(account); }),
    );
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(requests).toBe(1));
    server.use(http.post('/api/v1/auth/logout', () => HttpResponse.json({ message: 'Logged out' })));
    await act(async () => {
      if (boundary === 'logout') await signOut();
      else window.dispatchEvent(new Event('auth:expired'));
    });
    await act(async () => { releaseA(); });
    await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
    expectUnavailable();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'user:provider-account')).toBe('110');
  });

  it('invalidates proof on actual token changes, including switching back to identical token bytes', async () => {
    setAuthToken('token-a');
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', () => HttpResponse.json(account)),
    );
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('scale')).toHaveTextContent('110'));
    const sessionA = getAuthSessionId();
    act(() => setAuthToken('token-b'));
    expect(getAuthSessionId()).toBeGreaterThan(sessionA);
    expectUnavailable();
    act(() => setAuthToken('token-a'));
    expect(getAuthSessionId()).toBeGreaterThan(sessionA + 1);
    expectUnavailable();
    fireEvent.click(screen.getByText('Attempt preference write'));
    expect(storage.get(prefix + 'user:provider-account')).toBe('110');
    await act(async () => { await refreshUser(); });
    expect(screen.getByTestId('scale')).toHaveTextContent('110');
  });

  it.each([false, true])('handles silent renewal with intervening login = %s without transferring another account proof', async switchAccount => {
    server.use(http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })));
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId('loading')).toHaveTextContent('false'));
    vi.useFakeTimers();
    const expiry = Math.floor(Date.now() / 1000) + 60;
    let release!: (value: { session_expires_at: number; token_type: string }) => void;
    const pending = new Promise<{ session_expires_at: number; token_type: string }>(resolve => { release = resolve; });
    const renewal = vi.spyOn(api, 'refreshToken').mockReturnValue(pending);
    act(() => finishLogin({ session_expires_at: expiry, user: account }));
    const sessionA = getAuthSessionId();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(renewal).toHaveBeenCalledOnce();
    if (switchAccount) act(() => finishLogin({ session_expires_at: Math.floor(Date.now() / 1000) + 3600, user: { ...account, id: 8, sub: 'account-b' } }));
    const latestExpiry = getBrowserSessionExpiry();
    await act(async () => { release({ session_expires_at: expiry + 3600, token_type: 'cookie' }); });
    expect(getAuthSessionId()).toBeGreaterThan(sessionA);
    if (switchAccount) {
      expect(getBrowserSessionExpiry()).toBe(latestExpiry);
      expect(screen.getByTestId('scale')).toHaveTextContent('100');
      expect(screen.getByTestId('ready')).toHaveTextContent('true');
      fireEvent.click(screen.getByText('Attempt preference write'));
      expect(storage.get(prefix + 'user:provider-account')).toBe('110');
      expect(storage.get(prefix + 'user:account-b')).toBe('90');
    } else {
      expect(screen.getByTestId('scale')).toHaveTextContent('110');
      fireEvent.click(screen.getByText('Attempt preference write'));
      expect(storage.get(prefix + 'user:provider-account')).toBe('90');
    }
  });

});
