/**
 * Account menu → Connected apps (#3293): every user sees the apps they let in
 * and revokes one, not only an admin.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { api, type ConnectedAppGrant } from '../../api/client';

const mockUseAuth = { authEnabled: true, user: { id: 9, username: 'student' }, hasPermission: () => false };
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { MyConnectedAppsPage } from '../../pages/MyConnectedAppsPage';
import { AccountMenu } from '../../components/AccountMenu';

function grant(overrides: Partial<ConnectedAppGrant> = {}): ConnectedAppGrant {
  return {
    app_id: 1,
    app_name: 'Order Desk',
    client_type: 'confidential',
    acts_as_user: false,
    enabled: true,
    granted_at: '2026-11-30T10:00:00Z',
    last_sign_in_at: null,
    signed_in_until: null,
    ...overrides,
  };
}

beforeEach(() => {
  mockUseAuth.authEnabled = true;
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('MyConnectedAppsPage', () => {
  it('lists the apps the user let in, with what each may do', async () => {
    vi.spyOn(api, 'listMyConnectedApps').mockResolvedValue([
      grant(),
      grant({
        app_id: 2,
        app_name: 'Phone',
        client_type: 'native',
        acts_as_user: true,
        granted_at: null,
        last_sign_in_at: '2026-12-01T08:00:00Z',
        signed_in_until: '2026-12-02T08:00:00Z',
      }),
    ]);

    render(<MyConnectedAppsPage />);

    expect(await screen.findByText('Order Desk')).toBeInTheDocument();
    expect(screen.getByText(/Knows who you are/)).toBeInTheDocument();
    expect(screen.getByText('Phone')).toBeInTheDocument();
    expect(screen.getByText(/Can act as you/)).toBeInTheDocument();
    expect(screen.getByText('Asks you at every sign-in')).toBeInTheDocument();
    expect(screen.getByText('Signed in until')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /^Revoke / })).toHaveLength(2);
  });

  it('revokes an app after asking, and lists what is left', async () => {
    const list = vi
      .spyOn(api, 'listMyConnectedApps')
      .mockResolvedValueOnce([grant({ acts_as_user: true })])
      .mockResolvedValue([]);
    const revoke = vi.spyOn(api, 'revokeMyConnectedApp').mockResolvedValue(undefined);
    const user = userEvent.setup();

    render(<MyConnectedAppsPage />);
    await user.click(await screen.findByRole('button', { name: 'Revoke Order Desk' }));

    const dialog = await screen.findByText('Revoke Order Desk?');
    expect(screen.getByText(/signed out of your Bambuddy account at once/)).toBeInTheDocument();
    expect(revoke).not.toHaveBeenCalled();
    const modal = dialog.closest('div.fixed') as HTMLElement;
    await user.click(within(modal).getByRole('button', { name: 'Revoke' }));

    await waitFor(() => expect(revoke).toHaveBeenCalledWith(1));
    expect(await screen.findByText("You haven't allowed any apps.")).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(2);
  });

  it('asks nothing of the server while authentication is off', async () => {
    mockUseAuth.authEnabled = false;
    const list = vi.spyOn(api, 'listMyConnectedApps').mockResolvedValue([]);

    render(<MyConnectedAppsPage />);

    expect(await screen.findByText(/need Bambuddy authentication/)).toBeInTheDocument();
    expect(list).not.toHaveBeenCalled();
  });
});

describe('AccountMenu', () => {
  it('leads to the connected apps page', async () => {
    const user = userEvent.setup();
    render(<AccountMenu username="student" onChangePassword={() => {}} />);

    await user.click(screen.getByRole('button', { name: 'Account' }));
    await user.click(screen.getByRole('button', { name: 'Connected apps' }));
    expect(window.location.pathname).toBe('/connected-apps');
  });
});
