/**
 * Quick setup in ConfigureAmsSlotModal: on a touchscreen the dialog opens on
 * large filament buttons, most spools in stock first, then colours, and a
 * colour tap sends the slot setting.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { ConfigureAmsSlotModal } from '../../components/ConfigureAmsSlotModal';
import { api } from '../../api/client';
import { __resetPointerTypeForTests } from '../../utils/touchUi';

vi.mock('../../api/client', () => ({
  api: {
    getCloudSettings: vi.fn(),
    getKProfiles: vi.fn(),
    configureAmsSlot: vi.fn(),
    getCloudSettingDetail: vi.fn(),
    saveSlotPreset: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
    getSlicerPrinterModels: vi.fn().mockResolvedValue({}),
    updateSettings: vi.fn().mockResolvedValue({}),
    getLocalPresets: vi.fn(),
    getBuiltinFilaments: vi.fn(),
    orcaCloudListProfiles: vi.fn(),
    searchColors: vi.fn(),
    getColorCatalog: vi.fn(),
    resetAmsSlot: vi.fn(),
    getPrinterStatus: vi.fn().mockResolvedValue({}),
    getSpools: vi.fn(),
    getSpoolmanInventorySpools: vi.fn(),
    getSlotSpoolDefaults: vi.fn().mockResolvedValue({}),
  },
}));

const mock = (fn: unknown) => fn as ReturnType<typeof vi.fn>;

const spool = (id: number, slicer_filament: string, rgba: string | null = null, color_name: string | null = null) => ({
  id, slicer_filament, rgba, color_name, archived_at: null,
});

const props = {
  isOpen: true,
  onClose: vi.fn(),
  printerId: 1,
  slotInfo: { amsId: 0, trayId: 2 },
  nozzleDiameter: '0.4',
  onSuccess: vi.fn(),
};

// matches: the media queries that match, by exact text.
function setPointer(matches: string[]) {
  window.matchMedia = ((query: string) => ({
    matches: matches.includes(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
}

const cloudPreset = (setting_id: string, name: string, filament_id: string | null = null) => ({
  setting_id, name, filament_id, type: 'filament', version: null, user_id: null, updated_time: null, is_custom: false,
});

// A finger on the screen; jsdom has no PointerEvent to carry pointerType.
function touchDown(el: Element) {
  const ev = new Event('pointerdown', { bubbles: true, cancelable: true });
  Object.defineProperty(ev, 'pointerType', { value: 'touch' });
  el.dispatchEvent(ev);
}

describe('ConfigureAmsSlotModal quick setup', () => {
  const realMatchMedia = window.matchMedia;

  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    __resetPointerTypeForTests();
    setPointer(['(pointer: coarse)']);
    mock(api.getCloudSettings).mockRejectedValue(new Error('401'));
    mock(api.getKProfiles).mockResolvedValue({ profiles: [] });
    mock(api.configureAmsSlot).mockResolvedValue({ success: true });
    mock(api.saveSlotPreset).mockResolvedValue({ success: true });
    mock(api.getLocalPresets).mockResolvedValue({ filament: [] });
    mock(api.orcaCloudListProfiles).mockResolvedValue({ filament: [], printer: [], process: [] });
    mock(api.getColorCatalog).mockResolvedValue([]);
    mock(api.getBuiltinFilaments).mockResolvedValue([
      { filament_id: 'GFL99', name: 'Generic PLA' },
      { filament_id: 'GFL04', name: 'Overture PLA' },
      { filament_id: 'GFB61', name: 'PolyLite ASA' },
      { filament_id: 'GFG99', name: 'Generic PETG' },
    ]);
    mock(api.getSpools).mockResolvedValue([
      spool(1, 'GFL04', 'FF6A13FF', 'Orange'),
      spool(2, 'GFL04'),
      spool(3, 'GFL04'),
      spool(4, 'GFB61'),
      spool(5, 'GFB61'),
    ]);
  });

  afterEach(() => {
    window.matchMedia = realMatchMedia;
    __resetPointerTypeForTests();
  });

  it('lists the filaments with the most spools first, then the generic ones', async () => {
    render(<ConfigureAmsSlotModal {...props} />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material').length).toBeGreaterThan(2));
    const names = screen.getAllByTestId('quick-material').map(b => b.textContent);
    expect(names[0]).toBe('PLAOverture · 3 in stock');
    expect(names[1]).toBe('ASAPolyLite · 2 in stock');
    expect(names.slice(2)).toContain('PLAGeneric');
    expect(screen.queryByPlaceholderText(/search/i)).not.toBeInTheDocument();
  });

  it('sends the slot setting when a colour is tapped', async () => {
    render(<ConfigureAmsSlotModal {...props} />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material').length).toBeGreaterThan(2));
    fireEvent.click(screen.getAllByTestId('quick-material')[0]);
    // The in-stock colour of that filament comes first.
    const colors = await screen.findAllByTestId('quick-color');
    expect(colors[0].textContent).toContain('Orange');
    fireEvent.click(screen.getByText('Black'));
    await waitFor(() => expect(api.configureAmsSlot).toHaveBeenCalledTimes(1));
    const [, amsId, trayId, body] = mock(api.configureAmsSlot).mock.calls[0];
    expect(amsId).toBe(0);
    expect(trayId).toBe(2);
    expect(body.tray_info_idx).toBe('GFL04');
    expect(body.tray_type).toBe('PLA');
    expect(body.tray_color).toBe('000000FF');
  });

  it('has no footer, and the title names the slot', async () => {
    render(<ConfigureAmsSlotModal {...props} />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material').length).toBeGreaterThan(0));
    expect(screen.queryByRole('button', { name: /Reset Slot/ })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2 }).textContent).toMatch(/3/);
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(props.onClose).toHaveBeenCalled();
  });

  it('opens the full form from More options', async () => {
    render(<ConfigureAmsSlotModal {...props} />);
    fireEvent.click(await screen.findByText('More options'));
    expect(await screen.findByPlaceholderText(/search/i)).toBeInTheDocument();
  });

  it('counts spools linked to a user preset, and gives that preset a button', async () => {
    mock(api.getCloudSettings).mockResolvedValue({
      filament: [
        cloudPreset('GFSL99_00', 'Generic PLA @BBL P1S', 'GFL99'),
        // A user preset based on Generic PLA: its own spools count for it,
        // and the generic PLA button stays Bambu's.
        cloudPreset('PFUS8c1d2e3f4a5b6c', 'Overture Matte PLA @BBL P1S', 'GFL99'),
      ],
      printer: [],
      process: [],
    });
    mock(api.getSpools).mockResolvedValue([
      spool(1, 'PFUS8c1d2e3f4a5b6c', '3B3B3BFF', 'Charcoal'),
      spool(2, 'PFUS8c1d2e3f4a5b6c', '3B3B3BFF', 'Charcoal'),
      spool(3, 'GFL04'),
    ]);
    render(<ConfigureAmsSlotModal {...props} />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material')[0].textContent).toContain('2 in stock'));
    const buttons = screen.getAllByTestId('quick-material');
    expect(buttons[0].textContent).toBe('PLAOverture Matte · 2 in stock');
    expect(buttons.some(b => b.textContent === 'PLAGeneric')).toBe(true);
    fireEvent.click(buttons[0]);
    const colors = await screen.findAllByTestId('quick-color');
    expect(colors[0].textContent).toBe('Charcoal ×2');
  });

  it('counts Spoolman spools when Spoolman is the inventory', async () => {
    mock(api.getSpoolmanInventorySpools).mockResolvedValue([
      spool(11, 'GFB61', '1A1A1AFF', 'Black'),
      spool(12, 'GFB61', '1A1A1AFF', 'Black'),
      spool(13, 'GFB61'),
    ]);
    render(<ConfigureAmsSlotModal {...props} spoolmanEnabled />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material')[0].textContent).toBe('ASAPolyLite · 3 in stock'));
    expect(api.getSpoolmanInventorySpools).toHaveBeenCalledWith(false);
    expect(api.getSpools).not.toHaveBeenCalled();
    fireEvent.click(screen.getAllByTestId('quick-material')[0]);
    expect((await screen.findAllByTestId('quick-color'))[0].textContent).toBe('Black ×2');
  });

  it('leaves the full-screen dialog as it is', async () => {
    render(<ConfigureAmsSlotModal {...props} fullScreen />);
    expect(await screen.findByPlaceholderText(/search/i)).toBeInTheDocument();
    expect(screen.queryByTestId('quick-material')).not.toBeInTheDocument();
    expect(screen.queryByText('More options')).not.toBeInTheDocument();
    expect(api.getSpools).not.toHaveBeenCalled();
  });

  it('keeps the full form when a touchscreen is not the primary pointer', async () => {
    // A laptop with a touchscreen, used with its touchpad or a mouse.
    setPointer(['(any-pointer: coarse)']);
    Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: 10 });
    try {
      render(<ConfigureAmsSlotModal {...props} />);
      expect(await screen.findByPlaceholderText(/search/i)).toBeInTheDocument();
      expect(screen.queryByTestId('quick-material')).not.toBeInTheDocument();
    } finally {
      Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: 0 });
    }
  });

  it('fetches no spools without quick setup', async () => {
    setPointer([]);
    render(<ConfigureAmsSlotModal {...props} />);
    expect(await screen.findByPlaceholderText(/search/i)).toBeInTheDocument();
    render(<ConfigureAmsSlotModal {...props} spoolmanEnabled />);
    await waitFor(() => expect(screen.getAllByPlaceholderText(/search/i)).toHaveLength(2));
    expect(api.getSpools).not.toHaveBeenCalled();
    expect(api.getSpoolmanInventorySpools).not.toHaveBeenCalled();
  });

  it('opens on quick setup after a tap where the primary pointer reports fine', async () => {
    setPointer(['(pointer: fine)', '(any-pointer: coarse)', '(any-pointer: fine)']);
    touchDown(document.body);
    render(<ConfigureAmsSlotModal {...props} />);
    await waitFor(() => expect(screen.getAllByTestId('quick-material').length).toBeGreaterThan(0));
  });
});
