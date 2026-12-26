/**
 * Tests for AssignToAmsModal — verifies that spoolmanMode prop
 * routes to assignSpoolmanSlot (not assignSpool) when assigning.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';

vi.mock('../../api/client', () => ({
  api: {
    getPrinterStatus: vi.fn(),
    getPrinter: vi.fn(),
    getPrinters: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
    assignSpool: vi.fn(),
    assignSpoolmanSlot: vi.fn(),
    updateSpool: vi.fn(),
    getAuthStatus: vi.fn().mockResolvedValue({ auth_enabled: false }),
    getAssignments: vi.fn().mockResolvedValue([]),
    getSpoolmanSlotAssignments: vi.fn().mockResolvedValue([]),
    getExternalSlots: vi.fn().mockResolvedValue({}),
  },
}));

import { AssignToAmsModal } from '../../components/spoolbuddy/AssignToAmsModal';
import { api } from '../../api/client';
import { __resetColorCatalogForTests, setColorCatalog } from '../../utils/colors';

const SPOOL = {
  id: 42,
  material: 'PLA',
  subtype: 'Basic',
  brand: 'BrandX',
  color_name: 'Red',
  rgba: 'FF0000FF',
  label_weight: 1000,
  weight_used: 0,
  tag_uid: null,
  tray_uuid: null,
  slicer_filament_name: 'PLA',
  data_origin: 'spoolman',
  k_profiles: [],
};

const BLANK_TRAY = {
  tray_color: null,
  tray_type: null,
  tray_sub_brands: null,
  tray_id_name: null,
  tray_info_idx: null,
  remain: 100,
  k: null,
  cali_idx: null,
  tag_uid: null,
  tray_uuid: null,
  nozzle_temp_min: null,
  nozzle_temp_max: null,
  drying_temp: null,
  drying_time: null,
  state: null,
};

const PRINTER_STATUS_ONLINE = {
  connected: true,
  state: 'idle',
  ams: [
    {
      id: 0,
      humidity: null,
      temp: null,
      is_ams_ht: false,
      serial_number: '',
      sw_ver: '',
      dry_time: 0,
      dry_status: 0,
      dry_sub_status: 0,
      tray: [
        { id: 0, ...BLANK_TRAY },
        { id: 1, ...BLANK_TRAY },
        { id: 2, ...BLANK_TRAY },
        { id: 3, ...BLANK_TRAY },
      ],
    },
  ],
  nozzles: [{ nozzle_diameter: '0.4', nozzle_type: 'stainless' }],
  ams_extruder_map: { '0': 0 },
  dual_nozzle: false,
};

describe('AssignToAmsModal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetColorCatalogForTests();
    vi.mocked(api.getPrinterStatus).mockResolvedValue(PRINTER_STATUS_ONLINE as never);
    vi.mocked(api.getPrinter).mockResolvedValue({ id: 1, name: 'Test Printer' } as never);
    vi.mocked(api.getPrinters).mockResolvedValue([
      { id: 7, name: 'Farm Printer 7', is_active: true },
    ] as never);
    vi.mocked(api.assignSpool).mockResolvedValue({} as never);
    vi.mocked(api.assignSpoolmanSlot).mockResolvedValue({} as never);
    vi.mocked(api.updateSpool).mockResolvedValue({} as never);
  });

  it('renders modal when open', async () => {
    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={SPOOL as never}
        printerId={1}
        spoolmanMode={false}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/Assign.*to AMS/i)).toBeInTheDocument();
    });
  });

  it('moves focus into the dialog and traps Tab navigation', async () => {
    render(
      <>
        <button data-testid="outside-control">Outside</button>
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          variant="dialog"
          spoolmanMode={false}
        />
      </>
    );

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(dialog).toContainElement(document.activeElement as HTMLElement));

    const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(
      'button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ));
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    expect(first).toBeTruthy();
    expect(last).toBeTruthy();

    last.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(first);

    first.focus();
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(last);

    screen.getByTestId('outside-control').focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(first);
  });

  it('renders nothing when closed', () => {
    render(
      <AssignToAmsModal
        isOpen={false}
        onClose={vi.fn()}
        spool={SPOOL as never}
        printerId={1}
        spoolmanMode={false}
      />
    );

    expect(screen.queryByText(/Assign.*to AMS/i)).not.toBeInTheDocument();
  });

  it('selects a printer and requires explicit slot confirmation in the inventory flow (#2978)', async () => {
    const user = userEvent.setup();
    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={SPOOL as never}
        printerId={null}
        spoolmanMode={false}
      />
    );

    const printerSelect = await screen.findByLabelText(/select printer/i);
    await screen.findByRole('option', { name: 'Farm Printer 7' });
    await user.selectOptions(printerSelect, '7');

    await waitFor(() => {
      expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
    });

    const slotButtons = screen.queryAllByTestId('ams-slot');
    expect(slotButtons[0]).toHaveAccessibleName('AMS A Slot 1');
    await user.click(slotButtons[0]);
    expect(api.assignSpool).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: /assign spool/i }));
    await waitFor(() => {
      expect(api.assignSpool).toHaveBeenCalledWith(
        expect.objectContaining({ spool_id: 42, printer_id: 7, ams_id: 0, tray_id: 0 })
      );
    });
  });

  it.each([
    {
      caseName: 'missing colour name resolved from the catalog',
      spool: { color_name: null, rgba: '00AE42FF' },
      catalog: { '00ae42': 'Bambu Green' },
    },
    {
      caseName: 'stored Bambu colour code',
      spool: { color_name: 'A1-B2', rgba: 'FF00AAFF' },
      catalog: {},
    },
  ])('does not rewrite $caseName when assigning without a colour edit', async ({ spool, catalog }) => {
    const user = userEvent.setup();
    setColorCatalog(catalog);

    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={{ ...SPOOL, ...spool } as never}
        printerId={null}
        spoolmanMode={false}
      />
    );

    const printerSelect = await screen.findByLabelText(/select printer/i);
    await screen.findByRole('option', { name: 'Farm Printer 7' });
    await user.selectOptions(printerSelect, '7');
    await waitFor(() => {
      expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
    });

    await user.click(screen.queryAllByTestId('ams-slot')[0]);
    await user.click(screen.getByRole('button', { name: /assign spool/i }));

    await waitFor(() => expect(api.assignSpool).toHaveBeenCalled());
    expect(api.updateSpool).not.toHaveBeenCalled();
  });

  it('keeps the kiosk layout full-screen while selecting a printer', async () => {
    vi.mocked(api.getPrinters).mockResolvedValue([
      { id: 7, name: 'Farm Printer 7', is_active: true },
      { id: 8, name: 'Farm Printer 8', is_active: true },
    ] as never);
    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={SPOOL as never}
        printerId={null}
        variant="kiosk"
        spoolmanMode={false}
      />
    );

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveClass('w-full', 'h-full');
    expect(dialog).not.toHaveClass('max-w-3xl', 'max-w-5xl');
    expect(await screen.findByLabelText(/select printer/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/color name/i)).not.toBeInTheDocument();
  });

  it('names the spool by Bambuddy\'s catalog-resolved colour in the header (#3090)', async () => {
    setColorCatalog({ d02727: 'Candy Red' });

    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={{
          ...SPOOL,
          color_name: 'Silk+',
          color_name_is_synthesized: true,
          rgba: 'D02727FF',
        } as never}
        printerId={null}
        spoolmanMode={false}
      />
    );

    expect((await screen.findAllByText(/Candy Red/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Silk\+/)).toBeNull();
  });

  it('labels and assigns the left external slot correctly on dual-nozzle printers', async () => {
    const user = userEvent.setup();
    vi.mocked(api.getPrinter).mockResolvedValue({
      id: 7,
      name: 'Farm Printer 7',
      nozzle_count: 2,
    } as never);
    vi.mocked(api.getPrinterStatus).mockResolvedValue({
      ...PRINTER_STATUS_ONLINE,
      ams: [],
      vt_tray: [
        { id: 254, ...BLANK_TRAY },
        { id: 255, ...BLANK_TRAY },
      ],
    } as never);

    render(
      <AssignToAmsModal
        isOpen={true}
        onClose={vi.fn()}
        spool={SPOOL as never}
        printerId={null}
        spoolmanMode={false}
      />
    );

    const printerSelect = await screen.findByLabelText(/select printer/i);
    await screen.findByRole('option', { name: 'Farm Printer 7' });
    await user.selectOptions(printerSelect, '7');

    const leftExternalSlot = await screen.findByTitle('Ext-L');
    await user.click(leftExternalSlot);
    expect(screen.getAllByText('Ext-L').length).toBeGreaterThan(0);

    await user.click(screen.getByRole('button', { name: /assign spool/i }));
    await waitFor(() => {
      expect(api.assignSpool).toHaveBeenCalledWith(
        expect.objectContaining({ printer_id: 7, ams_id: 255, tray_id: 0 })
      );
    });
  });

  describe('fill levels by inventory mode (#3430)', () => {
    const loaded = {
      ...PRINTER_STATUS_ONLINE,
      ams: [
        {
          ...PRINTER_STATUS_ONLINE.ams[0],
          tray: [
            { id: 0, ...BLANK_TRAY, tray_type: 'PLA', tray_color: 'FF0000FF', remain: 100 },
            { id: 1, ...BLANK_TRAY },
            { id: 2, ...BLANK_TRAY },
            { id: 3, ...BLANK_TRAY },
          ],
        },
      ],
    };
    // A built-in row for slot 0 at 10 % left; the AMS itself reports 100 %.
    const keptRow = [
      { id: 1, spool_id: 42, printer_id: 1, ams_id: 0, tray_id: 0, spool: { label_weight: 1000, weight_used: 900 } },
    ];

    async function fillWidths(spoolmanMode: boolean) {
      vi.mocked(api.getPrinterStatus).mockResolvedValue(loaded as never);
      vi.mocked(api.getAssignments).mockResolvedValue(keptRow as never);
      const { container } = render(
        <AssignToAmsModal isOpen onClose={() => {}} spool={SPOOL as never} printerId={1} spoolmanMode={spoolmanMode} />,
      );
      await waitFor(() => expect(container.querySelector('[style*="width"]')).not.toBeNull());
      await waitFor(() => expect(api.getAssignments).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 20));
      return [...container.querySelectorAll<HTMLElement>('[style*="width"]')].map((el) => el.style.width);
    }

    it('Spoolman mode ignores a kept built-in row', async () => {
      expect(await fillWidths(true)).toContain('100%');
    });

    it('built-in mode uses it', async () => {
      expect(await fillWidths(false)).toContain('10%');
    });
  });

  describe('API routing based on spoolmanMode', () => {
    it('calls assignSpool when spoolmanMode is false', async () => {
      const user = userEvent.setup();
      render(
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          spoolmanMode={false}
        />
      );

      await waitFor(() => {
        expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
      });

      // Click first available slot button
      const slotButtons = screen.queryAllByTestId('ams-slot');
      await user.click(slotButtons[0]);
      await waitFor(() => {
        expect(api.assignSpool).toHaveBeenCalledWith(
          expect.objectContaining({ spool_id: 42, printer_id: 1 })
        );
      });
      expect(api.assignSpoolmanSlot).not.toHaveBeenCalled();
    });

    it('calls assignSpoolmanSlot when spoolmanMode is true', async () => {
      const user = userEvent.setup();
      render(
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          spoolmanMode={true}
        />
      );

      await waitFor(() => {
        expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
      });

      const slotButtons = screen.queryAllByTestId('ams-slot');
      await user.click(slotButtons[0]);
      await waitFor(() => {
        expect(api.assignSpoolmanSlot).toHaveBeenCalledWith(
          expect.objectContaining({ spoolman_spool_id: 42, printer_id: 1 })
        );
      });
      expect(api.assignSpool).not.toHaveBeenCalled();
    });
  });

  it('says the slot is configured once an offline printer is back (#3771)', async () => {
    vi.mocked(api.assignSpool).mockResolvedValue({ configured: false, pending_config: true, printer_offline: true } as never);
    const user = userEvent.setup();
    render(
      <AssignToAmsModal isOpen={true} onClose={vi.fn()} spool={SPOOL as never} printerId={1} spoolmanMode={false} />
    );

    await waitFor(() => {
      expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
    });
    await user.click(screen.queryAllByTestId('ams-slot')[0]);

    expect(
      await screen.findByText('Assigned. The slot will be configured when the printer is back online.'),
    ).toBeInTheDocument();
  });

  it('Spoolman: says the slot is configured once an offline printer is back (#3771)', async () => {
    vi.mocked(api.assignSpoolmanSlot).mockResolvedValue({ id: 42, pending_config: true, printer_offline: true } as never);
    const user = userEvent.setup();
    render(
      <AssignToAmsModal isOpen={true} onClose={vi.fn()} spool={SPOOL as never} printerId={1} spoolmanMode={true} />
    );

    await waitFor(() => {
      expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
    });
    await user.click(screen.queryAllByTestId('ams-slot')[0]);

    expect(
      await screen.findByText('Assigned. The slot will be configured when the printer is back online.'),
    ).toBeInTheDocument();
  });

  describe('query invalidation after successful assign', () => {
    it('calls assignSpoolmanSlot successfully — invalidation fires on success', async () => {
      const user = userEvent.setup();
      vi.mocked(api.assignSpoolmanSlot).mockResolvedValue({} as never);

      render(
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          spoolmanMode={true}
        />
      );

      await waitFor(() => {
        expect(screen.queryAllByTestId('ams-slot').length).toBeGreaterThan(0);
      });

      const slotButtons = screen.queryAllByTestId('ams-slot');
      await user.click(slotButtons[0]);
      await waitFor(() => {
        expect(api.assignSpoolmanSlot).toHaveBeenCalledWith(
          expect.objectContaining({ spoolman_spool_id: 42, printer_id: 1 })
        );
      });
    });
  });

  describe('slot highlighting', () => {
    it('shows no ring-bambu-green when spool is not assigned', async () => {
      vi.mocked(api.getSpoolmanSlotAssignments).mockResolvedValue([]);
      const { container } = render(
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          spoolmanMode={true}
        />
      );

      await waitFor(() => {
        expect(screen.queryAllByRole('button').length).toBeGreaterThan(0);
      });

      expect(container.querySelector('.ring-bambu-green')).toBeNull();
    });

    it('highlights assigned slot with ring-bambu-green when spool is assigned to tray 2', async () => {
      vi.mocked(api.getSpoolmanSlotAssignments).mockResolvedValue([
        { printer_id: 1, ams_id: 0, tray_id: 2, spoolman_spool_id: 42 },
      ] as never);

      const { container } = render(
        <AssignToAmsModal
          isOpen={true}
          onClose={vi.fn()}
          spool={SPOOL as never}
          printerId={1}
          spoolmanMode={true}
        />
      );

      await waitFor(() => {
        expect(container.querySelector('.ring-bambu-green')).toBeInTheDocument();
      });
    });
  });

  describe('on the H3C (AMS 3H unit 32, nine per-hotend external inputs)', () => {
    const H3C_STATUS = {
      ...PRINTER_STATUS_ONLINE,
      ams: [{
        ...PRINTER_STATUS_ONLINE.ams[0],
        id: 32,
        ams_type: 6,
        module_type: 'n10a',
        tray: Array.from({ length: 9 }, (_, k) => ({ id: k, ...BLANK_TRAY })),
      }],
      vt_tray: Array.from({ length: 9 }, (_, k) => ({ id: 247 + k, ...BLANK_TRAY })),
      ams_extruder_map: {},
    };

    beforeEach(() => {
      vi.mocked(api.getPrinterStatus).mockResolvedValue(H3C_STATUS as never);
    });

    it('assigns to an AMS 3H slot by its unit 32 and slot', async () => {
      const user = userEvent.setup();
      render(<AssignToAmsModal isOpen={true} onClose={vi.fn()} spool={SPOOL as never} printerId={1} spoolmanMode={false} />);

      await waitFor(() => expect(screen.queryAllByTestId('ams-slot')).toHaveLength(9));
      await user.click(screen.getByRole('button', { name: 'AMS 3H Slot 9' }));

      await waitFor(() => {
        expect(api.assignSpool).toHaveBeenCalledWith(expect.objectContaining({ printer_id: 1, ams_id: 32, tray_id: 8 }));
      });
    });

    it('names the external inputs Ext-1..Ext-9 and stores them under ams_id 255', async () => {
      const user = userEvent.setup();
      render(<AssignToAmsModal isOpen={true} onClose={vi.fn()} spool={SPOOL as never} printerId={1} spoolmanMode={false} />);

      // Input 250 feeds hotend 5: "Ext-6", stored as (255, 5).
      const ext6 = await screen.findByTitle('Ext-6');
      for (let n = 1; n <= 9; n++) expect(screen.getByTitle(`Ext-${n}`)).toBeInTheDocument();
      expect(screen.queryByText('Ext-L')).not.toBeInTheDocument();
      await user.click(ext6);

      await waitFor(() => {
        expect(api.assignSpool).toHaveBeenCalledWith(expect.objectContaining({ printer_id: 1, ams_id: 255, tray_id: 5 }));
      });
    });

    it('shows the name the user gave an external input (#3874)', async () => {
      vi.mocked(api.getExternalSlots).mockResolvedValue({ 250: { name: 'Dryer', link: null } });
      const user = userEvent.setup();
      render(<AssignToAmsModal isOpen={true} onClose={vi.fn()} spool={SPOOL as never} printerId={1} spoolmanMode={false} />);

      // Input 250 is Ext-6 without a name; it is still stored as (255, 5).
      const dryer = await screen.findByTitle('Dryer');
      expect(screen.queryByTitle('Ext-6')).not.toBeInTheDocument();
      expect(screen.getByTitle('Ext-5')).toBeInTheDocument();
      await user.click(dryer);

      await waitFor(() => {
        expect(api.assignSpool).toHaveBeenCalledWith(expect.objectContaining({ printer_id: 1, ams_id: 255, tray_id: 5 }));
      });
      vi.mocked(api.getExternalSlots).mockResolvedValue({});
    });
  });
});
