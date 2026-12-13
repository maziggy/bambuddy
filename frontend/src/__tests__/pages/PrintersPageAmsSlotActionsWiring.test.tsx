/**
 * AMS slot / unit action wiring on the printer card.
 *
 * - "Re-read RFID" posts the refresh for the hovered slot's (amsId, slotId),
 *   including an AMS-HT (unit id 128+); the external holder offers no re-read.
 * - "Unassign" routes by inventory mode: the built-in inventory deletes the
 *   (printer, ams, tray) assignment, Spoolman mode deletes the Spoolman slot
 *   assignment by spool id. Neither may hit the other's endpoint.
 * - AMS Filament Backup toggle, stop drying, and the AMS friendly-name editor
 *   (save / clear, keyed by the unit's serial).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse, type JsonBodyType } from 'msw';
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

const PRINTER_ID = 5;

const mockPrinter = {
  id: PRINTER_ID,
  name: 'AMS X1C',
  ip_address: '192.0.2.105',
  serial_number: '00M09A350100005',
  access_code: '12345678',
  model: 'X1C',
  enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'hardened_steel',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

// No tray_uuid / tag_uid: a third-party spool, so Unassign is offered.
const baseTray = {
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
};

const amsUnit = (extra: Record<string, unknown> = {}) => ({
  id: 0,
  humidity: 30,
  temp: 25,
  is_ams_ht: false,
  serial_number: 'AMS0SERIAL',
  sw_ver: '1.0.0',
  dry_time: 0,
  dry_status: 0,
  dry_sub_status: 0,
  dry_sf_reason: [],
  module_type: 'ams',
  tray: [0, 1, 2, 3].map((id) => ({ id, ...baseTray })),
  ...extra,
});

const htUnit = {
  id: 128,
  humidity: 20,
  temp: 30,
  is_ams_ht: true,
  serial_number: 'HT128SERIAL',
  sw_ver: '1.0.0',
  dry_time: 0,
  dry_status: 0,
  dry_sub_status: 0,
  dry_sf_reason: [],
  module_type: 'n3s',
  tray: [{ id: 0, ...baseTray, tray_type: 'PETG' }],
};

const statusWith = (ams: unknown[], extra: Record<string, unknown> = {}) => ({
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
  vt_tray: [],
  ams,
  ...extra,
});

const inventorySpool = {
  id: 77,
  material: 'PLA',
  subtype: 'Basic',
  brand: 'Generic',
  color_name: 'Red',
  rgba: 'FF0000FF',
  label_weight: 1000,
  weight_used: 200,
};

type Sent = { method: string; path: string; search: string; body: unknown };

interface SetupOptions {
  status: JsonBodyType;
  spoolman?: boolean;
  amsLabels?: Record<number, string>;
  /** Spoolman enabled but not answering. */
  spoolmanDown?: boolean;
  /** A built-in row kept from built-in mode (#2812), served in Spoolman mode too. */
  keptBuiltIn?: boolean;
}

