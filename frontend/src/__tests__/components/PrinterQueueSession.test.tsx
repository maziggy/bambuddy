import { useEffect } from 'react';
import { act, screen, waitFor } from '@testing-library/react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { afterEach, expect, it } from 'vitest';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { useAuth } from '../../contexts/AuthContext';
import { getAuthSessionId, setAuthToken, type UserResponse } from '../../api/client';
import { PrintersPage } from '../../pages/PrintersPage';

let login: ReturnType<typeof useAuth>['completeLogin'];
let queueClient: QueryClient;
function LoginProbe() {
  const auth = useAuth();
  const queryClient = useQueryClient();
  useEffect(() => {
    login = auth.completeLogin;
    queueClient = queryClient;
  }, [auth, queryClient]);
  return <>
    <output data-testid="auth-ready">{String(!auth.loading)}</output>
    {auth.user && <PrintersPage />}
  </>;
}
const account = (sub: string, permissions = ['queue:read_own', 'printers:read']) => ({
  id: 17, sub, username: sub, is_admin: false, permissions,
}) as UserResponse;
afterEach(() => setAuthToken(null));

it.each([{ permissions: ['printers:read'] }, { permissions: ['printers:read', 'queue:read_own'] }])(
  'keeps the previous queue hidden on account replacement ($permissions)', async ({ permissions }) => {
    const ownerAJob = { id: 1, position: 1, printer_id: 1, status: 'pending', archive_name: 'Owner A private job' };
    const ownerBJob = { ...ownerAJob, id: 2, archive_name: 'Owner B job' };
    const pendingRequests: string[] = [];
    let serverSession = 'owner-a';
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'Queue fixture', model: 'X1C', serial_number: 'queue-fixture', enabled: true }])),
      http.get('/api/v1/printers/1/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [], temperatures: {} })),
      http.get('/api/v1/queue/', ({ request }) => {
        if (new URL(request.url).searchParams.get('status') !== 'pending') return HttpResponse.json([]);
        expect(request.headers.get('authorization')).toBeNull();
        pendingRequests.push(serverSession);
        if (serverSession === 'owner-a') return HttpResponse.json([ownerAJob]);
        if (serverSession === 'owner-b-allowed') {
          return HttpResponse.json([ownerBJob, { ...ownerBJob, id: 3, position: 2, archive_name: 'Owner B second job' }]);
        }
        return new HttpResponse(null, { status: 403 });
      }),
    );
    render(<LoginProbe />);
    await waitFor(() => expect(screen.getByTestId('auth-ready')).toHaveTextContent('true'));
    act(() => login({ session_expires_at: Math.floor(Date.now() / 1000) + 3600, user: account('owner-A') }));
    const queueBadgeTitle = /^\d+ prints? in queue$/;
    await screen.findByText('Owner A private job');
    expect(screen.getByTitle(queueBadgeTitle)).toHaveTextContent(/^1$/);

    // The server replaces the cookie session with another account sharing the old numeric ID.
    serverSession = 'owner-b-restricted';
    act(() => login({ session_expires_at: Math.floor(Date.now() / 1000) + 3600, user: account('owner-B', permissions) }));
    expect(screen.queryByText('Owner A private job')).not.toBeInTheDocument();
    expect(screen.queryByTitle(queueBadgeTitle)).not.toBeInTheDocument();

    const restrictedQueue = ['queue', 1, 'pending', 'X1C', 'owner-B', getAuthSessionId()];
    const mayReadQueue = permissions.includes('queue:read_own');
    await waitFor(() => expect(queueClient.getQueryState(restrictedQueue)).toMatchObject(
      mayReadQueue
        ? { status: 'error', fetchStatus: 'idle', error: { status: 403 } }
        : { status: 'pending', fetchStatus: 'idle' },
    ));
    expect(screen.queryByText('Owner A private job')).not.toBeInTheDocument();
    expect(screen.queryByTitle(queueBadgeTitle)).not.toBeInTheDocument();

    serverSession = 'owner-b-allowed';
    act(() => login({ session_expires_at: Math.floor(Date.now() / 1000) + 3600, user: account('owner-B') }));
    expect(await screen.findByText('Owner B job')).toBeInTheDocument();
    expect(await screen.findByTitle(queueBadgeTitle)).toHaveTextContent(/^2$/);
    expect(screen.queryByText('Owner A private job')).not.toBeInTheDocument();
    expect(pendingRequests.includes('owner-b-restricted')).toBe(mayReadQueue);
  },
);
