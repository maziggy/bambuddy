/**
 * Name and link per external spool input on the printer card (#3874).
 *
 * - No setting: the card looks as before ("External" header, no extra line, no link item).
 * - One input with a name: the name replaces the "External" header.
 * - Several inputs: the header names them ("External · Ext-R: Dryer"), the tiles
 *   keep their height and carry the name as their tooltip.
 * - A link adds "Open <name>" to the slot's popover, in a new tab with
 *   rel="noopener noreferrer"; Load / Unload stay. Anything but http(s) is
 *   dropped at render, whatever the API returned.
 * - The edit button needs printers:update; saving PUTs the input's name and link.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const permissions = { denied: new Set<string>() };

const mockUseAuth = {
  user: { id: 1, username: 'operator', permissions: [] as string[] },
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
import { PrintersPage } from '../../pages/PrintersPage';

const PRINTER_ID = 7;

const mockPrinter = {
  id: PRINTER_ID,
  name: 'A1 Mini',
  ip_address: '192.0.2.107',
  serial_number: '0300AA000000007',
  access_code: '12345678',
  model: 'A1 Mini',
  enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const extTray = (id: number) => ({
  id,
  tray_color: 'FF0000FF',
  tray_type: 'PLA',
  tray_sub_brands: 'PLA Basic',
  tray_id_name: '',
  tray_info_idx: 'GFL99',
  remain: 80,
  k: 0.02,
  cali_idx: null,
  tag_uid: null,
  tray_uuid: null,
  nozzle_temp_min: 190,
  nozzle_temp_max: 230,
  drying_temp: null,
  drying_time: null,
  state: 11,
});

const status = (vtTray: unknown[], extra: Record<string, unknown> = {}) => ({
  connected: true,
  state: 'IDLE',
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: { nozzle: 25, bed: 25, chamber: 25 },
  remaining_time: 0,
  filename: null,
  wifi_signal: -50,
  speed_level: 2,
  vt_tray: vtTray,
  ams: [],
  ...extra,
});

// Single-nozzle printers report their one input as 254 (bambu_mqtt remaps a lone 255).
const singleExternal = status([extTray(254)]);
const dualExternal = status([extTray(254), extTray(255)], {
  temperatures: { nozzle: 25, nozzle_2: 25, bed: 25, chamber: 25 },
});
// An H3C: AMS 3H (unit 32) and nine per-hotend inputs 247-255; 250 (Ext-6) and 255 (Ext-1) loaded.
const rackStatus = (loaded: number[]) => status(
  Array.from({ length: 9 }, (_, k) => (loaded.includes(247 + k) ? extTray(247 + k) : { ...extTray(247 + k), tray_type: '', remain: -1 })),
  {
    ams: [{
      id: 32, ams_type: 6, module_type: 'n10a', humidity: 30, temp: 25, is_ams_ht: false, serial_number: 'H3C-AMS',
      tray: Array.from({ length: 9 }, (_, k) => ({ ...extTray(k), id: k })),
    }],
  },
);
const rackExternal = status(
  Array.from({ length: 9 }, (_, k) => (247 + k === 250 || 247 + k === 255 ? extTray(247 + k) : { ...extTray(247 + k), tray_type: '', remain: -1 })),
  {
    ams: [{
      id: 32, ams_type: 6, module_type: 'n10a', humidity: 30, temp: 25, is_ams_ht: false, serial_number: 'H3C-AMS',
      tray: Array.from({ length: 9 }, (_, k) => ({ ...extTray(k), id: k })),
    }],
  },
);

type Sent = { method: string; path: string; body: unknown };

function setup(
  printerStatus: unknown,
  externalSlots: Record<number, { name: string | null; link: string | null }> = {},
  { failTrayId }: { failTrayId?: number } = {},
) {
  const sent: Sent[] = [];
  let current = externalSlots;
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(printerStatus)),
    http.get('/api/v1/printers/:id/external-slots', () => HttpResponse.json(current)),
    http.put('/api/v1/printers/:id/external-slots/:trayId', async ({ request, params }) => {
      const body = (await request.json()) as { name: string | null; link: string | null };
      sent.push({ method: 'PUT', path: new URL(request.url).pathname, body });
      if (Number(params.trayId) === failTrayId) {
        return HttpResponse.json({ detail: [{ msg: 'Value error, Link must name a host' }] }, { status: 422 });
      }
      current = { ...current, [Number(params.trayId)]: body };
      return HttpResponse.json(body);
    }),
  );
  render(<PrintersPage />);
  return sent;
}

async function externalSlots() {
  await waitFor(() => expect(screen.getAllByTestId('filament-slot').length).toBeGreaterThan(0));
  return screen.getAllByTestId('filament-slot');
}

/** Hover a slot and wait for its popover (Load is always the external slot's action). */
async function openPopover(slot: Element) {
  fireEvent.mouseEnter(slot);
  await screen.findByRole('button', { name: 'Load' });
}

