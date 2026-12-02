/**
 * Settings -> Pipelines: the nozzle side per filament (#3814).
 *
 * A pipeline saved from the Slice dialog keeps the side each filament prints
 * from on a dual-nozzle printer; the editor shows and changes it.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { render } from '../utils';
import { SlicerPipelinesPanel } from '../../components/SlicerPipelinesPanel';
import { api, type SlicerPipeline, type UnifiedPresetsResponse } from '../../api/client';

vi.mock('../../api/client', () => ({
  api: {
    listSlicerPipelines: vi.fn(),
    getSlicerPresets: vi.fn(),
    getPrinters: vi.fn(),
    getSlicerPrinterModels: vi.fn(),
    listPipelineRuns: vi.fn(),
    updateSlicerPipeline: vi.fn(),
    deleteSlicerPipeline: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
    getUiSettings: vi.fn().mockResolvedValue({}),
  },
}));

const mockApi = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

function presets(printer: string): UnifiedPresetsResponse {
  const empty = { printer: [], process: [], filament: [] };
  return {
    orca_cloud: empty,
    cloud: empty,
    local: empty,
    standard: {
      printer: [{ id: printer, name: printer, source: 'standard' }],
      process: [{ id: 'process', name: '0.20mm Standard', source: 'standard' }],
      filament: [
        { id: 'pla', name: 'Bambu PLA Basic', source: 'standard' },
        { id: 'petg', name: 'Bambu PETG HF', source: 'standard' },
      ],
    },
    cloud_status: 'ok',
    orca_cloud_status: 'ok',
  };
}

function pipeline(printer: string, filament_map: SlicerPipeline['filament_map']): SlicerPipeline {
  return {
    id: 3,
    name: 'Two colours',
    description: null,
    printer_preset: { source: 'standard', id: printer },
    process_preset: { source: 'standard', id: 'process' },
    filament_presets: [
      { source: 'standard', id: 'pla' },
      { source: 'standard', id: 'petg' },
    ],
    bed_type: null,
    filament_map,
    target_kind: 'printer_class',
    target_printer_id: null,
    target_model_class: 'H2D',
    fanout_strategy: 'max_parallel',
    created_by: null,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
  };
}

function setup(printer: string, filament_map: SlicerPipeline['filament_map']) {
  mockApi.listSlicerPipelines.mockResolvedValue({ pipelines: [pipeline(printer, filament_map)] });
  mockApi.getSlicerPresets.mockResolvedValue(presets(printer));
  render(<SlicerPipelinesPanel />);
}

describe('SlicerPipelinesPanel — nozzle side (#3814)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.getPrinters.mockResolvedValue([]);
    mockApi.getSlicerPrinterModels.mockResolvedValue({ 'Bambu Lab H2D': 'H2D', 'Bambu Lab P2S': 'P2S' });
    mockApi.listPipelineRuns.mockResolvedValue({ runs: [] });
    mockApi.updateSlicerPipeline.mockResolvedValue({});
  });

  it('shows the saved sides and saves a changed one', async () => {
    setup('Bambu Lab H2D 0.4 nozzle', [0, 2]);
    expect(await screen.findByText('Filament 2 (Right):')).toBeInTheDocument();
    expect(screen.getByText('Filament 1 (Auto):')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Rename' }));
    const box = await screen.findByTestId('pipeline-nozzle-sides');
    const first = within(box).getByLabelText('Nozzle: Filament 1') as HTMLSelectElement;
    await waitFor(() => expect((within(box).getByLabelText('Nozzle: Filament 2') as HTMLSelectElement).value).toBe('2'));
    fireEvent.change(first, { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(mockApi.updateSlicerPipeline).toHaveBeenCalled());
    expect(mockApi.updateSlicerPipeline.mock.calls[0][1].filament_map).toEqual([1, 2]);
  });

  it('clears the sides when every filament goes back to Auto', async () => {
    setup('Bambu Lab H2D 0.4 nozzle', [0, 2]);
    fireEvent.click(await screen.findByRole('button', { name: 'Rename' }));
    const box = await screen.findByTestId('pipeline-nozzle-sides');
    fireEvent.change(within(box).getByLabelText('Nozzle: Filament 2'), { target: { value: '0' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(mockApi.updateSlicerPipeline).toHaveBeenCalled());
    expect(mockApi.updateSlicerPipeline.mock.calls[0][1].filament_map).toBeNull();
  });

  it('offers no side on a single-nozzle printer and leaves the field out', async () => {
    setup('Bambu Lab P2S 0.4 nozzle', null);
    fireEvent.click(await screen.findByRole('button', { name: 'Rename' }));
    await screen.findByLabelText('Pipeline name');
    expect(screen.queryByTestId('pipeline-nozzle-sides')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(mockApi.updateSlicerPipeline).toHaveBeenCalled());
    expect(mockApi.updateSlicerPipeline.mock.calls[0][1]).not.toHaveProperty('filament_map');
  });
});
