/**
 * The print dialog lists a plate's mixed filaments under its mapping (#3901).
 *
 * A mix is printed from the physical filaments, so it gets no slot picker: the
 * dialog only shows what it is and what it is made of.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, cleanup } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { FilamentMapping } from '../../components/PrintModal/FilamentMapping';
import type { PrinterStatus } from '../../api/client';
import type { FilamentReqsData } from '../../components/PrintModal/types';

const physical: FilamentReqsData['filaments'] = [
  { slot_id: 2, type: 'PLA', color: '#0090DA', used_grams: 1, used_meters: 0.3 },
  { slot_id: 3, type: 'PLA', color: '#E24585', used_grams: 1, used_meters: 0.3 },
];

const withMix: FilamentReqsData = {
  filaments: physical,
  mixed_filaments: [
    {
      slot_id: 6,
      type: 'PLA',
      color: '#6F517D',
      components: [2, 3],
      ratios: [0.5, 0.5],
      gradient: { start: 0.9, end: 0.1 },
    },
  ],
};

const status = {
  id: 1,
  name: 'P1S',
  connected: true,
  state: 'IDLE',
  ams: [
    {
      id: 0,
      tray: [
        { id: 0, tray_type: 'PLA', tray_color: '0090DA', tray_info_idx: 'GFA00', tray_sub_brands: 'Bambu PLA' },
        { id: 1, tray_type: 'PLA', tray_color: 'E24585', tray_info_idx: 'GFA00', tray_sub_brands: 'Bambu PLA' },
      ],
    },
  ],
  vt_tray: [],
  ams_extruder_map: {},
} as unknown as PrinterStatus;

function renderMapping(filamentReqs: FilamentReqsData) {
  return render(
    <FilamentMapping
      printerId={1}
      blockedFilaments={[]}
      filamentReqs={filamentReqs}
      manualMappings={{}}
      onManualMappingChange={() => {}}
      currencySymbol="$"
      defaultCostPerKg={0}
      defaultExpanded
    />,
  );
}

beforeEach(() => {
  server.use(
    http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('FilamentMapping — mixed filaments', () => {
  it('lists mixes under the mapping without a picker', async () => {
    renderMapping(withMix);

    await waitFor(() => expect(screen.getAllByRole('combobox')).toHaveLength(2));
    expect(screen.getByText('Mixed filament · 1')).toBeInTheDocument();
    expect(screen.getByTestId('mix-row-6')).toHaveTextContent('90% → 10%');
  });

  it('no mixes, no section', async () => {
    renderMapping({ filaments: physical });

    await waitFor(() => expect(screen.getAllByRole('combobox')).toHaveLength(2));
    expect(screen.queryByText(/^Mixed filament/)).not.toBeInTheDocument();
  });
});