beforeEach(() => {
  permissions.denied = new Set();
});

describe('external slot name (#3874)', () => {
  it('keeps the current labels when nothing is set', async () => {
    setup(singleExternal);
    const [slot] = await externalSlots();
    expect(screen.getByTestId('external-header')).toHaveTextContent('External');
    expect(screen.queryByTestId('external-slot-name')).toBeNull();

    await openPopover(slot);
    expect(screen.queryByTestId('external-slot-open-link')).toBeNull();
  });

  it('replaces the External header with the name of the only input', async () => {
    setup(singleExternal, { 254: { name: 'ASR 5th Wheel', link: null } });
    await externalSlots();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent(/^ASR 5th Wheel$/));
    expect(screen.getByTestId('external-header')).toHaveAttribute('title', 'External · ASR 5th Wheel');
    // One input: the header carries the name, no per-slot line.
    expect(screen.queryByTestId('external-slot-name')).toBeNull();
  });

  it('several inputs: the header names them by their labels; the tiles get no extra line', async () => {
    setup(dualExternal, { 255: { name: 'Dryer', link: null } });
    const tiles = await externalSlots();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('External · Ext-R: Dryer'));
    // The name is the named tile's tooltip; nothing is added inside the tiles.
    expect(tiles[1].contains(screen.getByTitle('Dryer'))).toBe(true);
    expect(within(tiles[0] as HTMLElement).queryByTitle('Dryer')).toBeNull();
    expect(screen.queryByTestId('external-slot-name')).toBeNull();
  });

  it('a rack printer (H3C): the header names its inputs by Ext-n, and the link is offered', async () => {
    setup(rackExternal, { 250: { name: 'Dryer', link: 'http://dryer.local/' } });
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('External · Ext-6: Dryer'));
    const named = screen.getByTitle('Dryer');
    // No Load / Unload on a rack input; the link is the popover's only action.
    fireEvent.mouseEnter(named.closest('[data-testid="filament-slot"]') ?? named);
    expect(await screen.findByRole('link', { name: 'Open Dryer' })).toHaveAttribute('href', 'http://dryer.local/');
    expect(screen.queryByRole('button', { name: 'Load' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Unload' })).toBeNull();
  });

  it('a rack printer showing one tile: the header is that input\'s name, its title says which input', async () => {
    // Only 249 (Ext-7) is loaded, so the column is one tile wide.
    setup(rackStatus([249]), { 249: { name: 'TPU Dryer', link: null } });
    await waitFor(() => expect(screen.getAllByTestId('filament-slot').length).toBeGreaterThan(0));
    const header = screen.getByTestId('external-header');
    await waitFor(() => expect(header).toHaveTextContent(/^TPU Dryer$/));
    expect(header).toHaveAttribute('title', 'External · Ext-7: TPU Dryer');
  });

  it('names the only input in the runout guidance', async () => {
    const user = userEvent.setup();
    setup(
      status([extTray(254)], {
        state: 'PAUSE',
        expected_tray: 254,
        previous_tray: null,
        hms_errors: [{ attr: 0x0700, code: '0x8011', severity: 2, description: 'AMS filament ran out.' }],
      }),
      { 254: { name: 'ASR 5th Wheel', link: null } },
    );
    await externalSlots();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('ASR 5th Wheel'));
    await user.click(screen.getByTitle(/HMS/i));
    expect(await screen.findByText(/waiting for compatible filament in ASR 5th Wheel/)).toBeInTheDocument();
  });
});

