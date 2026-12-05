/**
 * Smart plug controls follow the caller's permissions (#3855).
 *
 * The server refuses /control without smart_plugs:control, PATCH without
 * smart_plugs:update, DELETE without smart_plugs:delete and POST without
 * smart_plugs:create. The Settings card, the Settings page buttons and the
 * switch bar offered them all the same; they are now disabled, with a tooltip
 * saying why, and send nothing.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { api } from '../../api/client';
import type { SmartPlug, SmartPlugStatus } from '../../api/client';

const permissions = { denied: new Set<string>() };

const mockUseAuth = {
  user: { id: 1, username: 'friend', permissions: [] as string[] },
  authEnabled: true,
  loading: false,
  isAdmin: false,
  login: vi.fn(),
  loginWithToken: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
  hasPermission: vi.fn((permission: string) => !permissions.denied.has(permission)),
  hasAnyPermission: vi.fn(() => true),
  canModify: vi.fn(() => true),
};

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { render } from '../utils';
import { SmartPlugCard } from '../../components/SmartPlugCard';
import { SwitchbarPopover } from '../../components/SwitchbarPopover';
import { SettingsPage } from '../../pages/SettingsPage';

const NO_CONTROL = 'You do not have permission to control smart plugs';
const NO_UPDATE = 'You do not have permission to change smart plugs';
const NO_DELETE = 'You do not have permission to delete smart plugs';

function makePlug(overrides: Partial<SmartPlug> = {}): SmartPlug {
  return {
    id: 42,
    name: 'Friend Plug',
    plug_type: 'tasmota',
    ip_address: '192.0.2.10',
    printer_id: null,
    enabled: true,
    auto_on: false,
    auto_off: false,
    off_delay_mode: 'time',
    off_delay_minutes: 5,
    off_temp_threshold: 70,
    off_temp_source: 'nozzle',
    show_in_switchbar: true,
    ...overrides,
  } as unknown as SmartPlug;
}

let control: ReturnType<typeof vi.spyOn>;
let update: ReturnType<typeof vi.spyOn>;
let remove: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  permissions.denied = new Set();
  vi.spyOn(api, 'getSmartPlugStatus').mockResolvedValue({
    state: 'ON',
    reachable: true,
    device_name: null,
    energy: null,
  } as unknown as SmartPlugStatus);
  vi.spyOn(api, 'getPrinters').mockResolvedValue([]);
  vi.spyOn(api, 'getSmartPlugs').mockResolvedValue([makePlug()]);
  control = vi.spyOn(api, 'controlSmartPlug').mockResolvedValue({ success: true } as never);
  update = vi.spyOn(api, 'updateSmartPlug').mockResolvedValue(makePlug() as never);
  remove = vi.spyOn(api, 'deleteSmartPlug').mockResolvedValue({} as never);
});

afterEach(() => {
  vi.restoreAllMocks();
});

const renderCard = async () => {
  render(<SmartPlugCard plug={makePlug()} onEdit={vi.fn()} />);
  // The plug's status has to arrive, or On / Off are disabled for that alone.
  await waitFor(() => expect(api.getSmartPlugStatus).toHaveBeenCalled());
  await screen.findByText('Friend Plug');
};

describe('SmartPlugCard permissions (#3855)', () => {
  it('offers everything to a user with every permission', async () => {
    const user = userEvent.setup();
    await renderCard();

    await waitFor(() => expect(screen.getByRole('button', { name: 'Off' })).toBeEnabled());
    await user.click(screen.getByText('Automation Settings'));
    expect(screen.queryByTestId('smart-plug-no-update')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /edit/i })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Delete Smart Plug' })).toBeEnabled();
  });

  it('disables On / Off without smart_plugs:control and sends nothing', async () => {
    permissions.denied = new Set(['smart_plugs:control']);
    const user = userEvent.setup();
    await renderCard();

    const off = await screen.findByRole('button', { name: 'Off' });
    const on = screen.getByRole('button', { name: 'On' });
    for (const button of [on, off]) {
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute('title', NO_CONTROL);
      await user.click(button);
    }
    expect(screen.queryByText('Turn Off Smart Plug')).not.toBeInTheDocument();
    expect(control).not.toHaveBeenCalled();
  });

  it('disables the settings and Edit without smart_plugs:update and saves nothing', async () => {
    permissions.denied = new Set(['smart_plugs:update']);
    const user = userEvent.setup();
    await renderCard();

    await user.click(await screen.findByText('Automation Settings'));
    expect(screen.getByTestId('smart-plug-no-update')).toHaveTextContent(NO_UPDATE);
    const toggles = screen.getAllByRole('checkbox');
    expect(toggles.length).toBeGreaterThan(0);
    for (const toggle of toggles) {
      expect(toggle).toBeDisabled();
      await user.click(toggle);
    }
    const edit = screen.getByRole('button', { name: /edit/i });
    expect(edit).toBeDisabled();
    expect(edit).toHaveAttribute('title', NO_UPDATE);
    // Delete is its own permission and stays available.
    expect(screen.getByRole('button', { name: 'Delete Smart Plug' })).toBeEnabled();
    expect(update).not.toHaveBeenCalled();
  });

  it('disables Delete without smart_plugs:delete', async () => {
    permissions.denied = new Set(['smart_plugs:delete']);
    const user = userEvent.setup();
    await renderCard();

    await user.click(await screen.findByText('Automation Settings'));
    const del = screen.getByRole('button', { name: 'Delete Smart Plug' });
    expect(del).toBeDisabled();
    expect(del).toHaveAttribute('title', NO_DELETE);
    await user.click(del);
    expect(screen.queryByText(/are you sure/i)).not.toBeInTheDocument();
    expect(remove).not.toHaveBeenCalled();
    // Changing it is another permission.
    expect(screen.queryByTestId('smart-plug-no-update')).not.toBeInTheDocument();
  });
});

describe('SwitchbarPopover permissions (#3855)', () => {
  it('disables On / Off without smart_plugs:control and sends nothing', async () => {
    permissions.denied = new Set(['smart_plugs:control']);
    const user = userEvent.setup();
    render(<SwitchbarPopover onClose={() => {}} />);

    const row = (await screen.findByText('Friend Plug')).closest('div.flex.items-center.justify-between') as HTMLElement;
    const buttons = within(row).getAllByTitle(NO_CONTROL);
    expect(buttons).toHaveLength(2);
    for (const button of buttons) {
      expect(button).toBeDisabled();
      await user.click(button);
    }
    expect(control).not.toHaveBeenCalled();
  });

  it('offers On / Off with smart_plugs:control', async () => {
    render(<SwitchbarPopover onClose={() => {}} />);

    const row = (await screen.findByText('Friend Plug')).closest('div.flex.items-center.justify-between') as HTMLElement;
    await waitFor(() => expect(within(row).getByTitle('Turn Off')).toBeEnabled());
    expect(within(row).queryByTitle(NO_CONTROL)).not.toBeInTheDocument();
  });
});

describe('Settings > Smart Plugs buttons (#3855)', () => {
  const openSmartPlugsTab = async (user: ReturnType<typeof userEvent.setup>) => {
    vi.mocked(api.getSmartPlugs).mockResolvedValue([makePlug({ id: 1, name: 'Plug One' }), makePlug({ id: 2, name: 'Plug Two' })]);
    render(<SettingsPage />);
    await user.click((await screen.findAllByText('Smart Plugs'))[0]);
    await screen.findByText('Plug Two');
  };

  it('disables All On / All Off without smart_plugs:control and Add without smart_plugs:create', async () => {
    permissions.denied = new Set(['smart_plugs:control', 'smart_plugs:create']);
    const user = userEvent.setup();
    await openSmartPlugsTab(user);

    for (const name of ['All On', 'All Off']) {
      const button = screen.getByRole('button', { name });
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute('title', NO_CONTROL);
      await user.click(button);
    }
    const add = screen.getByRole('button', { name: 'Add Smart Plug' });
    expect(add).toBeDisabled();
    expect(add).toHaveAttribute('title', 'You do not have permission to add smart plugs');
    await user.click(add);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(control).not.toHaveBeenCalled();
  });

  it('disables the first-plug button of an empty list without smart_plugs:create', async () => {
    permissions.denied = new Set(['smart_plugs:create']);
    vi.mocked(api.getSmartPlugs).mockResolvedValue([]);
    const user = userEvent.setup();
    render(<SettingsPage />);
    await user.click((await screen.findAllByText('Smart Plugs'))[0]);

    const add = await screen.findByRole('button', { name: 'Add Your First Smart Plug' });
    expect(add).toBeDisabled();
    expect(add).toHaveAttribute('title', 'You do not have permission to add smart plugs');
  });

  it('offers them with the permissions', async () => {
    const user = userEvent.setup();
    await openSmartPlugsTab(user);

    expect(screen.getByRole('button', { name: 'All On' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'All Off' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Add Smart Plug' })).toBeEnabled();
  });
});