function setup({ status, spoolman = false, amsLabels = {}, spoolmanDown = false, keptBuiltIn = false }: SetupOptions) {
  const sent: Sent[] = [];
  const record =
    (response: JsonBodyType = { success: true, message: 'ok', status: 'ok' }) =>
    async ({ request }: { request: Request }) => {
      const url = new URL(request.url);
      const text = await request.text();
      sent.push({ method: request.method, path: url.pathname, search: url.search, body: text ? JSON.parse(text) : null });
      return HttpResponse.json(response);
    };
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)),
    http.get('/api/v1/printers/:id/ams-labels', () => HttpResponse.json(amsLabels)),
    http.get('/api/v1/spoolman/status', () =>
      HttpResponse.json({ enabled: spoolman, connected: spoolman && !spoolmanDown, url: spoolman ? 'http://spoolman' : null })
    ),
    // Built-in inventory: slot 1 of AMS 0 holds spool 77.
    http.get('/api/v1/inventory/assignments', () =>
      HttpResponse.json(
        spoolman && !keptBuiltIn
          ? []
          : [
              {
                id: 1,
                spool_id: 77,
                printer_id: PRINTER_ID,
                printer_name: 'AMS X1C',
                ams_id: 0,
                tray_id: 1,
                fingerprint_color: null,
                fingerprint_type: null,
                spool: inventorySpool,
                configured: true,
                created_at: '2024-01-01T00:00:00Z',
              },
            ]
      )
    ),
    // Spoolman: slot 1 of AMS 0 holds Spoolman spool 55.
    http.get('/api/v1/spoolman/inventory/slot-assignments/all', () =>
      HttpResponse.json(
        spoolman
          ? [{ printer_id: PRINTER_ID, printer_name: 'AMS X1C', ams_id: 0, tray_id: 1, spoolman_spool_id: 55, ams_label: null }]
          : []
      )
    ),
    http.get('/api/v1/spoolman/inventory/spools', () =>
      HttpResponse.json(spoolman ? [{ ...inventorySpool, id: 55 }] : [])
    ),
    http.post('/api/v1/printers/:id/ams/:amsId/slot/:slotId/refresh', record()),
    http.delete('/api/v1/inventory/assignments/:pid/:aid/:tid', record({ status: 'ok' })),
    http.delete('/api/v1/spoolman/inventory/slot-assignments/:id', record({ ...inventorySpool, id: 55 })),
    http.post('/api/v1/printers/:id/ams-backup', record({ success: true, ams_filament_backup: true })),
    http.post('/api/v1/printers/:id/drying/stop', record({ status: 'ok', ams_id: 0 })),
    http.put('/api/v1/printers/:id/ams-labels/:amsId', record({ ams_id: 0, label: 'x' })),
    http.delete('/api/v1/printers/:id/ams-labels/:amsId', record({ success: true })),
  );
  render(<PrintersPage />);
  return sent;
}

async function slots() {
  await waitFor(() => expect(screen.getAllByTestId('filament-slot').length).toBeGreaterThan(0));
  return screen.getAllByTestId('filament-slot');
}

/** Hover a slot and wait for its portaled card to show the given action. */
async function hover(slot: Element, action: string) {
  fireEvent.mouseEnter(slot);
  return screen.findByRole('button', { name: action });
}

const settle = () => new Promise((r) => setTimeout(r, 50));

describe('AMS slot: Re-read RFID', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  it('posts refresh for the hovered regular-AMS slot (ams 0, slot 2)', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]) });

    await user.click(await hover((await slots())[2], 'Re-read RFID'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'POST', path: `/api/v1/printers/${PRINTER_ID}/ams/0/slot/2/refresh`, search: '', body: null },
      ])
    );
  });

  it('posts refresh for an AMS-HT with its unit id 128', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([htUnit]) });

    await user.click(await hover((await slots())[0], 'Re-read RFID'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'POST', path: `/api/v1/printers/${PRINTER_ID}/ams/128/slot/0/refresh`, search: '', body: null },
      ])
    );
  });

  it('the external spool holder offers no RFID re-read', async () => {
    setup({
      status: statusWith([], { vt_tray: [{ id: 254, ...baseTray, tray_color: 'FFFFFFFF' }] }),
    });
    const [ext] = await slots();
    // Load is the external slot's first action; wait for it, then check.
    await hover(ext, 'Load');
    expect(screen.queryByRole('button', { name: 'Re-read RFID' })).toBeNull();
  });

  it('without printers:ams_rfid the re-read is disabled and sends nothing', async () => {
    permissions.denied = new Set(['printers:ams_rfid']);
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]) });

    const button = await hover((await slots())[0], 'Re-read RFID');
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute('title', 'You do not have permission to re-read AMS RFID');
    await user.click(button);
    await settle();
    expect(sent).toEqual([]);
  });

  it('is disabled while the printer is RUNNING', async () => {
    const sent = setup({ status: statusWith([amsUnit()], { state: 'RUNNING' }) });
    const button = await hover((await slots())[0], 'Re-read RFID');
    expect(button).toBeDisabled();
    await settle();
    expect(sent).toEqual([]);
  });
});

