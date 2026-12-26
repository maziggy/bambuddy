/**
 * Filament settings per slot in the Slice dialog (#3878).
 *
 * A filament no system preset describes (a TPU at 260 °C, flow 0.58, no
 * retraction) can be sliced for another printer by setting those values per
 * slot, typed or carried from the file's own filament. The request carries
 * them as `filament_setting_overrides`, and leaves the field out when nothing
 * is set.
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

const PRESETS: UnifiedPresetsResponse = {
  orca_cloud: { printer: [], process: [], filament: [] },
  cloud: {
    printer: [{ id: 'P1', name: 'X1C', source: 'cloud' }],
    process: [{ id: 'PR1', name: '0.20mm', source: 'cloud' }],
    filament: [
      { id: 'F-PLA', name: 'Cloud PLA White', source: 'cloud', filament_type: 'PLA', filament_colour: '#FFFFFF' },
      { id: 'F-TPU', name: 'Cloud TPU Black', source: 'cloud', filament_type: 'TPU', filament_colour: '#000000' },
    ],
  },
  local: { printer: [], process: [], filament: [] },
  standard: { printer: [], process: [], filament: [] },
  cloud_status: 'ok',
  orca_cloud_status: 'ok',
};

const slot = (slot_id: number, type: string, color: string) => ({
  slot_id,
  type,
  color,
  used_grams: 10,
  used_meters: 3,
  used_in_plate: true,
});

const LIBRARY_3MF: SliceSource = { kind: 'libraryFile', id: 100, filename: 'Gasket.3mf' };

function plates(extra: Record<string, unknown> = {}) {
  return { file_id: 100, filename: 'Gasket.3mf', is_multi_plate: false, plates: [], ...extra };
}

function renderModal() {
  return render(
    <SliceJobTrackerProvider>
      <SliceModal source={LIBRARY_3MF} onClose={vi.fn()} />
    </SliceJobTrackerProvider>,
  );
}

async function ready() {
  await waitFor(() => expect(screen.getByText('X1C')).toBeDefined());
  await waitFor(() => expect(screen.getByRole('button', { name: /^Slice$/ })).toBeEnabled());
}

/** The settings button on a filament row. */
const toggleOf = (index: number) =>
  within(screen.getByTestId(`slice-filament-row-${index}`)).getByTestId('slice-filament-settings-toggle');

/** Open the slot's settings under its row, and return them. */
async function openSlot(user: ReturnType<typeof userEvent.setup>, index: number) {
  const toggle = toggleOf(index);
  if (toggle.getAttribute('aria-expanded') !== 'true') await user.click(toggle);
  return within(screen.getByTestId(`slice-filament-row-${index}`)).getByTestId(`slice-filament-settings-${index}`);
}

const field = (section: HTMLElement, name: string) =>
  within(section).getByRole('textbox', { name: new RegExp(`^${name}:`) }) as HTMLInputElement;

async function submittedBody(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: /^Slice$/ }));
  await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalledTimes(1));
  return mockApi.sliceLibraryFile.mock.calls[0][1];
}