describe('external slot link (#3874)', () => {
  it('adds "Open <name>" to the popover, in a new tab without opener', async () => {
    setup(singleExternal, { 254: { name: 'ASR 5th Wheel', link: 'http://asr-1.local/app' } });
    const [slot] = await externalSlots();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('ASR 5th Wheel'));
    await openPopover(slot);

    const link = await screen.findByRole('link', { name: 'Open ASR 5th Wheel' });
    expect(link).toHaveAttribute('href', 'http://asr-1.local/app');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    // The slot's own actions stay.
    expect(screen.getByRole('button', { name: 'Load' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Unload' })).toBeInTheDocument();
    // The slot itself is not a link.
    expect(slot.closest('a')).toBeNull();
  });

  it('names the link after the default label when the input has no name', async () => {
    setup(dualExternal, { 254: { name: null, link: 'https://feeder.example/' } });
    const [left] = await externalSlots();
    await waitFor(() => expect(screen.getAllByTestId('filament-slot')).toHaveLength(2));
    await openPopover(left);
    expect(await screen.findByRole('link', { name: 'Open Ext-L' })).toHaveAttribute('href', 'https://feeder.example/');
  });

  it.each(['javascript:alert(1)', 'data:text/html,<b>x</b>', 'ftp://feeder.local/', 'feeder.local/app'])(
    'drops %s at render',
    async (unsafe) => {
      setup(singleExternal, { 254: { name: 'Feeder', link: unsafe } });
      const [slot] = await externalSlots();
      await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('Feeder'));
      await openPopover(slot);
      expect(screen.queryByTestId('external-slot-open-link')).toBeNull();
      expect(document.querySelector(`a[href^="${unsafe.split(':')[0]}:"]`)).toBeNull();
    },
  );
});

describe('editing external slots (#3874)', () => {
  it('offers no edit button without printers:update', async () => {
    permissions.denied = new Set(['printers:update']);
    setup(singleExternal, { 254: { name: 'Feeder', link: null } });
    await externalSlots();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('Feeder'));
    expect(screen.queryByTestId('external-slot-settings-edit')).toBeNull();
  });

  it('saves the name and link of the input', async () => {
    const user = userEvent.setup();
    const sent = setup(singleExternal);
    await externalSlots();
    await user.click(await screen.findByTestId('external-slot-settings-edit'));

    const dialog = await screen.findByRole('dialog');
    await user.type(within(dialog).getByLabelText('Name'), 'ASR 5th Wheel');
    await user.type(within(dialog).getByLabelText('Link'), 'http://asr-1.local/app');
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(sent).toEqual([
        {
          method: 'PUT',
          path: `/api/v1/printers/${PRINTER_ID}/external-slots/254`,
          body: { name: 'ASR 5th Wheel', link: 'http://asr-1.local/app' },
        },
      ]),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('ASR 5th Wheel'));
  });

  it('a failure that is not about a link says so without blaming the links', async () => {
    const user = userEvent.setup();
    setup(singleExternal);
    await externalSlots();
    // On top of setup()'s PUT handler: the API refuses for another reason than a link.
    server.use(
      http.put('/api/v1/printers/:id/external-slots/:trayId', () => HttpResponse.json({ detail: 'Forbidden' }, { status: 403 })),
    );
    await user.click(await screen.findByTestId('external-slot-settings-edit'));
    const dialog = await screen.findByRole('dialog');
    await user.type(within(dialog).getByLabelText('Name'), 'Feeder');
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Could not save. Try again.');
  });

  it('after a failure part-way, says so in words and shows what was saved', async () => {
    const user = userEvent.setup();
    const sent = setup(dualExternal, {}, { failTrayId: 255 });
    await externalSlots();
    await user.click(await screen.findByTestId('external-slot-settings-edit'));

    const dialog = await screen.findByRole('dialog');
    const [leftName, rightName] = within(dialog).getAllByLabelText('Name');
    await user.type(leftName, 'Feeder');
    await user.type(rightName, 'Dryer');
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Could not save. Check the links and try again.');
    expect(within(dialog).queryByText(/Value error/)).toBeNull();
    expect(sent.map((r) => r.path)).toEqual([
      `/api/v1/printers/${PRINTER_ID}/external-slots/254`,
      `/api/v1/printers/${PRINTER_ID}/external-slots/255`,
    ]);
    // The dialog stays open; the card already shows the input that was saved.
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('external-header')).toHaveTextContent('External · Ext-L: Feeder'));
  });

  it('will not save a link that is not http(s)', async () => {
    const user = userEvent.setup();
    const sent = setup(singleExternal);
    await externalSlots();
    await user.click(await screen.findByTestId('external-slot-settings-edit'));

    const dialog = await screen.findByRole('dialog');
    await user.type(within(dialog).getByLabelText('Link'), 'javascript:alert(1)');
    expect(within(dialog).getByText('Use an address starting with http:// or https://.')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(sent).toEqual([]);
  });
});