describe('AMS slot: Unassign routes by inventory mode', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  it('built-in inventory: DELETE /inventory/assignments/{printer}/{ams}/{tray}', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]) });

    await user.click(await hover((await slots())[1], 'Unassign'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: `/api/v1/inventory/assignments/${PRINTER_ID}/0/1`, search: '', body: null },
      ])
    );
  });

  it('Spoolman mode: DELETE /spoolman/inventory/slot-assignments/{spoolmanSpoolId}', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]), spoolman: true });

    await user.click(await hover((await slots())[1], 'Unassign'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: '/api/v1/spoolman/inventory/slot-assignments/55', search: '', body: null },
      ])
    );
  });

  it('Spoolman mode with Spoolman down: the built-in table is offered neither way (#3430)', async () => {
    // Before, the card fell back to the built-in table whenever Spoolman was
    // not connected: it offered to unassign a row of the other mode, and to
    // assign, which wrote one.
    setup({ status: statusWith([amsUnit()]), spoolman: true, spoolmanDown: true, keptBuiltIn: true });
    for (const slot of [1, 2]) {
      await hover((await slots())[slot], 'Re-read RFID');
      await settle();
      expect(screen.queryByRole('button', { name: 'Unassign' })).toBeNull();
      expect(screen.queryByRole('button', { name: /Assign Spool/ })).toBeNull();
      fireEvent.mouseLeave((await slots())[slot]);
    }
  });

  it('Spoolman down: no built-in Assign on an AMS-HT slot either (#3430)', async () => {
    setup({ status: statusWith([htUnit]), spoolman: true, spoolmanDown: true });
    const [ht] = await slots();
    await hover(ht, 'Re-read RFID');
    await settle();
    expect(screen.queryByRole('button', { name: /Assign Spool/ })).toBeNull();
  });

  it('Spoolman down: no built-in Assign on the external slot either (#3430)', async () => {
    setup({
      status: statusWith([], { vt_tray: [{ id: 254, ...baseTray, tray_color: 'FFFFFFFF' }] }),
      spoolman: true,
      spoolmanDown: true,
    });
    const [ext] = await slots();
    await hover(ext, 'Load');
    await settle();
    expect(screen.queryByRole('button', { name: /Assign Spool/ })).toBeNull();
  });

  it('built-in mode offers Assign on the external slot', async () => {
    setup({ status: statusWith([], { vt_tray: [{ id: 254, ...baseTray, tray_color: 'FFFFFFFF' }] }) });
    const [ext] = await slots();
    expect(await hover(ext, 'Assign Spool')).toBeInTheDocument();
  });

  it('built-in mode still offers Assign on an empty slot', async () => {
    setup({ status: statusWith([amsUnit()]) });
    expect(await hover((await slots())[2], 'Assign Spool')).toBeEnabled();
  });

  it('an unassigned slot offers no Unassign', async () => {
    setup({ status: statusWith([amsUnit()]) });
    await hover((await slots())[2], 'Re-read RFID');
    expect(screen.queryByRole('button', { name: 'Unassign' })).toBeNull();
  });
});

