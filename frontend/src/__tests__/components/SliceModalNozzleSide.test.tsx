/**
 * The Slice dialog's nozzle side per filament (#3814).
 *
 * An H2D can carry two nozzle sizes, and the slicer printed every filament
 * from the left nozzle, so a 0.4 profile on an H2D with 0.2 on the left came
 * out as 0.4 G-code for the 0.2 nozzle. The dialog now shows where each
 * filament prints (Auto follows the profile's nozzle size), lets the user pick
 * Left or Right, warns when the side's nozzle is another size, and keeps the
 * choice in a pipeline.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { SliceModal } from '../../components/SliceModal';
import { SliceJobTrackerProvider } from '../../contexts/SliceJobTrackerContext';
import { api, type LoadedSpoolPrinter, type SlicerPipeline, type UnifiedPresetsResponse } from '../../api/client';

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
    getArchiveCapabilities: vi.fn().mockResolvedValue({ has_source: true }),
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

const H2D_04 = 'Bambu Lab H2D 0.4 nozzle';
const PLA = 'Bambu PLA Basic @BBL H2D';

function presets(printer: string): UnifiedPresetsResponse {
  const empty = { printer: [], process: [], filament: [] };
  return {
    orca_cloud: empty,
    cloud: empty,
    local: empty,
    standard: {
      printer: [{ id: printer, name: printer, source: 'standard' }],
      process: [{ id: '0.20mm Standard @BBL H2D', name: '0.20mm Standard @BBL H2D', source: 'standard' }],
      filament: [{ id: PLA, name: PLA, source: 'standard', filament_type: 'PLA' }],
    },
    cloud_status: 'ok',
    orca_cloud_status: 'ok',
  };
}

// MQTT extruder id 1 is the left nozzle, 0 the right one.
function h2d(
  name: string,
  left: string,
  right: string,
  leftFlow = 'Standard',
  rightFlow = 'High Flow',
  id = name.length,
): LoadedSpoolPrinter {
  return {
    id,
    name,
    model: 'H2D',
    ams: [],
    external: [],
    external_holders: 2,
    nozzles: [
      { extruder_id: 0, diameter: right, flow: rightFlow },
      { extruder_id: 1, diameter: left, flow: leftFlow },
    ],
  };
}

function pipeline(filament_map: SlicerPipeline['filament_map']): SlicerPipeline {
  return {
    id: 5,
    name: 'Right side',
    description: null,
    printer_preset: { source: 'standard', id: H2D_04 },
    process_preset: { source: 'standard', id: '0.20mm Standard @BBL H2D' },
    filament_presets: [{ source: 'standard', id: PLA }],
    bed_type: null,
    filament_map,
    target_kind: 'printer_class',
    target_printer_id: null,
    target_model_class: null,
    fanout_strategy: 'max_parallel',
    created_by: null,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
  };
}

function setup(online: LoadedSpoolPrinter[], printer = H2D_04, archivePrinterId?: number) {
  mockApi.getSlicerPresets.mockResolvedValue(presets(printer));
  mockApi.getSlicerLoadedSpools.mockResolvedValue({ printers: online });
  const source =
    archivePrinterId === undefined
      ? ({ kind: 'libraryFile', id: 100, filename: 'Cube.stl' } as const)
      : ({ kind: 'archive', id: 100, filename: 'Cube.stl', printerId: archivePrinterId } as const);
  render(
    <SliceJobTrackerProvider>
      <SliceModal source={source} onClose={vi.fn()} />
    </SliceJobTrackerProvider>,
  );
}

async function slice(): Promise<Record<string, unknown>> {
  await waitFor(() => expect(screen.getByRole('button', { name: /^Slice$/ })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: /^Slice$/ }));
  await waitFor(() => expect(mockApi.sliceLibraryFile).toHaveBeenCalled());
  return mockApi.sliceLibraryFile.mock.calls[0][1] as Record<string, unknown>;
}

const sideSelect = () => screen.findByLabelText(/^Nozzle: /) as Promise<HTMLSelectElement>;

describe('SliceModal — nozzle side per filament (#3814)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.getSlicerPresetValues.mockResolvedValue({ resolved: true, values: {}, reason: 'ok' });
    mockApi.getSlicerPrinterModels.mockResolvedValue({ 'Bambu Lab H2D': 'H2D', 'Bambu Lab H2C': 'H2C' });
    mockApi.getLibraryFilePlates.mockResolvedValue({ file_id: 100, filename: 'Cube.stl', plates: [], is_multi_plate: false });
    mockApi.getLibraryFileFilamentRequirements.mockResolvedValue({
      file_id: 100,
      filename: 'Cube.stl',
      plate_id: 1,
      filaments: [{ slot_id: 1, type: 'PLA', color: '#FF0000', used_grams: 1, used_meters: 1 }],
    });
    mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [] });
    mockApi.createSlicerPipeline.mockResolvedValue(pipeline(null));
    mockApi.sliceLibraryFile.mockResolvedValue({ job_id: 1, status: 'pending', status_url: '/api/v1/slice-jobs/1' });
  });

  it('shows Auto going to the right nozzle on the report H2D and leaves the side to the backend', async () => {
    setup([h2d('Farm H2D', '0.2', '0.4')]);
    const select = await sideSelect();
    await waitFor(() => expect(select.selectedOptions[0].textContent).toBe('Auto: Right · 0.4 mm'));
    expect(screen.queryByRole('alert')).toBeNull();
    const body = await slice();
    expect(body).not.toHaveProperty('filament_map');
    // The flow is read from the right nozzle alone; the left one keeps its own.
    expect(body.nozzle_volume_type).toEqual(['Standard', 'High Flow']);
  });

  it('warns and sends the side when the user picks the nozzle of another size', async () => {
    setup([h2d('Farm H2D', '0.2', '0.4')]);
    const select = await sideSelect();
    await waitFor(() => expect(select.options[1].textContent).toBe('Left · 0.2 mm'));
    fireEvent.change(select, { target: { value: '1' } });
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Left: Farm H2D has a 0.2 mm nozzle there, the printer profile is for 0.4 mm.',
    );
    const body = await slice();
    expect(body.filament_map).toEqual([1]);
    // The left nozzle is not the profile's size, so no printer can say its flow.
    expect(body).not.toHaveProperty('nozzle_volume_type');
  });

  it('sends a right pick on a printer whose nozzles both fit', async () => {
    setup([h2d('Farm H2D', '0.4', '0.4')]);
    const select = await sideSelect();
    await waitFor(() => expect(select.selectedOptions[0].textContent).toBe('Auto: Left · 0.4 mm'));
    fireEvent.change(select, { target: { value: '2' } });
    expect(screen.queryByRole('alert')).toBeNull();
    expect((await slice()).filament_map).toEqual([2]);
  });

  it('keeps a picked side when a filament is added (#3826)', async () => {
    setup([h2d('Farm H2D', '0.4', '0.4')]);
    const select = await sideSelect();
    await waitFor(() => expect(select.selectedOptions[0].textContent).toBe('Auto: Left · 0.4 mm'));
    fireEvent.change(select, { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add filament' }));
    await waitFor(() => expect(screen.getAllByLabelText(/^Nozzle: /)).toHaveLength(2));
    const [first, added] = screen.getAllByLabelText(/^Nozzle: /) as HTMLSelectElement[];
    expect(first.value).toBe('2');
    expect(added.value).toBe('0');
    expect((await slice()).filament_map).toEqual([2, 0]);
  });

  it('warns on Auto when neither nozzle is the size', async () => {
    setup([h2d('Farm H2D', '0.2', '0.6')]);
    expect(await screen.findByRole('alert')).toHaveTextContent('Left: Farm H2D has a 0.2 mm nozzle there');
  });

  it('names no side for Auto when the printers disagree, and warns for the one that cannot print it', async () => {
    setup([h2d('A-H2D', '0.2', '0.4'), h2d('B-H2D', '0.4', '0.2')]);
    const select = await sideSelect();
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Left: A-H2D has a 0.2 mm nozzle there'));
    expect(select.selectedOptions[0].textContent).toBe('Auto');
    expect([...select.options].map((o) => o.textContent)).toEqual(['Auto', 'Left', 'Right']);
  });

  it('reads the archive’s own printer for a re-slice', async () => {
    // "A-H2D" sorts first, but the archive printed on "Z-H2D" (id 5).
    mockApi.getArchivePlates.mockResolvedValue({ archive_id: 100, filename: 'Cube.stl', plates: [], is_multi_plate: false });
    mockApi.getArchiveFilamentRequirements.mockResolvedValue({
      archive_id: 100,
      filename: 'Cube.stl',
      plate_id: 1,
      filaments: [{ slot_id: 1, type: 'PLA', color: '#FF0000', used_grams: 1, used_meters: 1 }],
    });
    setup(
      [h2d('A-H2D', '0.4', '0.4', 'Standard', 'High Flow', 4), h2d('Z-H2D', '0.2', '0.4', 'Standard', 'High Flow', 5)],
      H2D_04,
      5,
    );
    const select = await sideSelect();
    await waitFor(() => expect(select.selectedOptions[0].textContent).toBe('Auto: Right · 0.4 mm'));
  });

  it('offers plain sides without a printer online', async () => {
    setup([]);
    const select = await sideSelect();
    expect([...select.options].map((o) => o.textContent)).toEqual(['Auto', 'Left', 'Right']);
  });

  it('presets the H2C flow from its fixed hotend and its whole rack', async () => {
    const rack = (flow2: string) => [
      { extruder_id: 0, diameter: '0.4', flow: 'High Flow' },
      { extruder_id: 0, diameter: '0.4', flow: flow2 },
      { extruder_id: 0, diameter: '0.6', flow: 'Standard' },
    ];
    const h2c = (flow2: string): LoadedSpoolPrinter => ({
      ...h2d('H2C-1', '0.4', '0.4', 'High Flow', 'Standard'),
      model: 'H2C',
      rack: rack(flow2),
    });
    setup([h2c('High Flow')], 'Bambu Lab H2C 0.4 nozzle');
    await waitFor(() => expect(screen.getByText('As fitted on H2C-1')).toBeInTheDocument());
    expect((await slice()).nozzle_volume_type).toEqual(['High Flow', 'High Flow']);
  });

  it('presets no H2C flow when its rack mixes flows at the size', async () => {
    setup(
      [
        {
          ...h2d('H2C-1', '0.4', '0.4', 'High Flow', 'High Flow'),
          model: 'H2C',
          rack: [
            { extruder_id: 0, diameter: '0.4', flow: 'High Flow' },
            { extruder_id: 0, diameter: '0.4', flow: 'Standard' },
          ],
        },
      ],
      'Bambu Lab H2C 0.4 nozzle',
    );
    await waitFor(() => expect(screen.getByRole('button', { name: /^Slice$/ })).toBeEnabled());
    expect(screen.queryByText('As fitted on H2C-1')).toBeNull();
    expect(await slice()).not.toHaveProperty('nozzle_volume_type');
  });

  it('offers no side on a nozzle rack', async () => {
    setup([], 'Bambu Lab H2C 0.4 nozzle');
    await waitFor(() => expect(screen.getByRole('button', { name: /^Slice$/ })).toBeEnabled());
    expect(screen.queryByTestId('slice-nozzle-side-0')).toBeNull();
  });

  it('applies a pipeline’s side and saves the side with a new pipeline', async () => {
    mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [pipeline([2])] });
    setup([h2d('Farm H2D', '0.4', '0.4')]);
    const apply = (await screen.findByLabelText('Apply pipeline')) as HTMLSelectElement;
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.change(apply, { target: { value: '5' } });
    const select = await sideSelect();
    await waitFor(() => expect(select.value).toBe('2'));

    fireEvent.click(screen.getByRole('button', { name: 'Save as pipeline' }));
    fireEvent.change(screen.getByLabelText('New pipeline name'), { target: { value: 'Mine' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockApi.createSlicerPipeline).toHaveBeenCalled());
    expect(mockApi.createSlicerPipeline.mock.calls[0][0].filament_map).toEqual([2]);
  });

  it('saves no sides when every filament is on Auto', async () => {
    setup([h2d('Farm H2D', '0.4', '0.4')]);
    await sideSelect();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save as pipeline' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Save as pipeline' }));
    fireEvent.change(screen.getByLabelText('New pipeline name'), { target: { value: 'Mine' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockApi.createSlicerPipeline).toHaveBeenCalled());
    expect(mockApi.createSlicerPipeline.mock.calls[0][0].filament_map).toBeNull();
  });
});
