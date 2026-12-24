/**
 * The Slice dialog on a Bambu Studio mixed-color project (#3919).
 *
 * The mixes are printed from the physical filaments, so the dialog picks a
 * preset for each physical slot only and lists the mixes under them. An added
 * filament is a new physical slot after the project's own.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { SliceModal, type SliceSource } from '../../components/SliceModal';
import { SliceJobTrackerProvider } from '../../contexts/SliceJobTrackerContext';
import { api, type UnifiedPresetsResponse } from '../../api/client';
import { loadMixRecipes } from '../../utils/filamentMixer';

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

const PRESETS: UnifiedPresetsResponse = {
  orca_cloud: { printer: [], process: [], filament: [] },
  cloud: {
    printer: [{ id: 'P1', name: 'H3C', source: 'cloud' }],
    process: [{ id: 'PR1', name: '0.12mm', source: 'cloud' }],
    filament: [{ id: 'F-PLA', name: 'Cloud PLA', source: 'cloud', filament_type: 'PLA', filament_colour: '#FFFFFF' }],
  },
  local: { printer: [], process: [], filament: [] },
  standard: { printer: [], process: [], filament: [] },
  cloud_status: 'ok',
  orca_cloud_status: 'ok',
};

const COLOURS = ['#FFFFFF', '#0090DA', '#E24585', '#FCE300', '#000000'];
const PHYSICAL = COLOURS.map((color, i) => ({
  slot_id: i + 1,
  type: 'PLA',
  color,
  used_grams: 5,
  used_meters: 1,
  used_in_plate: true,
}));
const mix = (slot_id: number, components: number[], color: string) => ({
  slot_id,
  color,
  components,
  ratios: components.map(() => 1 / components.length),
  gradient: null,
  used_in_plate: true,
});
const MIXES = [mix(6, [2, 3], '#6F517D'), mix(7, [3, 4], '#D26251'), mix(8, [4, 2], '#7DB16A')];

const LIBRARY_3MF: SliceSource = { kind: 'libraryFile', id: 100, filename: 'Yacht.3mf' };

function renderModal() {
  return render(
    <SliceJobTrackerProvider>
      <SliceModal source={LIBRARY_3MF} onClose={vi.fn()} />
    </SliceJobTrackerProvider>,
  );
}

function filamentSelects(): HTMLSelectElement[] {
  return (screen.getAllByRole('combobox') as HTMLSelectElement[])
    .filter(
      (el) =>
        el.getAttribute('aria-label') !== 'Apply pipeline' &&
        !(el.getAttribute('aria-label') ?? '').startsWith('Nozzle'),
    )
    .slice(3);
}

async function ready() {
  await waitFor(() => expect(screen.getByText('H3C')).toBeDefined());
  await waitFor(() => expect(filamentSelects()[0].value).toBe('cloud:F-PLA'));
}

describe('SliceModal — mixed-color project (#3919)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.getSettings.mockResolvedValue({});
    mockApi.getSlicerPresets.mockResolvedValue(PRESETS);
    mockApi.getSlicerPresetValues.mockResolvedValue({ resolved: true, values: {}, reason: 'ok' });
    mockApi.getLibraryFilePlates.mockResolvedValue({ file_id: 100, filename: 'Yacht.3mf', is_multi_plate: false, plates: [] });
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Yacht.3mf',
      plate_id: 1,
      filaments: PHYSICAL,
      mixed_filaments: MIXES,
    });
    mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [] });
    mockApi.getSlicerLoadedSpools.mockResolvedValue({ printers: [] });
    mockApi.sliceLibraryFile.mockResolvedValue({ job_id: 42, status: 'pending', status_url: '/api/v1/slice-jobs/42' });
  });

  it('picks a preset for each physical slot and lists the mixes under them', async () => {
    renderModal();
    await ready();

    expect(filamentSelects()).toHaveLength(5);
    const rows = await screen.findAllByTestId(/^mix-row-/);
    expect(rows.map((r) => r.getAttribute('data-testid'))).toEqual(['mix-row-6', 'mix-row-7', 'mix-row-8']);
    expect(within(rows[0]).getAllByTestId('mix-part')).toHaveLength(2);
  });

  it('sends one preset per physical slot', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.click(screen.getByRole('button', { name: /^Slice$/ }));

    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
    const [, body] = mockApi.sliceLibraryFile.mock.calls[0];
    expect(body.filament_presets).toHaveLength(5);
    expect(body.filament_colours).toEqual(COLOURS);
  });

  it('adds a filament as the next physical slot', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.click(screen.getByRole('button', { name: 'Add filament' }));
    expect(filamentSelects()).toHaveLength(6);
    await user.click(screen.getByRole('button', { name: /^Slice$/ }));

    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
    const [, body] = mockApi.sliceLibraryFile.mock.calls[0];
    expect(body.filament_presets).toHaveLength(6);
    // The mixes still read from the five physical slots.
    expect(screen.getAllByTestId(/^mix-row-/)).toHaveLength(3);
  });

  it('lists every plate\'s mixes when slicing every plate', async () => {
    const user = userEvent.setup();
    const plate = (index: number, name: string, mixed_filaments: typeof MIXES) => ({
      index,
      name,
      objects: [name],
      has_thumbnail: false,
      thumbnail_url: null,
      print_time_seconds: null,
      filament_used_grams: null,
      filaments: [],
      mixed_filaments,
    });
    // As the backend answers: each plate lists its own mixes, and the
    // requirements are those of the plate picked (plate 1, with mix 6 only).
    mockApi.getLibraryFilePlates.mockResolvedValue({
      file_id: 100,
      filename: 'Yacht.3mf',
      is_multi_plate: true,
      plates: [plate(1, 'Hull', [MIXES[0]]), plate(2, 'Sail', [MIXES[1], MIXES[2]])],
    });
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Yacht.3mf',
      plate_id: 1,
      filaments: PHYSICAL.map((f) => ({ ...f, used_in_plate: f.slot_id <= 3 })),
      mixed_filaments: [MIXES[0]],
    });
    renderModal();

    await user.click(await screen.findByRole('button', { name: /Plate 1.*Hull/ }));
    await ready();
    expect(screen.getAllByTestId(/^mix-row-/)).toHaveLength(1);
    await user.click(await screen.findByRole('checkbox', { name: /Slice all 2 plates/i }));

    expect(screen.getAllByTestId(/^mix-row-/).map((r) => r.getAttribute('data-testid'))).toEqual([
      'mix-row-6',
      'mix-row-7',
      'mix-row-8',
    ]);
    await waitFor(() => expect(filamentSelects().every((s) => !s.disabled)).toBe(true));
  });

  describe('tuning a mix', () => {
    beforeEach(async () => {
      await loadMixRecipes();
    });

    async function slice(user: ReturnType<typeof userEvent.setup>) {
      await user.click(screen.getByRole('button', { name: /^Slice$/ }));
      await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
      return mockApi.sliceLibraryFile.mock.calls[0][1];
    }

    it('sends the edited mix only', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      await user.click(within(await screen.findByTestId('mix-row-6')).getByRole('button', { name: 'Tune' }));
      fireEvent.change(screen.getByRole('slider', { name: /Share of/ }), { target: { value: '40' } });

      // Before is the project's color, New the edited one.
      expect(screen.getByTestId('mix-before').style.background).toBe('rgb(111, 81, 125)');
      expect(screen.getByTestId('mix-after').style.background).toBe('rgb(123, 77, 119)');

      const body = await slice(user);
      expect(body.mixed_edits).toEqual([{ slot_id: 6, ratios: [0.4, 0.6], color: '#7B4D77' }]);
      expect(body.filament_presets).toHaveLength(5);
    });

    it('opens the editor as one panel with its mix, and closes it', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      await user.click(within(await screen.findByTestId('mix-row-6')).getByRole('button', { name: 'Tune' }));
      const panel = screen.getByTestId('mix-panel-6');
      expect(within(panel).getByTestId('mix-row-6')).toBeTruthy();
      expect(within(panel).getByTestId('mix-editor-6')).toBeTruthy();
      expect(panel.getAttribute('data-open')).toBe('true');

      // Opening another mix closes the first.
      await user.click(within(screen.getByTestId('mix-row-7')).getByRole('button', { name: 'Tune' }));
      expect(screen.queryByTestId('mix-editor-6')).toBeNull();
      await user.click(within(screen.getByTestId('mix-row-7')).getByRole('button', { name: 'Close' }));
      expect(screen.queryByTestId('mix-editor-7')).toBeNull();
      expect(screen.getByTestId('mix-panel-7').getAttribute('data-open')).toBe('false');
    });

    it('sends no edits for an untouched project', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      expect((await slice(user)).mixed_edits).toBeUndefined();
    });

    it('drops the edits when the dialog is closed', async () => {
      const user = userEvent.setup();
      const { unmount } = renderModal();
      await ready();
      await user.click(within(await screen.findByTestId('mix-row-6')).getByRole('button', { name: 'Tune' }));
      fireEvent.change(screen.getByRole('slider', { name: /Share of/ }), { target: { value: '40' } });
      unmount();

      renderModal();
      await ready();
      expect((await slice(user)).mixed_edits).toBeUndefined();
    });

    it('recolors a mix with the shares Studio reads from its own', async () => {
      const user = userEvent.setup();
      // Studio reads an empty list as equal shares and normalizes any other sum.
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
        file_id: 100,
        filename: 'Yacht.3mf',
        plate_id: 1,
        filaments: PHYSICAL,
        mixed_filaments: [{ ...MIXES[0], ratios: [] }, { ...MIXES[1], ratios: [0.3, 0.3] }],
      });
      renderModal();
      await ready();

      fireEvent.change(screen.getAllByLabelText('Filament colour')[2], { target: { value: '#ec008c' } });

      const edits = (await slice(user)).mixed_edits as Array<{ slot_id: number; ratios: number[] }>;
      expect(edits.map((e) => [e.slot_id, e.ratios])).toEqual([
        [6, [0.5, 0.5]],
        [7, [0.5, 0.5]],
      ]);
    });

    it('recolors an untouched mix when a component gets another color', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      // Slot 3 (#E24585) becomes the kit's magenta; mix 6 is slots 2 and 3, mix 8 is 4 and 2.
      fireEvent.change(screen.getAllByLabelText('Filament colour')[2], { target: { value: '#ec008c' } });

      const body = await slice(user);
      const edits = body.mixed_edits as Array<{ slot_id: number }>;
      expect(edits.map((e) => e.slot_id)).toEqual([6, 7]);
      expect(edits[0]).toEqual({ slot_id: 6, ratios: [0.5, 0.5], color: expect.stringMatching(/^#[0-9A-F]{6}$/) });
      const recolored = within(screen.getByTestId('mix-row-6')).getByTestId('mix-swatch').style.backgroundColor;
      expect(recolored).toMatch(/^rgb/);
      expect(recolored).not.toBe('rgb(111, 81, 125)');
    });
  });

  describe('gradient sublayers', () => {
    const GRADIENT = { ...mix(9, [2, 3], '#6F517D'), gradient: { start: 0.9, end: 0.1 } };
    const requirements = (extra: Record<string, unknown> = {}) => ({
      file_id: 100,
      filename: 'Yacht.3mf',
      plate_id: 1,
      filaments: PHYSICAL,
      mixed_filaments: [...MIXES, GRADIENT],
      ...extra,
    });
    const sublayer = (value: string) =>
      mockApi.getSlicerPresetValues.mockResolvedValue({
        resolved: true,
        values: { enable_mixed_color_sublayer: value },
        reason: 'ok',
      });

    it('warns that gradients print as stripes, and turns sublayers on', async () => {
      const user = userEvent.setup();
      sublayer('0');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(requirements());
      renderModal();
      await ready();

      const note = await screen.findByText(/alternating 50\/50 layers/);
      expect(note.closest('[role="alert"]')).not.toBeNull();
      // Above the mixes, where it is seen, not under a long list of them.
      const grid = screen.getByTestId('mix-grid');
      expect(note.compareDocumentPosition(grid) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      await user.click(screen.getByRole('button', { name: 'Turn it on' }));
      await waitFor(() => expect(screen.queryByText(/alternating 50\/50 layers/)).toBeNull());

      await user.click(screen.getByRole('button', { name: /^Slice$/ }));
      await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
      expect(mockApi.sliceLibraryFile.mock.calls[0][1].process_overrides).toMatchObject({
        enable_mixed_color_sublayer: '1',
      });
    });

    const fileSublayer = (value: string) =>
      mockApi.getLibraryFilePlates.mockResolvedValue({
        file_id: 100,
        filename: 'Yacht.3mf',
        is_multi_plate: false,
        plates: [],
        design_overrides: [
          { key: 'enable_mixed_color_sublayer', value, printer_coupled: false, preset_defining: false },
        ],
      });

    it("takes the file's sublayer setting, ticked, so the dialog shows what the slicer keeps", async () => {
      const user = userEvent.setup();
      sublayer('0');
      fileSublayer('1');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(requirements());
      renderModal();
      await ready();
      await screen.findByTestId('mix-row-9');

      expect(screen.queryByText(/alternating 50\/50 layers/)).toBeNull();
      await user.click(screen.getByRole('button', { name: /^Slice$/ }));
      await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
      const body = mockApi.sliceLibraryFile.mock.calls[0][1];
      expect(body.design_overrides).toEqual(['enable_mixed_color_sublayer']);
      expect(body.process_overrides?.enable_mixed_color_sublayer).toBeUndefined();
    });

    it("unticking the file's sublayer setting turns sublayers off, and says so", async () => {
      const user = userEvent.setup();
      sublayer('0');
      fileSublayer('1');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(requirements());
      renderModal();
      await ready();
      await screen.findByTestId('mix-row-9');

      await user.click(await screen.findByRole('button', { name: /Process settings/ }));
      await screen.findByPlaceholderText('Search settings');
      await user.click(screen.getByRole('button', { name: 'Advanced' }));
      await user.type(screen.getByPlaceholderText('Search settings'), 'Mixed-color sublayer');
      const tick = await screen.findByRole('checkbox', { name: /source file's value for Mixed-color sublayer/ });
      expect((tick as HTMLInputElement).checked).toBe(true);
      await user.click(tick);

      expect(await screen.findByText(/alternating 50\/50 layers/)).toBeTruthy();
      await user.click(screen.getByRole('button', { name: /^Slice$/ }));
      await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
      const body = mockApi.sliceLibraryFile.mock.calls[0][1];
      expect(body.design_overrides).toEqual([]);
      // The slicer keeps a project's own value unless it is told otherwise.
      expect(body.process_overrides).toMatchObject({ enable_mixed_color_sublayer: '0' });
    });

    it('says nothing when sublayers are on, or no gradient is used', async () => {
      sublayer('1');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(requirements());
      const { unmount } = renderModal();
      await ready();
      await screen.findByTestId('mix-row-9');
      expect(screen.queryByText(/alternating 50\/50 layers/)).toBeNull();
      unmount();

      sublayer('0');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(
        requirements({ mixed_filaments: [...MIXES, { ...GRADIENT, used_in_plate: false }] }),
      );
      renderModal();
      await ready();
      await screen.findByTestId('mix-row-9');
      expect(screen.queryByText(/alternating 50\/50 layers/)).toBeNull();
    });

    it('warns about variable layer height with sublayers on', async () => {
      sublayer('1');
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue(requirements({ variable_layer_height: true }));
      renderModal();
      await ready();

      expect(await screen.findByText(/variable layer height may affect print quality/)).toBeDefined();
    });
  });

  it('cannot slice a mixed project with OrcaSlicer', async () => {
    mockApi.getSettings.mockResolvedValue({ preferred_slicer: 'orcaslicer' });
    renderModal();
    await ready();

    expect(await screen.findByText(/OrcaSlicer can't slice mixed-color filaments/)).toBeDefined();
    expect((screen.getByRole('button', { name: /^Slice$/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('button', { name: 'Tune' })).toBeNull();
  });

  it('cannot slice any plate of a mixed project with OrcaSlicer', async () => {
    // The backend refuses the whole project: plate 1 prints no mix, plate 2 does.
    mockApi.getSettings.mockResolvedValue({ preferred_slicer: 'orcaslicer' });
    mockApi.getLibraryFilePlates.mockResolvedValue({
      file_id: 100,
      filename: 'Yacht.3mf',
      is_multi_plate: false,
      plates: [],
      has_mixed_filaments: true,
    });
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Yacht.3mf',
      plate_id: 1,
      filaments: PHYSICAL,
      mixed_filaments: [],
    });
    renderModal();
    await ready();

    expect(await screen.findByText(/OrcaSlicer can't slice mixed-color filaments/)).toBeDefined();
    expect((screen.getByRole('button', { name: /^Slice$/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  describe("with the file's built-in settings", () => {
    const GRADIENT = { ...mix(9, [2, 3], '#6F517D'), gradient: { start: 0.9, end: 0.1 } };

    beforeEach(async () => {
      await loadMixRecipes();
      // The embedded printer matches the picked one, so the toggle is offered.
      mockApi.getLibraryFilePlates.mockResolvedValue({
        file_id: 100,
        filename: 'Yacht.3mf',
        is_multi_plate: false,
        plates: [],
        embedded_printer: 'H3C',
        embedded_process: '0.12mm',
      });
    });

    async function useFileSettings(user: ReturnType<typeof userEvent.setup>) {
      await user.click(await screen.findByLabelText(/Use the file's built-in settings/));
    }

    it('offers no sublayer button, which would set an override embedded mode never sends', async () => {
      const user = userEvent.setup();
      mockApi.getSlicerPresetValues.mockResolvedValue({
        resolved: true,
        values: { enable_mixed_color_sublayer: '0' },
        reason: 'ok',
      });
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
        file_id: 100,
        filename: 'Yacht.3mf',
        plate_id: 1,
        filaments: PHYSICAL,
        mixed_filaments: [...MIXES, GRADIENT],
      });
      renderModal();
      await ready();
      // Turned on before switching: the note comes back, since the file decides.
      await user.click(await screen.findByRole('button', { name: 'Turn it on' }));
      expect(screen.queryByText(/alternating 50\/50 layers/)).toBeNull();

      await useFileSettings(user);

      expect(await screen.findByText(/alternating 50\/50 layers/)).toBeDefined();
      expect(screen.queryByRole('button', { name: 'Turn it on' })).toBeNull();
    });

    it("sends the user's own mix edits only, colored from the project's filaments", async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      // A recolor: slot 3 is in mixes 6 and 7, but embedded mode ignores it.
      fireEvent.change(screen.getAllByLabelText('Filament colour')[2], { target: { value: '#ec008c' } });
      await user.click(within(await screen.findByTestId('mix-row-6')).getByRole('button', { name: 'Tune' }));
      fireEvent.change(screen.getByRole('slider', { name: /Share of/ }), { target: { value: '40' } });
      await useFileSettings(user);

      await user.click(screen.getByRole('button', { name: /^Slice$/ }));
      await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
      const body = mockApi.sliceLibraryFile.mock.calls[0][1];
      expect(body.use_embedded_settings).toBe(true);
      // The same color as the edit gets with the project's own Magenta.
      expect(body.mixed_edits).toEqual([{ slot_id: 6, ratios: [0.4, 0.6], color: '#7B4D77' }]);
    });
  });
});
