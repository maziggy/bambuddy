/**
 * The Slice dialog's loaded-spool picker shows the name the user gave an
 * external input (#3874), and the default labels without one.
 */
import { describe, it, expect, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import type { LoadedSpoolPrinter, LoadedSpoolTray, UnifiedPresetsResponse } from '../../api/client';
import { SliceSpoolPicker } from '../../components/SliceSpoolPicker';
import { buildFilamentNameIndex } from '../../utils/sliceLoadedSpools';
import { buildCompatibilityIndex } from '../../utils/slicerPrinterMatch';

const data: UnifiedPresetsResponse = {
  orca_cloud: { printer: [], process: [], filament: [] },
  cloud: { printer: [], process: [], filament: [] },
  local: { printer: [], process: [], filament: [] },
  standard: { printer: [], process: [], filament: [] },
  cloud_status: 'ok',
  orca_cloud_status: 'ok',
};

const tray = (trayId: number): LoadedSpoolTray => ({
  ams_id: 255,
  tray_id: trayId,
  tray_type: 'PLA',
  tray_sub_brands: 'PLA Basic',
  tray_color: 'FF0000FF',
  tray_info_idx: 'GFA00',
  exists: true,
  state: 11,
  saved_preset: null,
});

const printer = (external: LoadedSpoolTray[], holders: number): LoadedSpoolPrinter => ({
  id: 3,
  name: 'Workshop',
  model: 'A1 Mini',
  ams: [],
  external,
  external_holders: holders,
});

function renderPicker(p: LoadedSpoolPrinter) {
  render(
    <SliceSpoolPicker
      printers={[p]}
      data={data}
      index={buildFilamentNameIndex(data)}
      selectedPrinterName={null}
      compatIndex={buildCompatibilityIndex({})}
      slotLabel="Filament 1 (PLA)"
      onPick={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

describe('SliceSpoolPicker external names (#3874)', () => {
  it('keeps External / Ext without a name', async () => {
    // A single-nozzle printer's one holder is 254: slot index 0.
    renderPicker(printer([tray(0)], 1));
    expect(await screen.findByText('External')).toBeInTheDocument();
    expect(screen.getByText('Ext')).toBeInTheDocument();
  });

  it('one holder: its name is the heading and the tile label', async () => {
    server.use(
      http.get('/api/v1/printers/3/external-slots', () => HttpResponse.json({ 254: { name: 'ASR 5th Wheel', link: null } })),
    );
    renderPicker(printer([tray(0)], 1));
    expect(await screen.findAllByText('ASR 5th Wheel')).toHaveLength(2);
    expect(screen.queryByText('External')).not.toBeInTheDocument();
  });

  it('two holders: the heading stays, the named one shows its name', async () => {
    server.use(
      http.get('/api/v1/printers/3/external-slots', () => HttpResponse.json({ 254: { name: 'Dryer', link: null } })),
    );
    renderPicker(printer([tray(0), tray(1)], 2));
    expect(await screen.findByText('Dryer')).toBeInTheDocument();
    expect(screen.getByText('External')).toBeInTheDocument();
    expect(screen.getByText('Ext-R')).toBeInTheDocument();
    expect(screen.queryByText('Ext-L')).not.toBeInTheDocument();
  });
});
