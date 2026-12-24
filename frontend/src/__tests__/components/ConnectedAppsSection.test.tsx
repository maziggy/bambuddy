/**
 * Settings → API Keys → Connected apps.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { api, type ConnectedApp } from '../../api/client';

const mockUseAuth = { authEnabled: true, hasPermission: () => true };
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { ConnectedAppsSection } from '../../components/ConnectedAppsSection';

function app(overrides: Partial<ConnectedApp> = {}): ConnectedApp {
  return {
    id: 1,
    name: 'Order Desk',
    client_id: 'bba_123',
    redirect_uri: 'http://orders.local:8090/auth/callback',
    enabled: true,
    client_type: 'confidential',
    can_act_as_user: false,
    builtin: false,
    created_at: '2026-09-26T10:00:00Z',
    last_used_at: null,
    ...overrides,
  };
}

beforeEach(() => {
  mockUseAuth.authEnabled = true;
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('ConnectedAppsSection', () => {
  it('lists registered apps by client ID, never with a secret', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([app()]);

    render(<ConnectedAppsSection />);

    expect(await screen.findByText('Order Desk')).toBeInTheDocument();
    expect(screen.getByText('bba_123')).toBeInTheDocument();
    expect(screen.queryByText(/bbs_/)).not.toBeInTheDocument();
  });

  it('shows the secret once after adding an app', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([]);
    const create = vi
      .spyOn(api, 'createConnectedApp')
      .mockResolvedValue(app({ client_secret: 'bbs_only_once' }));

    render(<ConnectedAppsSection />);
    await screen.findByText('No connected apps yet.');

    await userEvent.type(screen.getByLabelText('App name'), 'Order Desk');
    await userEvent.type(screen.getByLabelText('Callback URL'), 'http://orders.local:8090/auth/callback');
    await userEvent.click(screen.getByRole('button', { name: 'Add app' }));

    expect(create).toHaveBeenCalledWith({
      name: 'Order Desk',
      redirect_uri: 'http://orders.local:8090/auth/callback',
      client_type: 'confidential',
      can_act_as_user: false,
    });
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('bbs_only_once')).toBeInTheDocument();

    await userEvent.click(within(dialog).getByRole('button', { name: "I've saved it" }));
    await waitFor(() => expect(screen.queryByText('bbs_only_once')).not.toBeInTheDocument());
  });

  it('asks before replacing the secret', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([app()]);
    const rotate = vi.spyOn(api, 'rotateConnectedAppSecret').mockResolvedValue(app({ client_secret: 'bbs_new' }));

    render(<ConnectedAppsSection />);
    await userEvent.click(await screen.findByRole('button', { name: 'New secret' }));
    expect(rotate).not.toHaveBeenCalled();

    const confirm = screen.getByRole('dialog');
    await userEvent.click(within(confirm).getByRole('button', { name: 'New secret' }));
    expect(rotate).toHaveBeenCalledWith(1);
    expect(await screen.findByText('bbs_new')).toBeInTheDocument();
  });

  it('registers a server app that may act as the user', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([]);
    const create = vi
      .spyOn(api, 'createConnectedApp')
      .mockResolvedValue(app({ can_act_as_user: true, client_secret: 'bbs_x' }));

    render(<ConnectedAppsSection />);
    await screen.findByText('No connected apps yet.');

    await userEvent.type(screen.getByLabelText('App name'), 'Assistant');
    await userEvent.type(screen.getByLabelText('Callback URL'), 'https://mcp.example/callback');
    expect(screen.queryByText(/acting as an admin/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('checkbox', { name: 'May act as the user' }));
    expect(screen.getByText(/asks everyone for permission again/)).toBeInTheDocument();
    expect(screen.getByText(/acting as an admin can do admin tasks too/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Add app' }));

    expect(create).toHaveBeenCalledWith({
      name: 'Assistant',
      redirect_uri: 'https://mcp.example/callback',
      client_type: 'confidential',
      can_act_as_user: true,
    });
  });

  it('registers a mobile app without a secret to show', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([]);
    const create = vi
      .spyOn(api, 'createConnectedApp')
      .mockResolvedValue(
        app({ client_type: 'native', redirect_uri: 'myapp://oauth', client_secret: null }),
      );

    render(<ConnectedAppsSection />);
    await screen.findByText('No connected apps yet.');

    await userEvent.selectOptions(screen.getByLabelText('Type'), 'native');
    // Native apps always act as the user: there is nothing to choose.
    expect(screen.queryByRole('checkbox', { name: 'May act as the user' })).not.toBeInTheDocument();
    expect(screen.getByText(/uses its own scheme/)).toBeInTheDocument();
    expect(screen.getByText(/acting as an admin can do admin tasks too/)).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText('App name'), 'My phone app');
    await userEvent.type(screen.getByLabelText('Callback URL'), 'myapp://oauth');
    await userEvent.click(screen.getByRole('button', { name: 'Add app' }));

    expect(create).toHaveBeenCalledWith({
      name: 'My phone app',
      redirect_uri: 'myapp://oauth',
      client_type: 'native',
      can_act_as_user: false,
    });
    await waitFor(() => expect(create).toHaveBeenCalled());
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('turns acting as the user on and off for a server app', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([app()]);
    const update = vi.spyOn(api, 'updateConnectedApp').mockResolvedValue(app({ can_act_as_user: true }));

    render(<ConnectedAppsSection />);
    await userEvent.click(await screen.findByRole('checkbox', { name: 'May act as the user: Order Desk' }));

    expect(update).toHaveBeenCalledWith(1, { can_act_as_user: true });
  });

  it('offers no secret or delete where there is none to have', async () => {
    vi.spyOn(api, 'listConnectedApps').mockResolvedValue([
      app({
        id: 2,
        name: 'Bambuddy mobile app',
        client_id: 'bambuddy-mobile',
        redirect_uri: 'bambuddy://oauth',
        client_type: 'native',
        builtin: true,
        enabled: false,
      }),
    ]);

    render(<ConnectedAppsSection />);
    const row = (await screen.findByText('Bambuddy mobile app')).closest('tr')!;

    expect(within(row).getByText('Built in')).toBeInTheDocument();
    expect(within(row).getByText('Mobile or desktop')).toBeInTheDocument();
    expect(within(row).getByText('Always')).toBeInTheDocument();
    expect(within(row).getByRole('button', { name: 'Enable' })).toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: 'New secret' })).not.toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument();
  });

  it('explains that authentication has to be on first', async () => {
    mockUseAuth.authEnabled = false;
    const list = vi.spyOn(api, 'listConnectedApps');

    render(<ConnectedAppsSection />);

    expect(screen.getByText(/need Bambuddy authentication/)).toBeInTheDocument();
    expect(list).not.toHaveBeenCalled();
  });
});
