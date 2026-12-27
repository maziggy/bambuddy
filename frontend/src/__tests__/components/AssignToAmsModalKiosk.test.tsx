/**
 * The kiosk's "Assign to AMS" screen (#4098): printer buttons, printers that
 * are off, pending slots and moving a spool. Everything runs for the built-in
 * inventory and for Spoolman.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, renderHook, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query';
import { render } from '../utils';

vi.mock('../../api/client', () => ({
  api: {
    getPrinterStatus: vi.fn(),
    getPrinter: vi.fn(),
    getPrinters: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
    getAuthStatus: vi.fn().mockResolvedValue({ auth_enabled: false }),
    getExternalSlots: vi.fn().mockResolvedValue({}),
    getAssignments: vi.fn(),
    assignSpool: vi.fn(),
    unassignSpool: vi.fn(),
    getSpoolmanSlotAssignments: vi.fn(),
    getSpoolmanInventorySpools: vi.fn(),
    assignSpoolmanSlot: vi.fn(),
    unassignSpoolmanSlot: vi.fn(),
  },
}));

import { api } from '../../api/client';
import { AssignToAmsModal } from '../../components/spoolbuddy/AssignToAmsModal';
import { __resetColorCatalogForTests, setColorCatalog } from '../../utils/colors';
import { countFreeSlots, useAssignedSlots } from '../../hooks/useSpoolBuddySlots';

const X1C = 1;
const H2C = 2;
const SPOOL = { id: 53, material: 'PLA', subtype: 'Matte', brand: 'Geeetech', color_name: 'Grey', rgba: '8C9099FF', label_weight: 1000, weight_used: 250 };
const OTHER = { ...SPOOL, id: 9, material: 'PETG', subtype: 'HF', brand: 'Bambu Lab', color_name: 'Yellow', rgba: 'F7B500FF' };
const SPOOLS = [SPOOL, OTHER];

const tray = (id: number, type = '') => ({ id, tray_type: type, tray_color: type ? 'FF0000FF' : null, remain: -1, exists: !!type });
const status = (connected: boolean) => ({
  connected,
  ams: [{ id: 0, is_ams_ht: false, tray: [tray(0, 'PLA'), tray(1), tray(2), tray(3, 'PLA')] }],
  vt_tray: [tray(254)],
});

/** A slot row as both inventories store it; `sent` false: the printer was off. */
interface Row { printer: number; slot: number; spool: number; sent: boolean; ams?: number }
let rows: Row[];
let online: number[];