describe('AMS unit: backup, drying, friendly name', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  it('AMS Filament Backup toggle POSTs ams-backup?enabled=true when off', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()], { ams_filament_backup: false }) });

    await user.click(await screen.findByTitle('AMS Filament Backup is OFF. Click to enable.'));
    await user.click(await screen.findByRole('switch'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'POST', path: `/api/v1/printers/${PRINTER_ID}/ams-backup`, search: '?enabled=true', body: null },
      ])
    );
  });

  it('AMS Filament Backup toggle POSTs enabled=false when on', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()], { ams_filament_backup: true }) });

    await user.click(await screen.findByTitle('AMS Filament Backup is ON. Click to disable.'));
    await user.click(await screen.findByRole('switch'));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].search).toBe('?enabled=false');
  });

  it('AMS Filament Backup switch is disabled without printers:control', async () => {
    permissions.denied = new Set(['printers:control']);
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()], { ams_filament_backup: false }) });

    await user.click(await screen.findByTitle('AMS Filament Backup is OFF. Click to enable.'));
    const toggle = await screen.findByRole('switch');
    expect(toggle).toBeDisabled();
    await user.click(toggle);
    await settle();
    expect(sent).toEqual([]);
  });

  it('Stop Drying on a drying AMS 2 Pro POSTs drying/stop with its ams id', async () => {
    const user = userEvent.setup();
    const sent = setup({
      status: statusWith([amsUnit({ id: 1, module_type: 'n3f', dry_time: 120, serial_number: 'N3F1' })], {
        supports_drying: true,
      }),
    });

    const [stop] = await screen.findAllByTitle('Stop Drying');
    await user.click(stop);
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'POST', path: `/api/v1/printers/${PRINTER_ID}/drying/stop`, search: '?ams_id=1', body: null },
      ])
    );
  });

  async function openNameCard() {
    // The unit label ("AMS-A" style, or the saved friendly name) is the hover trigger.
    const label = await screen.findByText(/^(AMS[- ]?A|Left box)$/);
    fireEvent.mouseEnter(label.parentElement!);
    return (await screen.findByText('AMS0SERIAL')).closest('div.w-52') as HTMLElement;
  }

  it('saving a friendly name PUTs the trimmed label with the unit serial', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]) });

    const card = await openNameCard();
    await user.type(within(card).getByPlaceholderText('e.g. AMS Friendly Name'), '  Left box  ');
    await user.click(within(card).getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(sent).toEqual([
        {
          method: 'PUT',
          path: `/api/v1/printers/${PRINTER_ID}/ams-labels/0`,
          search: '',
          body: { label: 'Left box', ams_serial: 'AMS0SERIAL' },
        },
      ])
    );
  });

  it('Clear DELETEs the label for that unit serial', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]), amsLabels: { 0: 'Left box' } });

    const card = await openNameCard();
    await user.click(within(card).getByRole('button', { name: 'Clear' }));

    await waitFor(() =>
      expect(sent).toEqual([
        {
          method: 'DELETE',
          path: `/api/v1/printers/${PRINTER_ID}/ams-labels/0`,
          search: '?ams_serial=AMS0SERIAL',
          body: null,
        },
      ])
    );
  });

  it('saving an emptied name DELETEs instead of saving a blank label', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: statusWith([amsUnit()]), amsLabels: { 0: 'Left box' } });

    const card = await openNameCard();
    const input = within(card).getByPlaceholderText('e.g. AMS Friendly Name');
    await user.clear(input);
    await user.type(input, '   ');
    await user.click(within(card).getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ method: 'DELETE', search: '?ams_serial=AMS0SERIAL' });
  });

  it('without printers:update the name field is read-only and has no Save', async () => {
    permissions.denied = new Set(['printers:update']);
    const sent = setup({ status: statusWith([amsUnit()]) });

    const card = await openNameCard();
    expect(within(card).getByRole('textbox')).toBeDisabled();
    expect(within(card).queryByRole('button', { name: 'Save' })).toBeNull();
    await settle();
    expect(sent).toEqual([]);
  });
});

describe('AMS slot: Configure dialog', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  // The dialog refuses a slot reset while a print is loaded; it gets the card's state.
  it.each([
    ['RUNNING', true],
    ['IDLE', false],
  ])('while the printer is %s, Reset Slot disabled: %s', async (state, disabled) => {
    const user = userEvent.setup();
    setup({ status: statusWith([amsUnit()], { state }) });

    await user.click(await hover((await slots())[2], 'Configure'));

    const reset = await screen.findByRole('button', { name: /Reset Slot/ });
    if (disabled) expect(reset).toBeDisabled();
    else expect(reset).toBeEnabled();
  });
});

