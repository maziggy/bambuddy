import { QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '../../api/client';
import { LoginPage } from '../../pages/LoginPage';
import { server } from '../mocks/server';
import { createTestQueryClient, render } from '../utils';

afterEach(() => {
  window.history.replaceState(null, '', '/');
  vi.restoreAllMocks();
});

it('waits for a manual sign-in after the callback fails and autologin status arrives late', async () => {
  let releaseStatus!: () => void;
  const pendingStatus = new Promise<void>((resolve) => { releaseStatus = resolve; });
  const authorize = vi.spyOn(api, 'getOIDCAuthorizeUrl').mockResolvedValue({ auth_url: 'https://idp.test/login' });
  server.use(
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, setup_required: false })),
    http.get('/api/v1/auth/advanced-auth/status', async () => {
      await pendingStatus;
      return HttpResponse.json({ autologin_provider_id: 1, local_login_enabled: false });
    }),
    http.get('/api/v1/auth/oidc/providers', () => HttpResponse.json([{ id: 1, name: 'Test SSO' }])),
    http.post('/api/v1/auth/oidc/exchange', () => HttpResponse.error()),
  );
  window.history.replaceState(null, '', '/login#oidc_token=test-code');
  render(<LoginPage />);

  await waitFor(() => expect(window.location.hash).toBe(''));
  expect(screen.getByLabelText(/^username$/i)).toBeInTheDocument();
  releaseStatus();
  await waitFor(() => expect(screen.queryByLabelText(/^username$/i)).toBeNull());
  expect(authorize).not.toHaveBeenCalled();

  fireEvent.click(await screen.findByRole('button', { name: /sign in with test sso/i }));
  await waitFor(() => expect(authorize).toHaveBeenCalledExactlyOnceWith(1));
});

it('shows a provider error and waits for manual sign-in when autologin is already enabled', async () => {
  const client = createTestQueryClient();
  client.setQueryDefaults(['advancedAuthStatus'], { staleTime: Infinity });
  client.setQueryData(['advancedAuthStatus'], { autologin_provider_id: 1, local_login_enabled: false });
  const authorize = vi.spyOn(api, 'getOIDCAuthorizeUrl').mockResolvedValue({ auth_url: 'https://idp.test/login' });
  server.use(
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, setup_required: false })),
    http.get('/api/v1/auth/oidc/providers', () => HttpResponse.json([{ id: 1, name: 'Test SSO' }])),
  );
  window.history.replaceState(null, '', '/login?oidc_error=no_linked_account');
  render(<QueryClientProvider client={client}><LoginPage /></QueryClientProvider>);

  expect(await screen.findByText('No local account is linked to this OIDC identity')).toBeInTheDocument();
  await waitFor(() => expect(window.location.search).toBe(''));
  expect(window.location.pathname).toBe('/login');
  expect(authorize).not.toHaveBeenCalled();

  fireEvent.click(await screen.findByRole('button', { name: /sign in with test sso/i }));
  await waitFor(() => expect(authorize).toHaveBeenCalledExactlyOnceWith(1));
});
