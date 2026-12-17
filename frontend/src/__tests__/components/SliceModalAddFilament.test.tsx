/**
 * The Slice dialog's "Add filament" button (#3826).
 *
 * A single-filament PETG 3MF can't print its support interface in PLA unless
 * the slice has a second filament. The dialog now lets the user add slots past
 * the ones the file defines, keeps them across a plate change, and sends them
 * with the slice; the backend leaves out any added slot nothing prints with.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { SliceModal, type SliceSource } from '../../components/SliceModal';
import { SliceJobTrackerProvider } from '../../contexts/SliceJobTrackerContext';
import { api, type UnifiedPresetsResponse } from '../../api/client';

vi.mock('../../components/SliceObjectOrientation', () => ({
  SliceObjectOrientation: () => null,
}));

vi.mock('../../api/client', () => ({
  api: {
    getSlicerPresets: vi.fn(),
    sliceLibraryFile: vi.fn(),
    sliceArchive: vi.fn(),
    getSliceJob: vi.fn(),
    getLibraryFilePlates: vi.fn(),
    getArchivePlates: vi.fn(),
    getLibraryFileFilamentRequirements: vi.fn(),
    getArchiveFilamentRequirements: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
    updateSettings: vi.fn().mockResolvedValue({}),
    listSlicerPipelines: vi.fn(),
    createSlicerPipeline: vi.fn(),
    getSlicerPrinterModels: vi.fn(),
    getSlicerPresetValues: vi.fn(),
    getSlicerLoadedSpools: vi.fn(),
  },
}));

const mockApi = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

function makeUnified(overrides: Partial<UnifiedPresetsResponse> = {}): UnifiedPresetsResponse {
  return {
    orca_cloud: { printer: [], process: [], filament: [] },
    cloud: { printer: [], process: [], filament: [] },
    local: { printer: [], process: [], filament: [] },
    standard: { printer: [], process: [], filament: [] },
    cloud_status: 'ok',
    orca_cloud_status: 'ok',
    ...overrides,
  };
}

const PRESETS = makeUnified({
  cloud: {
    printer: [{ id: 'P1', name: 'X1C', source: 'cloud' }],
    process: [{ id: 'PR1', name: '0.20mm', source: 'cloud' }],
    filament: [
      { id: 'F-PETG', name: 'Cloud PETG Black', source: 'cloud', filament_type: 'PETG', filament_colour: '#000000' },
      { id: 'F-PLA', name: 'Cloud PLA White', source: 'cloud', filament_type: 'PLA', filament_colour: '#FFFFFF' },
      { id: 'F-SUP', name: 'Cloud Support W', source: 'cloud', filament_type: 'PLA' },
    ],
  },
});

const PETG_SLOT = {
  slot_id: 1,
  type: 'PETG',
  color: '#000000',
  used_grams: 20,
  used_meters: 7,
  used_in_plate: true,
};

const LIBRARY_3MF: SliceSource = { kind: 'libraryFile', id: 100, filename: 'Bracket.3mf' };

function singlePlate(extra: Record<string, unknown> = {}) {
  return {
    file_id: 100,
    filename: 'Bracket.3mf',
    is_multi_plate: false,
    plates: [],
    ...extra,
  };
}

function renderModal(source: SliceSource = LIBRARY_3MF) {
  return render(
    <SliceJobTrackerProvider>
      <SliceModal source={source} onClose={vi.fn()} />
    </SliceJobTrackerProvider>,
  );
}

// Printer, process and bed type come first; the filament rows follow.
function filamentSelects(): HTMLSelectElement[] {
  return (screen.getAllByRole('combobox') as HTMLSelectElement[])
    .filter(
      (el) =>
        el.getAttribute('aria-label') !== 'Apply pipeline' &&
        !(el.getAttribute('aria-label') ?? '').startsWith('Nozzle'),
    )
    .slice(3);
}

const addButton = () => screen.getByRole('button', { name: 'Add filament' });

async function ready() {
  await waitFor(() => expect(screen.getByText('X1C')).toBeDefined());
  await waitFor(() => expect(filamentSelects()[0].value).toBe('cloud:F-PETG'));
}

describe('SliceModal — Add filament (#3826)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.getSlicerPresets.mockResolvedValue(PRESETS);
    mockApi.getSlicerPresetValues.mockResolvedValue({ resolved: true, values: { enable_support: '1' }, reason: 'ok' });
    mockApi.getLibraryFilePlates.mockResolvedValue(singlePlate());
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Bracket.3mf',
      plate_id: 1,
      filaments: [PETG_SLOT],
    });
    mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [] });
    mockApi.getSlicerLoadedSpools.mockResolvedValue({ printers: [] });
    mockApi.sliceLibraryFile.mockResolvedValue({ job_id: 42, status: 'pending', status_url: '/api/v1/slice-jobs/42' });
  });

  it('adds a slot that stays editable', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();
    expect(filamentSelects()).toHaveLength(1);

    await user.click(addButton());

    const rows = filamentSelects();
    expect(rows).toHaveLength(2);
    expect(rows[1].disabled).toBe(false);
    expect(rows[1].value).toBe('cloud:F-PETG');
  });

  it('sends the added slot', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.click(addButton());
    await user.click(screen.getByRole('button', { name: /^Slice$/ }));

    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
    const [, body] = mockApi.sliceLibraryFile.mock.calls[0];
    expect(body.filament_presets).toHaveLength(2);
    expect(body.filament_colours).toHaveLength(2);
    // The new row takes slot 1's pick and that preset's own color.
    expect(body.filament_presets[1]).toEqual({ source: 'cloud', id: 'F-PETG' });
    expect(body.filament_colours[1]).toBe('#000000');
  });

  it('shows the unused hint until a setting uses it', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();
    await user.click(addButton());
    expect(screen.getByText(/Not used yet/)).toBeDefined();

    // The settings panel's support interface picker, set to the new slot.
    await user.click(screen.getByRole('button', { name: /Process settings/ }));
    await user.click(await screen.findByRole('button', { name: 'Expert' }));
    const search = screen.getByPlaceholderText('Search settings');
    await user.type(search, 'support_interface_filament');
    const picker = await waitFor(() => screen.getByLabelText(/^Support\/raft interface/));
    await user.selectOptions(picker, '2');

    await waitFor(() => expect(screen.queryByText(/Not used yet/)).toBeNull());
  });

  it('shows no unused hint for an STL, which keeps every slot', async () => {
    const user = userEvent.setup();
    renderModal({ kind: 'libraryFile', id: 100, filename: 'Bracket.stl' });
    await ready();
    await user.click(addButton());
    expect(filamentSelects()).toHaveLength(2);
    expect(screen.queryByText(/Not used yet/)).toBeNull();
  });

  it('only the last added row can be removed, not while in use', async () => {
    const user = userEvent.setup();
    mockApi.getSlicerPresetValues.mockResolvedValue({
      resolved: true,
      values: { enable_support: '1', support_interface_filament: '3' },
      reason: 'ok',
    });
    renderModal();
    await ready();

    expect(screen.queryByRole('button', { name: 'Remove filament' })).toBeNull();
    await user.click(addButton());
    await user.click(addButton());
    expect(filamentSelects()).toHaveLength(3);

    const removes = screen.getAllByRole('button', { name: 'Remove filament' });
    expect(removes).toHaveLength(1);
    expect(within(screen.getByTestId('slice-filament-row-2')).getByRole('button', { name: 'Remove filament' })).toBe(
      removes[0],
    );
    expect(removes[0]).toBeDisabled();
    expect(removes[0].getAttribute('title')).toMatch(/Used by a process setting/);
    // Slot 2 is a gap before the interface slot, which the slice keeps.
    expect(screen.queryByText(/Not used yet/)).toBeNull();
  });

  it('removes the last added row when nothing uses it', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();
    await user.click(addButton());
    await user.click(addButton());

    await user.click(screen.getByRole('button', { name: 'Remove filament' }));
    expect(filamentSelects()).toHaveLength(2);
    // Slot 2 is now the last added row, so it can be removed in turn.
    expect(within(screen.getByTestId('slice-filament-row-1')).getByRole('button', { name: 'Remove filament' })).toBeEnabled();

    await user.click(screen.getByRole('button', { name: /^Slice$/ }));
    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
    const [, body] = mockApi.sliceLibraryFile.mock.calls[0];
    expect(body.filament_presets).toHaveLength(2);
    expect(body.filament_colours).toHaveLength(2);
  });

  it('hides Add filament in embedded mode', async () => {
    const user = userEvent.setup();
    mockApi.getLibraryFilePlates.mockResolvedValue(
      singlePlate({ embedded_printer: 'X1C', embedded_process: '0.20mm' }),
    );
    renderModal();
    await ready();
    expect(addButton()).toBeDefined();

    await user.click(await screen.findByLabelText(/Use the file's built-in settings/));
    expect(screen.queryByRole('button', { name: 'Add filament' })).toBeNull();
  });

  it.each([
    ['an STL', 'Bracket.stl', true],
    ['a STEP', 'Bracket.step', true],
    ['a sliced 3MF', 'Bracket.gcode.3mf', true],
    ['an OBJ', 'Bracket.obj', false],
  ])('offers Add filament for %s: %s', async (_name, filename, shown) => {
    renderModal({ kind: 'libraryFile', id: 100, filename });
    await ready();
    expect(screen.queryByRole('button', { name: 'Add filament' }) !== null).toBe(shown);
  });

  it('caps at 16', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    for (let i = 0; i < 15; i++) await user.click(addButton());

    expect(filamentSelects()).toHaveLength(16);
    expect(addButton()).toBeDisabled();
    expect(screen.getByText('At most 16 filaments')).toBeDefined();
  });

  it('keeps added rows when the plate changes', async () => {
    const user = userEvent.setup();
    mockApi.getLibraryFilePlates.mockResolvedValue({
      file_id: 100,
      filename: 'Multi.3mf',
      is_multi_plate: true,
      plates: [1, 2].map((index) => ({
        index,
        name: `Plate ${index}`,
        objects: [`Part ${index}`],
        object_count: 1,
        has_thumbnail: false,
        thumbnail_url: null,
        print_time_seconds: 600,
        filament_used_grams: 10,
        filaments: [],
      })),
    });
    renderModal({ kind: 'libraryFile', id: 100, filename: 'Multi.3mf' });
    await user.click(await screen.findByRole('button', { name: /Plate 1.*Part 1/ }));
    await ready();

    await user.click(addButton());
    await user.selectOptions(filamentSelects()[1], 'cloud:F-PLA');

    // Slicing every plate is a different slot list for the same file.
    await user.click(await screen.findByRole('checkbox', { name: /Slice all 2 plates/i }));

    const rows = filamentSelects();
    expect(rows).toHaveLength(2);
    expect(rows[1].value).toBe('cloud:F-PLA');
  });

  it('names an added row by its picked profile in the loaded-spool picker', async () => {
    const user = userEvent.setup();
    mockApi.getSlicerLoadedSpools.mockResolvedValue({
      printers: [
        {
          id: 1,
          name: 'Farm X1C',
          model: 'X1C',
          ams: [
            {
              id: 0,
              is_ams_ht: false,
              trays: [
                {
                  ams_id: 0,
                  tray_id: 0,
                  tray_type: 'PLA',
                  tray_sub_brands: 'PLA Basic',
                  tray_color: 'FFFFFFFF',
                  tray_info_idx: 'GFA00',
                  exists: true,
                  state: 11,
                  saved_preset: null,
                },
              ],
            },
          ],
          external: [],
          external_holders: 1,
        },
      ],
    });
    renderModal();
    await ready();
    await user.click(addButton());
    await user.selectOptions(filamentSelects()[1], 'cloud:F-PLA');

    await user.click(within(screen.getByTestId('slice-filament-row-1')).getByRole('button', { name: /Pick/ }));

    const dialog = await screen.findByRole('dialog', { name: 'Loaded spools' });
    expect(within(dialog).getByText('Filament 2 (PLA)')).toBeDefined();
  });

  it('a printer change leaves an added row\'s profile alone', async () => {
    const user = userEvent.setup();
    mockApi.getSlicerPresets.mockResolvedValue({
      ...PRESETS,
      cloud: {
        ...PRESETS.cloud,
        printer: [
          { id: 'P1', name: 'X1C', source: 'cloud' },
          { id: 'P2', name: 'X1E', source: 'cloud' },
        ],
      },
    });
    renderModal();
    await ready();
    await user.click(addButton());
    await user.click(addButton());
    await user.selectOptions(filamentSelects()[1], 'cloud:F-SUP');

    const printer = screen.getByLabelText('Printer profile') as HTMLSelectElement;
    await user.selectOptions(printer, 'cloud:P2');

    await waitFor(() => expect(printer.value).toBe('cloud:P2'));
    expect(filamentSelects().map((r) => r.value)).toEqual(['cloud:F-PETG', 'cloud:F-SUP', 'cloud:F-PETG']);
  });

  it('applying a pipeline with more filaments adds rows', async () => {
    const user = userEvent.setup();
    mockApi.listSlicerPipelines.mockResolvedValue({
      pipelines: [
        {
          id: 7,
          name: 'PETG with PLA interface',
          description: null,
          printer_preset: { source: 'cloud', id: 'P1' },
          process_preset: { source: 'cloud', id: 'PR1' },
          filament_presets: [
            { source: 'cloud', id: 'F-PETG' },
            { source: 'cloud', id: 'F-PLA' },
            { source: 'cloud', id: 'F-SUP' },
          ],
          bed_type: null,
          filament_map: null,
          target_kind: 'printer_class',
          target_printer_id: null,
          target_model_class: null,
          fanout_strategy: 'max_parallel',
          created_by: null,
          created_at: '2026-06-27T00:00:00Z',
          updated_at: '2026-06-27T00:00:00Z',
        },
      ],
    });
    renderModal();
    await ready();
    await waitFor(() => expect((screen.getByLabelText(/Apply pipeline/i) as HTMLSelectElement).disabled).toBe(false));

    await user.selectOptions(screen.getByLabelText(/Apply pipeline/i), '7');

    const rows = filamentSelects();
    expect(rows.map((r) => r.value)).toEqual(['cloud:F-PETG', 'cloud:F-PLA', 'cloud:F-SUP']);
    expect(document.querySelectorAll('[data-added="true"]')).toHaveLength(2);

    await user.click(screen.getByRole('button', { name: /^Slice$/ }));
    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
    const [, body] = mockApi.sliceLibraryFile.mock.calls[0];
    expect(body.filament_presets).toHaveLength(3);
    // An added row with no color of its own takes slot 1's.
    expect(body.filament_colours).toEqual(['#000000', '#FFFFFF', '#000000']);
  });
});