describe.each([
  { mode: 'built-in inventory', spoolmanMode: false },
  { mode: 'Spoolman', spoolmanMode: true },
])('AssignToAmsModal kiosk, $mode', ({ spoolmanMode }) => {
  // Both mocked inventories keep the assignments, as Bambuddy does.
  const assign = (spool: number, slot: { printer_id: number; ams_id: number; tray_id: number; move?: boolean }) => {
    const off = !online.includes(slot.printer_id);
    rows = rows.filter((row) => !(row.printer === slot.printer_id && row.slot === slot.tray_id)
      && !(slot.move && row.spool === spool));
    rows.push({ printer: slot.printer_id, ams: slot.ams_id, slot: slot.tray_id, spool, sent: !off });
    return { printer_offline: off, pending_config: off } as never;
  };
  const held = () => rows.map((row) => `${row.printer}/${row.slot}=${row.spool}`).sort();

  beforeEach(() => {
    vi.clearAllMocks();
    online = [X1C];
    rows = [];
    vi.mocked(api.getPrinters).mockResolvedValue([
      { id: H2C, name: 'H2C' }, { id: X1C, name: 'X1C' }, { id: 3, name: 'Gone', is_active: false },
    ] as never);
    vi.mocked(api.getPrinter).mockResolvedValue({ id: X1C } as never);
    vi.mocked(api.getPrinterStatus).mockImplementation(async (id) => status(online.includes(id)) as never);
    vi.mocked(api.getAssignments).mockImplementation(async (id) => rows
      .filter((row) => !id || row.printer === id)
      .map((row) => ({
        spool_id: row.spool, printer_id: row.printer, ams_id: row.ams ?? 0, tray_id: row.slot,
        fingerprint_type: row.sent ? 'PLA' : null, created_at: '2026-12-24T00:00:00',
        spool: SPOOLS.find((spool) => spool.id === row.spool),
      })) as never);
    vi.mocked(api.getSpoolmanSlotAssignments).mockImplementation(async (id) => rows
      .filter((row) => !id || row.printer === id)
      .map((row) => ({
        spoolman_spool_id: row.spool, printer_id: row.printer, ams_id: row.ams ?? 0, tray_id: row.slot,
        pending_config: !row.sent, assigned_at: '2026-12-24T00:00:00',
      })) as never);
    vi.mocked(api.getSpoolmanInventorySpools).mockResolvedValue(SPOOLS as never);
    vi.mocked(api.assignSpool).mockImplementation(async ({ spool_id, ...slot }) => assign(spool_id, slot));
    vi.mocked(api.assignSpoolmanSlot).mockImplementation(async ({ spoolman_spool_id, ...slot }) => assign(spoolman_spool_id, slot));
    vi.mocked(api.unassignSpool).mockImplementation(async (printer, _ams, slot) => {
      rows = rows.filter((row) => !(row.printer === printer && row.slot === slot));
      return { status: 'deleted' };
    });
    vi.mocked(api.unassignSpoolmanSlot).mockImplementation(async (spool) => {
      rows = rows.filter((row) => row.spool !== spool);
      return {} as never;
    });
  });

  // Tests of the other inventory's calls would pass on a mixed-up mode.
  afterEach(() => {
    const wrong = spoolmanMode ? [api.assignSpool, api.unassignSpool] : [api.assignSpoolmanSlot, api.unassignSpoolmanSlot];
    for (const call of wrong) expect(call).not.toHaveBeenCalled();
  });

  const modal = (props = {}) => (
    <AssignToAmsModal isOpen onClose={vi.fn()} spool={SPOOL as never} printerId={X1C} variant="kiosk" spoolmanMode={spoolmanMode} {...props} />
  );
  const buttons = () => within(screen.getByRole('group')).getAllByRole('button');
  const pick = async (name: RegExp) => fireEvent.click(await screen.findByRole('button', { name }));
  const slots = () => screen.getAllByTestId('ams-slot');
  const offHint = () => screen.findByText(/^Printer is off/);

  describe('printer buttons', () => {
    it('lists online printers first, with their free slots, and leaves out inactive ones', async () => {
      rows = [{ printer: H2C, slot: 1, spool: 9, sent: true }];
      render(modal());
      await screen.findByText('Off · 1 free');
      expect(buttons().map((button) => button.textContent)).toEqual(['X1C2 free', 'H2COff · 1 free']);
      expect(buttons()[0]).toHaveAttribute('aria-pressed', 'true');
      expect(buttons()[1]).toHaveAttribute('aria-pressed', 'false');
    });

    it('shows none for one printer, and no dropdown either', async () => {
      vi.mocked(api.getPrinters).mockResolvedValue([{ id: X1C, name: 'X1C' }] as never);
      render(modal());
      await screen.findAllByTestId('ams-slot');
      expect(screen.queryByRole('group')).toBeNull();
      expect(screen.queryByRole('combobox')).toBeNull();
    });

    it('assigns on the picked printer with one tap, and tells the top bar', async () => {
      online = [X1C, H2C];
      const onPrinterChange = vi.fn();
      render(modal({ onPrinterChange }));
      await pick(/^H2C/);
      expect(onPrinterChange).toHaveBeenCalledWith(H2C);
      await screen.findAllByTestId('ams-slot');
      fireEvent.click(slots()[0]);
      await screen.findByText('Assigned!');
      expect(held()).toEqual(['2/0=53']);
    });

    it('starts without a selected printer on one that is online', async () => {
      render(modal({ printerId: null }));
      await screen.findByText('Off · 2 free');
      expect(buttons()[0]).toHaveAttribute('aria-pressed', 'true');
      fireEvent.click((await screen.findAllByTestId('ams-slot'))[0]);
      await waitFor(() => expect(held()).toEqual(['1/0=53']));
    });

    it('cannot pick a printer that is off and has no known slots', async () => {
      vi.mocked(api.getPrinterStatus).mockImplementation(async (id) => (
        id === X1C ? status(true) : { connected: false, ams: [], vt_tray: [] }
      ) as never);
      render(modal());
      await screen.findByText('Off, unknown');
      expect(buttons()[1]).toBeDisabled();
    });

    it('leaves the web dialog as it was, also with the slots another page has loaded', async () => {
      const AfterInventoryPage = () => {
        const client = useQueryClient();
        const slot = { printer_id: X1C, ams_id: 0, tray_id: 0 };
        client.setQueryData(['spool-assignments'], [{ ...slot, spool_id: 9, fingerprint_type: null }]);
        client.setQueryData(['spoolman-slot-assignments'], [{ ...slot, spoolman_spool_id: 9, pending_config: true }]);
        return modal({ variant: 'dialog' });
      };
      render(<AfterInventoryPage />);
      await screen.findAllByTestId('ams-slot');
      expect(screen.queryByText('Pending')).toBeNull();
    });

    it('keeps the web form on its dropdown', async () => {
      render(modal({ variant: 'dialog', printerId: null }));
      await screen.findByRole('option', { name: 'H2C' });
      expect(screen.queryByRole('group')).toBeNull();
    });
  });

  describe('slot names', () => {
    const text = (slot: number) => slots()[slot].textContent;

    it('name the assigned spool; a slot without one looks as before', async () => {
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }, { printer: X1C, slot: 1, spool: 9, sent: true }];
      render(modal());
      expect(await screen.findByText('Bambu Lab · Yellow')).toBeInTheDocument();
      expect(text(0)).toContain('PETG HF');
      expect(text(1)).toBe('Empty2'); // assigned, but the spool is not in it
      expect(text(3)).toBe('PLA4');
    });

    it('leave out what the spool does not have', async () => {
      const bare = { ...OTHER, subtype: null, brand: null, color_name: null, rgba: null };
      vi.mocked(api.getSpoolmanInventorySpools).mockResolvedValue([bare] as never);
      vi.mocked(api.getAssignments).mockResolvedValue([
        { spool_id: 9, printer_id: X1C, ams_id: 0, tray_id: 0, fingerprint_type: 'PLA', created_at: '', spool: bare },
      ] as never);
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }];
      render(modal());
      await waitFor(() => expect(text(0)).toBe('PETG1'));
    });

    it('take the color from the catalog when the spool has only a stand-in, also when it loads later', async () => {
      const plain = { ...OTHER, color_name: 'HF', color_name_is_synthesized: true };
      vi.mocked(api.getSpoolmanInventorySpools).mockResolvedValue([plain] as never);
      vi.mocked(api.getAssignments).mockResolvedValue([
        { spool_id: 9, printer_id: X1C, ams_id: 0, tray_id: 0, fingerprint_type: 'PLA', created_at: '', spool: plain },
      ] as never);
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }];
      try {
        render(modal());
        await screen.findByText('Bambu Lab · HF');
        act(() => setColorCatalog({ f7b500: 'Sunflower Yellow' }));
        expect(screen.getByText('Bambu Lab · Sunflower Yellow')).toBeInTheDocument();
      } finally {
        act(() => __resetColorCatalogForTests());
      }
    });

    it('are not shown in the web dialog', async () => {
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }];
      render(modal({ variant: 'dialog' }));
      await screen.findAllByTestId('ams-slot');
      await waitFor(() => expect(api.getAssignments).toHaveBeenCalled());
      expect(screen.queryByText('PETG HF')).toBeNull();
      expect(text(0)).toContain('PLA');
    });

    // The smaller spool makes room for the second line of the name.
    it.each([
      { variant: 'kiosk', size: 'w-14 h-14', other: '.w-16, .h-16' },
      { variant: 'dialog', size: 'w-16 h-16', other: '.w-14, .h-14' },
    ])('come with spool pictures of $size in the $variant, also in slots without a name', async ({ variant, size, other }) => {
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }];
      render(modal({ variant }));
      if (variant === 'kiosk') await screen.findByText('Bambu Lab · Yellow');
      expect(await screen.findAllByTestId('ams-slot')).toHaveLength(4);
      for (const slot of slots()) { // named, empty, empty, filled without a spool assigned
        expect(slot.querySelectorAll(`.${size.replace(' ', '.')}`)).toHaveLength(1);
        expect(slot.querySelector(other)).toBeNull();
      }
    });

    it('name the spool in an AMS HT by material and subtype', async () => {
      vi.mocked(api.getPrinterStatus).mockImplementation(async (id) => ({
        ...status(online.includes(id)),
        ams: [{ id: 128, is_ams_ht: true, tray: [tray(0, 'PETG')] }],
      }) as never);
      rows = [{ printer: X1C, ams: 128, slot: 0, spool: 9, sent: true }];
      render(modal());
      expect(await screen.findByText('PETG HF')).toBeInTheDocument();
      expect(screen.queryByText('PETG')).toBeNull();
    });

    it('follow a slot that gets another spool while the screen is open', async () => {
      rows = [{ printer: X1C, slot: 0, spool: 9, sent: true }];
      render(modal());
      await screen.findByText('Bambu Lab · Yellow');
      fireEvent.click(slots()[0]);
      await screen.findByText('Assigned!');
      expect(await screen.findByText('Geeetech · Grey')).toBeInTheDocument();
      expect(screen.queryByText('Bambu Lab · Yellow')).toBeNull();
    });
  });

  it('moves the spool out of its old slot', async () => {
    rows = [{ printer: X1C, slot: 3, spool: 53, sent: true }];
    render(modal());
    fireEvent.click((await screen.findAllByTestId('ams-slot'))[0]);
    await screen.findByText('Assigned!');
    expect(held()).toEqual(['1/0=53']);
  });

  it('does not close for an earlier tap while the next one is chosen', async () => {
    const onClose = vi.fn();
    render(modal({ onClose }));
    const [first] = await screen.findAllByTestId('ams-slot');
    await screen.findByText('Off · 2 free');
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(first);
      await screen.findByText('Assigned!');
      await pick(/^H2C/);
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).not.toHaveBeenCalled();
      fireEvent.click(slots()[1]);
      await screen.findByText(/when the printer is back online/);
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
    expect(held()).toEqual(['2/1=53']);
  });

  it('does not close for an earlier tap while the filament question is open', async () => {
    const onClose = vi.fn();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(modal({ onClose, spool: OTHER }));
      await screen.findAllByTestId('ams-slot');
      fireEvent.click(slots()[1]); // empty
      await screen.findByText('Assigned!');
      fireEvent.click(slots()[0]); // PETG on a PLA slot
      const confirm = await screen.findByRole('button', { name: /assign anyway/i });
      expect(screen.queryByText('Assigned!')).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).not.toHaveBeenCalled();
      fireEvent.click(confirm);
      await waitFor(() => expect(held()).toEqual(['1/0=9']));
      await screen.findByText('Assigned!');
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('assigns nothing when the filament question is cancelled, and stays open', async () => {
    const onClose = vi.fn();
    render(modal({ onClose, spool: OTHER }));
    fireEvent.click((await screen.findAllByTestId('ams-slot'))[0]); // PETG on a PLA slot
    const question = (await screen.findByRole('button', { name: /assign anyway/i })).parentElement!;
    fireEvent.click(within(question).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('button', { name: /assign anyway/i })).toBeNull();
    expect(held()).toEqual([]);
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(slots()[1]); // the next tap works as usual
    await waitFor(() => expect(held()).toEqual(['1/1=9']));
  });

  it('shows why an assignment failed, stays open and can try again', async () => {
    const onClose = vi.fn();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const call = vi.mocked(spoolmanMode ? api.assignSpoolmanSlot : api.assignSpool);
      call.mockRejectedValueOnce(new Error('nope'));
      render(modal({ onClose }));
      fireEvent.click((await screen.findAllByTestId('ams-slot'))[1]);
      expect(await screen.findByText('nope')).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).not.toHaveBeenCalled();
      fireEvent.click(slots()[1]);
      await screen.findByText('Assigned!');
      expect(screen.queryByText('nope')).toBeNull();
      expect(held()).toEqual(['1/1=53']);
    } finally {
      vi.useRealTimers();
    }
  });

  it('assigns to an AMS-HT and shows the nozzle of each unit on a dual-nozzle printer', async () => {
    vi.mocked(api.getPrinter).mockResolvedValue({ id: X1C, nozzle_count: 2 } as never);
    vi.mocked(api.getPrinterStatus).mockResolvedValue({
      ...status(true),
      ams: [...status(true).ams, { id: 128, is_ams_ht: true, tray: [tray(0)] }],
      ams_extruder_map: { 0: 1, 128: 0 },
    } as never);
    render(modal());
    const ht = await screen.findByTitle('AMS HT A');
    expect(await within(ht).findByText('R')).toBeInTheDocument();
    expect(screen.getAllByText('L').length).toBeGreaterThan(0);
    fireEvent.click(ht);
    await screen.findByText('Assigned!');
    expect(rows).toMatchObject([{ printer: X1C, ams: 128, slot: 0, spool: 53 }]);
  });

  describe('when the top bar changes its printer', () => {
    const settle = () => act(async () => {});

    it('keeps the printer that was picked', async () => {
      const view = render(modal());
      await pick(/^H2C/);
      await offHint();
      view.rerender(modal({ printerId: 3 }));
      await settle();
      expect(screen.getByRole('button', { name: /^H2C/ })).toHaveAttribute('aria-pressed', 'true');
    });

    it('keeps the message and still closes after an assignment', async () => {
      const onClose = vi.fn();
      const view = render(modal({ onClose }));
      await pick(/^H2C/);
      await offHint();
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        fireEvent.click(slots()[1]);
        await screen.findByText(/when the printer is back online/);
        view.rerender(modal({ onClose, printerId: 3 }));
        await settle();
        expect(screen.getByText(/when the printer is back online/)).toBeInTheDocument();
        await act(() => vi.advanceTimersByTimeAsync(3000));
        expect(onClose).toHaveBeenCalledTimes(1);
      } finally {
        vi.useRealTimers();
      }
      expect(held()).toEqual(['2/1=53']);
    });

    it.each([
      { when: 'the screen is opened again', between: { isOpen: false }, after: {} },
      { when: 'another spool is shown', between: {}, after: { spool: OTHER } },
    ])('takes the top bar\'s printer once $when', async ({ between, after }) => {
      online = [X1C, H2C];
      const view = render(modal());
      await screen.findAllByTestId('ams-slot');
      view.rerender(modal({ printerId: H2C, ...between }));
      view.rerender(modal({ printerId: H2C, ...after }));
      await waitFor(() => expect(screen.getByRole('button', { name: /^H2C/ })).toHaveAttribute('aria-pressed', 'true'));
    });

    it('stays on the printer it assigned on when none was selected and that one goes off', async () => {
      online = [X1C, H2C];
      vi.useFakeTimers({ shouldAdvanceTime: true }); // before the status queries start theirs
      try {
        render(modal({ printerId: null }));
        await waitFor(() => expect(buttons().map((button) => button.textContent)).toEqual(['H2C2 free', 'X1C2 free']));
        fireEvent.click((await screen.findAllByTestId('ams-slot'))[0]);
        await screen.findByText('Assigned!');
        online = [X1C];
        await act(() => vi.advanceTimersByTimeAsync(11000));
        await waitFor(() => expect(buttons()[0]).toHaveTextContent(/^X1C/));
        expect(screen.getByRole('button', { name: /^H2C/ })).toHaveAttribute('aria-pressed', 'true');
      } finally {
        vi.useRealTimers();
      }
    });
  });

  describe('when a printer comes online while every one was off', () => {
    // The top bar has no printer then, so the screen shows the first one, the H2C.
    const x1cComesOnline = async () => {
      online = [X1C];
      await act(() => vi.advanceTimersByTimeAsync(11000));
      await waitFor(() => expect(buttons()[0]).toHaveTextContent(/^X1C/));
    };
    const open = async () => {
      render(modal({ printerId: null }));
      await waitFor(() => expect(buttons()).toHaveLength(2));
      await waitFor(() => expect(buttons()[0]).toHaveTextContent(/^H2C/));
      expect(buttons()[0]).toHaveAttribute('aria-pressed', 'true');
      await screen.findAllByTestId('ams-slot');
    };

    beforeEach(() => {
      online = [];
      vi.useFakeTimers({ shouldAdvanceTime: true }); // before the status queries start theirs
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it('assigns on the printer whose slot was tapped, after the filament question', async () => {
      render(modal({ printerId: null, spool: OTHER }));
      await waitFor(() => expect(buttons()).toHaveLength(2));
      fireEvent.click((await screen.findAllByTestId('ams-slot'))[0]); // PETG on a PLA slot
      const confirm = await screen.findByRole('button', { name: /assign anyway/i });
      expect(held()).toEqual([]);
      await x1cComesOnline();
      fireEvent.click(confirm);
      await waitFor(() => expect(held()).toEqual(['2/0=9']));
    });

    it.each([
      { button: 'Remove pending', call: spoolmanMode ? api.unassignSpoolmanSlot : api.unassignSpool, left: ['1/0=9'] },
      { button: 'Assign again', call: spoolmanMode ? api.assignSpoolmanSlot : api.assignSpool, left: ['1/0=9', '2/0=53'] },
    ])('$button acts on the printer whose slot was tapped', async ({ button, call, left }) => {
      rows = [{ printer: H2C, slot: 0, spool: 53, sent: false }, { printer: X1C, slot: 0, spool: 9, sent: false }];
      await open();
      await within(slots()[0]).findByText('Pending');
      fireEvent.click(slots()[0]);
      await screen.findByRole('button', { name: button });
      await x1cComesOnline();
      fireEvent.click(screen.getByRole('button', { name: button }));
      await waitFor(() => expect(call).toHaveBeenCalledTimes(1));
      expect(held()).toEqual(left);
    });

    it('stays on the shown printer when its button was tapped', async () => {
      await open();
      await pick(/^H2C/);
      await x1cComesOnline();
      expect(screen.getByRole('button', { name: /^H2C/ })).toHaveAttribute('aria-pressed', 'true');
    });
  });

  describe('a printer that is off', () => {
    it('takes an assignment on its last known slots and marks it pending', async () => {
      const onPrinterChange = vi.fn();
      render(modal({ onPrinterChange }));
      await pick(/^H2C/);
      await offHint();
      expect(onPrinterChange).not.toHaveBeenCalled(); // the top bar only has online printers
      expect(screen.queryByText('Pending')).toBeNull();
      fireEvent.click(slots()[1]);
      expect(await screen.findByText(/when the printer is back online/)).toBeInTheDocument();
      expect(await within(slots()[1]).findByText('Pending')).toBeInTheDocument();
      expect(within(slots()[1]).getByText('PLA Matte')).toBeInTheDocument(); // the spool it will get
      expect(held()).toEqual(['2/1=53']);
    });

    it('does not mark what the printer has received', async () => {
      rows = [{ printer: H2C, slot: 0, spool: 9, sent: true }];
      render(modal());
      await pick(/^H2C/);
      await offHint();
      expect(screen.queryByText('Pending')).toBeNull();
    });

    it('marks the slot on that printer only', async () => {
      rows = [{ printer: H2C, slot: 0, spool: 9, sent: false }];
      render(modal());
      await screen.findByText('Off · 2 free'); // the list has been read
      await screen.findAllByTestId('ams-slot');
      expect(screen.queryByText('Pending')).toBeNull();
      await pick(/^H2C/);
      expect(await screen.findByText('Pending')).toBeInTheDocument();
    });

    it('removes a pending spool after the screen was closed', async () => {
      rows = [{ printer: H2C, slot: 0, spool: 53, sent: false }];
      render(modal());
      await pick(/^H2C/);
      await screen.findByText('Pending');
      fireEvent.click(slots()[0]);
      expect(await screen.findByText('AMS A Slot 1: Geeetech PLA Matte is pending')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Assign this spool' })).toBeNull(); // it is this one
      await pick(/^Remove pending$/);
      await waitFor(() => expect(screen.queryByText('Pending')).toBeNull());
      expect(held()).toEqual([]);
      expect(screen.queryByRole('button', { name: 'Remove pending' })).toBeNull();
    });

    it('sends the assignment again for the spool that is pending there', async () => {
      rows = [{ printer: H2C, slot: 0, spool: 53, sent: false }];
      render(modal());
      await pick(/^H2C/);
      await screen.findByText('Pending');
      online = [X1C, H2C]; // it is back, but has dropped the assignment
      fireEvent.click(slots()[0]);
      await pick(/^Assign again$/);
      await screen.findByText('Assigned!');
      const slot = { printer_id: H2C, ams_id: 0, tray_id: 0, move: true };
      if (spoolmanMode) expect(api.assignSpoolmanSlot).toHaveBeenCalledWith({ spoolman_spool_id: 53, ...slot });
      else expect(api.assignSpool).toHaveBeenCalledWith({ spool_id: 53, ...slot });
      expect(held()).toEqual(['2/0=53']);
    });

    it('asks before replacing another pending spool', async () => {
      rows = [{ printer: H2C, slot: 1, spool: 9, sent: false }];
      render(modal());
      await pick(/^H2C/);
      expect(await within((await screen.findAllByTestId('ams-slot'))[1]).findByText('PETG HF')).toBeInTheDocument();
      fireEvent.click(slots()[1]);
      expect(await screen.findByText('AMS A Slot 2: Bambu Lab PETG HF is pending')).toBeInTheDocument();
      expect(held()).toEqual(['2/1=9']);
      await pick(/^Assign this spool$/);
      await waitFor(() => expect(held()).toEqual(['2/1=53']));
    });

    it('keeps the pending spool and shows the error when removing fails', async () => {
      rows = [{ printer: H2C, slot: 0, spool: 53, sent: false }];
      vi.mocked(api.unassignSpool).mockRejectedValue(new Error('nope'));
      vi.mocked(api.unassignSpoolmanSlot).mockRejectedValue(new Error('nope'));
      render(modal());
      await pick(/^H2C/);
      await screen.findByText('Pending');
      fireEvent.click(slots()[0]);
      await pick(/^Remove pending$/);
      expect(await screen.findByText('nope')).toBeInTheDocument();
      expect(screen.getByText('Pending')).toBeInTheDocument();
    });

    it('marks and removes a pending spool on the external input', async () => {
      rows = [{ printer: H2C, ams: 255, slot: 0, spool: 9, sent: false }];
      render(modal());
      await pick(/^H2C/);
      const external = await screen.findByTitle('Ext');
      expect(await within(external).findByText('Pending')).toBeInTheDocument();
      expect(within(external).getByText('PETG HF')).toBeInTheDocument();
      fireEvent.click(external);
      await pick(/^Remove pending$/);
      await waitFor(() => expect(held()).toEqual([]));
    });
  });
});

describe('AssignToAmsModal kiosk, slot waiting for its spool', () => {
  it('says that the slot is configured once the spool is inserted, and closes a little later', async () => {
    const onClose = vi.fn();
    vi.mocked(api.getPrinters).mockResolvedValue([{ id: X1C, name: 'X1C' }] as never);
    vi.mocked(api.getPrinterStatus).mockResolvedValue(status(true) as never);
    vi.mocked(api.getAssignments).mockResolvedValue([]);
    vi.mocked(api.assignSpool).mockResolvedValue({ pending_config: true, printer_offline: false } as never);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<AssignToAmsModal isOpen onClose={onClose} spool={SPOOL as never} printerId={X1C} variant="kiosk" />);
      fireEvent.click((await screen.findAllByTestId('ams-slot'))[1]);
      expect(await screen.findByText(/when you insert the spool/)).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('marks a spool assigned to an empty slot of a printer that is on until it is inserted', async () => {
    let inserted = false;
    vi.mocked(api.getPrinters).mockResolvedValue([{ id: X1C, name: 'X1C' }] as never);
    vi.mocked(api.getPrinterStatus).mockImplementation(async () => ({
      ...status(true),
      ams: [{ id: 0, is_ams_ht: false, tray: [tray(0, inserted ? 'PLA' : ''), tray(1), tray(2), tray(3)] }],
    }) as never);
    vi.mocked(api.getAssignments).mockResolvedValue([
      { spool_id: 53, printer_id: X1C, ams_id: 0, tray_id: 0, fingerprint_type: '', created_at: '', spool: SPOOL },
    ] as never);
    const view = render(<AssignToAmsModal isOpen onClose={vi.fn()} spool={SPOOL as never} printerId={X1C} variant="kiosk" />);
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    view.unmount();
    inserted = true;
    render(<AssignToAmsModal isOpen onClose={vi.fn()} spool={SPOOL as never} printerId={X1C} variant="kiosk" />);
    await screen.findAllByTestId('ams-slot');
    expect(screen.queryByText('Pending')).toBeNull();
  });
});

describe('countFreeSlots', () => {
  it('leaves out assigned slots, unidentified spools and loaded ones', () => {
    const ams = [{ id: 0, tray: [tray(0), tray(1), { ...tray(2), exists: true }, tray(3, 'PLA')] }] as never;
    expect(countFreeSlots(1, ams, [])).toBe(2);
    expect(countFreeSlots(1, ams, [{ printerId: 1, amsId: 0, trayId: 1 }])).toBe(1);
    expect(countFreeSlots(1, ams, [{ printerId: 2, amsId: 0, trayId: 1 }])).toBe(2);
    expect(countFreeSlots(1, [], [])).toBeNull();
  });
});

describe('useAssignedSlots', () => {
  it.each([false, true])('reads the slots again, as nothing announces a sent assignment (Spoolman: %s)', async (spoolman) => {
    const slot = { printer_id: X1C, ams_id: 0, tray_id: 0 };
    vi.mocked(api.getAssignments).mockResolvedValue([{ ...slot, spool_id: 53, fingerprint_type: 'PLA' }] as never);
    vi.mocked(api.getSpoolmanSlotAssignments).mockResolvedValue([{ ...slot, spoolman_spool_id: 53, pending_config: false }] as never);
    // The app keeps answers for a minute; these are from before it was sent.
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: 60_000 } } });
    client.setQueryData(['spool-assignments'], [{ ...slot, spool_id: 53, fingerprint_type: null }]);
    client.setQueryData(['spoolman-slot-assignments'], [{ ...slot, spoolman_spool_id: 53, pending_config: true }]);
    const { result } = renderHook(() => useAssignedSlots(spoolman, true), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    expect(result.current.slots[0].notSent).toBe(true);
    await waitFor(() => expect(result.current.slots[0].notSent).toBe(false));
  });
});