describe('A spool on a slot the printer reports loaded but blank (#3434)', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  // Slot 1 is loaded (presence bit) but blank: a spool swapped in mid-print,
  // which the printer takes no configuration for until the print is over.
  const blank = { ...baseTray, tray_type: '', tray_color: '', tray_sub_brands: '', tray_info_idx: '', state: 9, exists: true };
  async function emptySlots() {
    await waitFor(() => expect(screen.getAllByTestId('empty-slot').length).toBeGreaterThan(0));
    return screen.getAllByTestId('empty-slot');
  }
  const withBlankSlots = (slot2: Record<string, unknown> = blank) =>
    statusWith([amsUnit({ tray: [{ id: 0, ...baseTray }, { id: 1, ...blank }, { id: 2, ...slot2 }, { id: 3, ...baseTray }] })]);

  it('built-in: the card shows the assigned spool in its colour, and unassigns it', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: withBlankSlots() });
    const slot = (await emptySlots())[0];

    expect(slot.querySelector('[data-pending-config="true"]')).not.toBeNull();
    expect(slot.textContent).toContain('PLA');

    await user.click(await hover(slot, 'Unassign'));
    expect(screen.queryByText('Generic PLA Basic (Red)')).toBeNull(); // the card closed on click
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: `/api/v1/inventory/assignments/${PRINTER_ID}/0/1`, search: '', body: null },
      ])
    );
  });

  it('names the spool and says the printer has not taken it yet', async () => {
    setup({ status: withBlankSlots() });
    await hover((await emptySlots())[0], 'Unassign');
    expect(screen.getByText('Generic PLA Basic (Red)')).toBeInTheDocument();
    expect(screen.getByText(/not configured on the printer yet/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Assign Spool/ })).toBeNull();
  });

  it('Spoolman mode: the Spoolman spool, unassigned by its id', async () => {
    const user = userEvent.setup();
    const sent = setup({ status: withBlankSlots(), spoolman: true });
    const slot = (await emptySlots())[0];
    await user.click(await hover(slot, 'Unassign'));
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: '/api/v1/spoolman/inventory/slot-assignments/55', search: '', body: null },
      ])
    );
  });

  it('a blank slot without an assignment still says no filament is assigned', async () => {
    setup({ status: withBlankSlots() });
    const slot = (await emptySlots())[1];
    expect(slot.querySelector('[data-pending-config="true"]')).toBeNull();
    await hover(slot, 'Assign Spool');
    expect(screen.getByText('No filament assigned')).toBeInTheDocument();
  });

  it('a dryer slot the printer reports empty shows its spool as not loaded, and unassigns it (#3892)', async () => {
    // AMS 2 Pro: its dryer heats every slot. A spool put in without feeding the
    // filament is dried as the slot's, so the card shows it and can unassign it.
    const user = userEvent.setup();
    const sent = setup({
      status: statusWith([
        amsUnit({ module_type: 'n3f', tray: [{ id: 0, ...baseTray }, { id: 1, ...blank, exists: false }, { id: 2, ...baseTray }, { id: 3, ...baseTray }] }),
      ]),
    });
    const slot = (await emptySlots())[0];
    expect(slot.querySelector('[data-pending-config="true"]')).not.toBeNull();
    expect(slot.textContent).toContain('PLA');

    const unassign = await hover(slot, 'Unassign');
    expect(screen.getByText('Generic PLA Basic (Red)')).toBeInTheDocument();
    expect(screen.getByText(/^Not loaded: the printer reports this slot empty/)).toBeInTheDocument();
    expect(screen.queryByText(/not configured on the printer yet/)).toBeNull();
    await user.click(unassign);
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: `/api/v1/inventory/assignments/${PRINTER_ID}/0/1`, search: '', body: null },
      ])
    );
  });

  it("Spoolman mode: a dryer slot the printer reports empty shows its Spoolman spool, as the drying plan has it", async () => {
    // Spoolman keeps a blank slot's row while the presence bit says a spool is
    // there, and the drying plan counts it; the card shows it and unassigns it by its id.
    const user = userEvent.setup();
    const sent = setup({
      status: statusWith([
        amsUnit({ module_type: 'n3f', tray: [{ id: 0, ...baseTray }, { id: 1, ...blank, exists: false }, { id: 2, ...baseTray }, { id: 3, ...baseTray }] }),
      ]),
      spoolman: true,
    });
    const slot = (await emptySlots())[0];
    await waitFor(() => expect(slot.querySelector('[data-pending-config="true"]')).not.toBeNull());
    await user.click(await hover(slot, 'Unassign'));
    expect(screen.queryByText(/^Not loaded: the printer reports this slot empty/)).toBeNull(); // the card closed on click
    await waitFor(() =>
      expect(sent).toEqual([
        { method: 'DELETE', path: '/api/v1/spoolman/inventory/slot-assignments/55', search: '', body: null },
      ])
    );
  });

  it('Spoolman mode with Spoolman down: a dryer slot the printer reports empty shows no built-in spool', async () => {
    setup({
      status: statusWith([
        amsUnit({ module_type: 'n3f', tray: [{ id: 0, ...baseTray }, { id: 1, ...blank, exists: false }, { id: 2, ...baseTray }, { id: 3, ...baseTray }] }),
      ]),
      spoolman: true,
      spoolmanDown: true,
      keptBuiltIn: true,
    });
    const slot = (await emptySlots())[0];
    await settle();
    expect(slot.querySelector('[data-pending-config="true"]')).toBeNull();
  });

  it('a slot the printer reports empty shows no spool, assignment or not', async () => {
    // The row is on slot 1; reported physically empty there, nothing is in it.
    setup({
      status: statusWith([amsUnit({ tray: [{ id: 0, ...baseTray }, { id: 1, ...blank, exists: false }, { id: 2, ...baseTray }, { id: 3, ...baseTray }] })]),
    });
    const slot = (await emptySlots())[0];
    expect(slot.querySelector('[data-pending-config="true"]')).toBeNull();
  });
});