describe('SliceModal — filament settings (#3878)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.getSlicerPresets.mockResolvedValue(PRESETS);
    mockApi.getSlicerPresetValues.mockResolvedValue({ resolved: true, values: {}, reason: 'ok' });
    mockApi.getLibraryFilePlates.mockResolvedValue(plates());
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Gasket.3mf',
      plate_id: 1,
      filaments: [slot(1, 'PLA', '#FFFFFF'), slot(2, 'TPU', '#000000')],
    });
    mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [] });
    mockApi.getSlicerLoadedSpools.mockResolvedValue({ printers: [] });
    mockApi.sliceLibraryFile.mockResolvedValue({ job_id: 42, status: 'pending', status_url: '/api/v1/slice-jobs/42' });
  });

  it('leaves the field out when nothing is set', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();
    // Unfolding a slot is not setting anything.
    await openSlot(user, 1);

    const body = await submittedBody(user);
    expect(body).not.toHaveProperty('filament_setting_overrides');
  });

  it('sends what is typed, in the slot it was typed in', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    const tpu = await openSlot(user, 1);
    await user.type(field(tpu, 'Nozzle temperature'), '260');
    await user.type(field(tpu, 'Flow ratio'), '0.58');
    await user.type(field(tpu, 'Retraction length'), '0');
    await user.type(field(tpu, 'Max volumetric speed'), '3.2');

    const body = await submittedBody(user);
    expect(body.filament_setting_overrides).toEqual([
      {},
      {
        nozzle_temperature: '260',
        filament_flow_ratio: '0.58',
        filament_retraction_length: '0',
        filament_max_volumetric_speed: '3.2',
      },
    ]);
  });

  it('drops the slots after the last one with a setting', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    const pla = await openSlot(user, 0);
    await user.type(field(pla, 'Nozzle temperature, first layer'), '215');

    const body = await submittedBody(user);
    expect(body.filament_setting_overrides).toEqual([{ nozzle_temperature_initial_layer: '215' }]);
  });

  it('a field cleared again sends nothing', async () => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    const tpu = await openSlot(user, 1);
    await user.type(field(tpu, 'Nozzle temperature'), '260');
    await user.click(within(tpu).getByRole('button', { name: 'Reset to default: Nozzle temperature' }));
    expect(field(tpu, 'Nozzle temperature').value).toBe('');

    const body = await submittedBody(user);
    expect(body).not.toHaveProperty('filament_setting_overrides');
  });

  describe("the file's own filament settings", () => {
    beforeEach(() => {
      mockApi.getLibraryFilePlates.mockResolvedValue(
        plates({
          design_filament_setting_overrides: [
            {},
            { nozzle_temperature: '260', filament_flow_ratio: '0.58' },
          ],
        }),
      );
    });

    it('are offered for the slot that changed them, unticked', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const pla = await openSlot(user, 0);
      expect(within(pla).queryByRole('checkbox')).toBeNull();
      const tpu = await openSlot(user, 1);
      const useFile = within(tpu).getByRole('checkbox', { name: /Use the file's filament settings \(2\)/ });
      expect(useFile).not.toBeChecked();

      const body = await submittedBody(user);
      expect(body).not.toHaveProperty('filament_setting_overrides');
    });

    it('ticked, only their keys are sent, as design_overrides sends the process ones', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));
      expect(field(tpu, 'Nozzle temperature').value).toBe('260');

      const body = await submittedBody(user);
      // The backend reads the values from the file.
      expect(body.design_filament_setting_keys).toEqual([[], ['nozzle_temperature', 'filament_flow_ratio']]);
      expect(body).not.toHaveProperty('filament_setting_overrides');
    });

    it('an emptied field shows and sends the ticked file value', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));
      const temperature = field(tpu, 'Nozzle temperature');
      await user.clear(temperature);

      expect(temperature.value).toBe('');
      // Not "From preset": the file's value is the one the slice uses.
      expect(temperature.placeholder).toBe('260');
      const body = await submittedBody(user);
      expect(body.design_filament_setting_keys).toEqual([[], ['nozzle_temperature', 'filament_flow_ratio']]);
      expect(body).not.toHaveProperty('filament_setting_overrides');
    });

    it('a blank field counts as empty and shows the ticked file value', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));
      const temperature = field(tpu, 'Nozzle temperature');
      await user.clear(temperature);
      await user.type(temperature, '   ');

      expect(temperature.value).toBe('');
      expect(temperature.placeholder).toBe('260');
      const body = await submittedBody(user);
      expect(body).not.toHaveProperty('filament_setting_overrides');
    });

    it('an untouched field without a file value says it is the preset', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      expect(field(tpu, 'Nozzle temperature').placeholder).toBe('From preset');
    });

    it('a typed value wins over the file', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));
      const temperature = field(tpu, 'Nozzle temperature');
      await user.clear(temperature);
      await user.type(temperature, '245');
      await user.type(field(tpu, 'Max volumetric speed'), '3.6');

      const body = await submittedBody(user);
      expect(body.design_filament_setting_keys).toEqual([[], ['nozzle_temperature', 'filament_flow_ratio']]);
      // Typed values travel apart and win on the backend.
      expect(body.filament_setting_overrides).toEqual([
        {},
        { nozzle_temperature: '245', filament_max_volumetric_speed: '3.6' },
      ]);
    });

    it('one setting can be ticked on its own', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's Flow ratio \(0\.58\)/ }));

      const body = await submittedBody(user);
      expect(body.design_filament_setting_keys).toEqual([[], ['filament_flow_ratio']]);
      expect(body).not.toHaveProperty('filament_setting_overrides');
    });
  });

  it.each([
    ['Nozzle temperature', '900', 'From 165 to 360'],
    ['Nozzle temperature', '150', 'From 165 to 360'],
    ['Nozzle temperature', '2_20', 'Enter a number'],
    ['Nozzle temperature', '260.5', 'Enter a whole number'],
    ['Flow ratio', '0', 'More than 0, up to 2'],
    ['Retraction length', 'abc', 'Enter a number'],
    ['Max volumetric speed', '0x10', 'Enter a number'],
  ])('%s of %s is refused before it is sent: %s', async (name, value, message) => {
    const user = userEvent.setup();
    renderModal();
    await ready();

    const tpu = await openSlot(user, 1);
    await user.type(field(tpu, name), value);

    expect(within(tpu).getByRole('alert').textContent).toBe(message);
    expect(field(tpu, name)).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: /^Slice$/ })).toBeDisabled();

    await user.clear(field(tpu, name));
    expect(within(tpu).queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: /^Slice$/ })).toBeEnabled();
  });

  it('an added slot (#3826) has its own settings, at its own index', async () => {
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Gasket.3mf',
      plate_id: 1,
      filaments: [slot(1, 'PLA', '#FFFFFF')],
    });
    mockApi.getLibraryFilePlates.mockResolvedValue(
      plates({ design_filament_setting_overrides: [{ nozzle_temperature: '230' }] }),
    );
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.click(screen.getByRole('button', { name: 'Add filament' }));
    const added = await openSlot(user, 1);
    // The added slot has no filament in the file to carry settings from.
    expect(within(added).queryByRole('checkbox')).toBeNull();
    await user.type(field(added, 'Nozzle temperature'), '250');

    const body = await submittedBody(user);
    expect(body.filament_presets).toHaveLength(2);
    expect(body.filament_setting_overrides).toEqual([{}, { nozzle_temperature: '250' }]);
  });

  it('removing an added slot drops its settings', async () => {
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Gasket.3mf',
      plate_id: 1,
      filaments: [slot(1, 'PLA', '#FFFFFF')],
    });
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.click(screen.getByRole('button', { name: 'Add filament' }));
    await user.type(field(await openSlot(user, 1), 'Nozzle temperature'), '250');
    await user.click(screen.getByRole('button', { name: 'Remove filament' }));
    // Added again, the slot starts from its preset.
    await user.click(screen.getByRole('button', { name: 'Add filament' }));
    // Closed, like any slot that was never opened.
    expect(screen.queryByTestId('slice-filament-settings-1')).toBeNull();
    expect(field(await openSlot(user, 1), 'Nozzle temperature').value).toBe('');

    const body = await submittedBody(user);
    expect(body).not.toHaveProperty('filament_setting_overrides');
  });

  it('switching "Slice all plates" clears the values, like a new slot list', async () => {
    mockApi.getLibraryFilePlates.mockResolvedValue({
      ...plates({ is_multi_plate: true, design_filament_setting_overrides: [{}, { nozzle_temperature: '260' }] }),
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
    const user = userEvent.setup();
    renderModal();
    await user.click(await screen.findByRole('button', { name: /Plate 1.*Part 1/ }));
    await ready();

    const tpu = await openSlot(user, 1);
    await user.type(field(tpu, 'Flow ratio'), '0.6');
    await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));

    await user.click(await screen.findByRole('checkbox', { name: /Slice all 2 plates/i }));

    const again = await openSlot(user, 1);
    expect(field(again, 'Flow ratio').value).toBe('');
    expect(within(again).getByRole('checkbox', { name: /Use the file's filament settings/ })).not.toBeChecked();
    await user.click(screen.getByRole('button', { name: /Slice all 2 plates/i }));
    await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalled());
    const body = mockApi.sliceLibraryFile.mock.calls[0][1];
    expect(body).not.toHaveProperty('filament_setting_overrides');
    expect(body).not.toHaveProperty('design_filament_setting_keys');
  });

  it('is not sent with the file\'s own settings', async () => {
    mockApi.getLibraryFilePlates.mockResolvedValue(plates({ embedded_printer: 'X1C', embedded_process: '0.20mm' }));
    const user = userEvent.setup();
    renderModal();
    await ready();

    await user.type(field(await openSlot(user, 1), 'Nozzle temperature'), '260');
    await user.click(await screen.findByLabelText(/Use the file's built-in settings/));
    expect(field(await openSlot(user, 1), 'Nozzle temperature')).toBeDisabled();
    expect(
      within(screen.getByTestId('slice-filament-settings-1')).getByText(/file's built-in settings/i),
    ).toBeInTheDocument();

    const body = await submittedBody(user);
    expect(body.use_embedded_settings).toBe(true);
    expect(body).not.toHaveProperty('filament_setting_overrides');
  });

  describe('the settings button on each filament row', () => {
    it('opens only its own slot, under its row, and closes it again', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      expect(screen.queryByTestId('slice-filament-settings-0')).toBeNull();
      expect(screen.queryByTestId('slice-filament-settings-1')).toBeNull();
      expect(toggleOf(1)).toHaveAttribute('aria-label', 'Filament settings: Filament 2 (TPU)');

      await user.click(toggleOf(1));
      expect(toggleOf(1)).toHaveAttribute('aria-expanded', 'true');
      expect(
        within(screen.getByTestId('slice-filament-row-1')).getByTestId('slice-filament-settings-1'),
      ).toBeInTheDocument();
      expect(screen.queryByTestId('slice-filament-settings-0')).toBeNull();

      await user.click(toggleOf(1));
      expect(screen.queryByTestId('slice-filament-settings-1')).toBeNull();
    });

    it('shows how many settings the slot changes, also when closed', async () => {
      mockApi.getLibraryFilePlates.mockResolvedValue(
        plates({ design_filament_setting_overrides: [{}, { nozzle_temperature: '260', filament_flow_ratio: '0.58' }] }),
      );
      const user = userEvent.setup();
      renderModal();
      await ready();
      expect(within(toggleOf(1)).queryByTestId('slice-filament-settings-count')).toBeNull();

      const tpu = await openSlot(user, 1);
      await user.click(within(tpu).getByRole('checkbox', { name: /Use the file's filament settings/ }));
      await user.type(field(tpu, 'Max volumetric speed'), '3.2');
      await user.click(toggleOf(1));

      expect(within(toggleOf(1)).getByTestId('slice-filament-settings-count').textContent).toBe('3');
      expect(within(toggleOf(0)).queryByTestId('slice-filament-settings-count')).toBeNull();
    });

    it('marks a closed slot whose value holds up the slice', async () => {
      const user = userEvent.setup();
      renderModal();
      await ready();

      await user.type(field(await openSlot(user, 1), 'Nozzle temperature'), '900');
      await user.click(toggleOf(1));

      expect(screen.getByRole('button', { name: /^Slice$/ })).toBeDisabled();
      expect(within(toggleOf(1)).getByTestId('slice-filament-settings-count').textContent).toBe('!');
    });

    it('a slot the plate does not print with has no button', async () => {
      mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
        file_id: 100,
        filename: 'Gasket.3mf',
        plate_id: 1,
        filaments: [slot(1, 'PLA', '#FFFFFF'), { ...slot(2, 'TPU', '#000000'), used_in_plate: false }],
      });
      renderModal();
      await ready();

      expect(toggleOf(0)).toBeInTheDocument();
      expect(
        within(screen.getByTestId('slice-filament-row-1')).queryByTestId('slice-filament-settings-toggle'),
      ).toBeNull();
    });
  });
});
