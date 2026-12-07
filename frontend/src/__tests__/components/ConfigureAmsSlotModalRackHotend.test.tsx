/**
 * Configure Slot on a printer with a hotend rack (H3C, P3C).
 *
 * Each rack AMS slot feeds one hotend of its own, and the printer files each
 * K profile under the one hotend it was measured on (`nozzle_pos`). The dialog
 * offered every slot the same profiles: two 0.4 hotends' profiles of one
 * filament could only be told apart by the names the user had typed.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { ConfigureAmsSlotModal } from '../../components/ConfigureAmsSlotModal';
import { api } from '../../api/client';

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
    orcaCloudGetProfile: vi.fn(),
    searchColors: vi.fn(),
    getColorCatalog: vi.fn(),
    resetAmsSlot: vi.fn(),
    getPrinterStatus: vi.fn(),
    getSlotSpoolDefaults: vi.fn(),
  },
}));

const rackNozzle = (id: number, diameter: string, type: string, addrId: number | null = null) => ({
  id, nozzle_diameter: diameter, nozzle_type: type, addr_id: addrId, wear: null, stat: null,
  max_temp: 0, serial_number: `SN${id}`, filament_color: '', filament_id: '', filament_type: '',
});

// Hotend 1 on the toolhead (id 0, addr_id 0); hotend 4 is 0.6 high flow.
const H3C_STATUS = {
  nozzles: [{ nozzle_type: 'HS01', nozzle_diameter: '0.4' }],
  ams: [{ id: 32, ams_type: 6 }],
  vt_tray: [],
  nozzle_rack: [
    rackNozzle(0, '0.4', 'HS01', 0),
    rackNozzle(17, '0.4', 'HS01'),
    rackNozzle(18, '0.4', 'HS01'),
    rackNozzle(19, '0.6', 'HH01'),
  ],
};

const petg = (name: string, slotId: number, k: string, nozzlePos: number | null) => ({
  slot_id: slotId,
  extruder_id: 0,
  nozzle_id: 'HS00-0.4',
  nozzle_diameter: '0.4',
  filament_id: 'GFG99',
  name,
  k_value: k,
  n_coef: '0',
  ams_id: 0,
  tray_id: 0,
  setting_id: '',
  nozzle_pos: nozzlePos,
  nozzle_sn: nozzlePos === null ? null : `SN${nozzlePos}`,
});

const N1 = petg('Polymaker PETG 0.4 N1', 0, '0.016', 16);
const N3 = petg('Polymaker PETG 0.4 N3', 1, '0.015', 18);

const slot = (trayId: number, caliIdx: number | null = null) => ({
  amsId: 32,
  trayId,
  trayType: 'PETG',
  trayColor: 'FFFFFF',
  savedPresetId: 'builtin_GFG99',
  caliIdx,
});

const NO_STORED_PROFILE = {
  slicer_filament: null, slicer_filament_name: null, cali_idx: null, k_value: null,
  profile_name: null, extruder: null, nozzle_diameter: '0.4',
};

const props = { isOpen: true, onClose: vi.fn(), printerId: 1, nozzleDiameter: '0.4', onSuccess: vi.fn() };

const matches = () =>
  Array.from(screen.getByRole('combobox').querySelectorAll(':scope > option'))
    .map((o) => (o as HTMLOptionElement).textContent)
    .slice(1); // without the "no K profile" placeholder

describe('ConfigureAmsSlotModal on a hotend rack printer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    (api.getPrinterStatus as ReturnType<typeof vi.fn>).mockResolvedValue(H3C_STATUS);
    (api.getCloudSettings as ReturnType<typeof vi.fn>).mockResolvedValue({ filament: [] });
    (api.getKProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({ profiles: [N1, N3] });
    (api.configureAmsSlot as ReturnType<typeof vi.fn>).mockResolvedValue({ success: true });
    (api.saveSlotPreset as ReturnType<typeof vi.fn>).mockResolvedValue({ success: true });
    (api.getLocalPresets as ReturnType<typeof vi.fn>).mockResolvedValue({ filament: [] });
    (api.orcaCloudListProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({ filament: [], printer: [], process: [] });
    (api.getBuiltinFilaments as ReturnType<typeof vi.fn>).mockResolvedValue([
      { filament_id: 'GFG99', name: 'Generic PETG', filament_type: 'PETG' },
    ]);
    (api.searchColors as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.getColorCatalog as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.getSlotSpoolDefaults as ReturnType<typeof vi.fn>).mockResolvedValue(NO_STORED_PROFILE);
  });

  it('names the hotend the slot feeds, with its size and flow', async () => {
    render(<ConfigureAmsSlotModal {...props} nozzleDiameter="0.6" slotInfo={slot(3)} />);

    await waitFor(() => {
      expect(screen.getByTestId('slot-hotend')).toHaveTextContent('Nozzle 4 · 0.6 mm HF');
    });
  });

  it("offers the slot's own hotend's profile, the other hotend's under Other with its number", async () => {
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(0)} />);

    await waitFor(() => {
      expect(screen.getByRole('option', { name: /Polymaker PETG 0.4 N1/ })).toBeInTheDocument();
    });
    expect(matches()).toEqual(['[S] Polymaker PETG 0.4 N1 (K=0.016) · Nozzle 1']);
    const other = screen.getByRole('option', { name: /Polymaker PETG 0.4 N3/ });
    expect(other.parentElement?.tagName).toBe('OPTGROUP');
    expect(other).toHaveTextContent('Nozzle 3');
  });

  it('selects by hotend, so slot 3 gets the profile measured on hotend 3', async () => {
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(2)} />);

    await waitFor(() => {
      expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe('0|n3|Polymaker PETG 0.4 N3|0.015');
    });
    fireEvent.click(screen.getByRole('button', { name: /Configure Slot/i }));

    await waitFor(() => expect(api.configureAmsSlot).toHaveBeenCalled());
    expect((api.configureAmsSlot as ReturnType<typeof vi.fn>).mock.calls[0][3].cali_idx).toBe(1);
  });

  it('does not pick another hotend\'s profile for a hotend that has none', async () => {
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(1)} />);

    await waitFor(() => {
      expect(screen.getByRole('option', { name: /Polymaker PETG 0.4 N1/ })).toBeInTheDocument();
    });
    expect(matches()).toEqual([]);
    expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe('');
  });

  it("does not offer a spool's stored profile from another hotend as a match (#3857)", async () => {
    // The spool remembers hotend 3's profile; it now sits in the slot fed by hotend 1.
    (api.getSlotSpoolDefaults as ReturnType<typeof vi.fn>).mockResolvedValue({
      ...NO_STORED_PROFILE, cali_idx: N3.slot_id, extruder: 0,
    });
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(0)} />);

    await waitFor(() => {
      expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe('0|n1|Polymaker PETG 0.4 N1|0.016');
    });
    expect(matches()).toEqual(['[S] Polymaker PETG 0.4 N1 (K=0.016) \u00b7 Nozzle 1']);
  });

  it('keeps two hotends\' profiles of one name and K apart', async () => {
    (api.getKProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({
      profiles: [petg('Polymaker PETG', 0, '0.016', 16), petg('Polymaker PETG', 1, '0.016', 18)],
    });
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(2)} />);

    await waitFor(() => {
      expect(screen.getAllByRole('option', { name: /Polymaker PETG/ })).toHaveLength(2);
    });
    expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe('0|n3|Polymaker PETG|0.016');
  });

  it('still offers a profile filed under no rack nozzle', async () => {
    (api.getKProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({
      profiles: [petg('Polymaker PETG unfiled', 5, '0.020', null), N3],
    });
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(0)} />);

    await waitFor(() => {
      expect(screen.getByRole('option', { name: /unfiled/ })).toBeInTheDocument();
    });
    expect(matches()).toEqual(['[S] Polymaker PETG unfiled (K=0.020)']);
  });

  it("does not judge a slot by the toolhead nozzle's flow when its own hotend is not listed", async () => {
    // Slot 6's hotend is missing from the list; a standard nozzle is mounted.
    (api.getKProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({
      profiles: [{ ...petg('Polymaker PETG HF N6', 4, '0.012', 21), nozzle_id: 'HH00-0.4' }],
    });
    render(<ConfigureAmsSlotModal {...props} slotInfo={slot(5)} />);

    await waitFor(() => {
      expect(screen.getByRole('option', { name: /Polymaker PETG HF N6/ })).toBeInTheDocument();
    });
    expect(matches()).toEqual(['[HF] Polymaker PETG HF N6 (K=0.012) \u00b7 Nozzle 6']);
  });

  it('shows no hotend on a printer without a rack', async () => {
    (api.getPrinterStatus as ReturnType<typeof vi.fn>).mockResolvedValue({
      nozzles: [{ nozzle_type: 'HS01', nozzle_diameter: '0.4' }],
      ams: [{ id: 0, ams_type: 1 }],
    });
    (api.getKProfiles as ReturnType<typeof vi.fn>).mockResolvedValue({
      profiles: [petg('Generic PETG tuned', 2, '0.030', null)],
    });
    render(<ConfigureAmsSlotModal {...props} slotInfo={{ ...slot(0), amsId: 0 }} />);

    await waitFor(() => {
      expect(screen.getByRole('option', { name: /Generic PETG tuned/ })).toBeInTheDocument();
    });
    expect(screen.queryByTestId('slot-hotend')).not.toBeInTheDocument();
    expect(matches()).toEqual(['[S] Generic PETG tuned (K=0.030)']);
  });
});
