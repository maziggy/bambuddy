/**
 * The Nozzle Offset Calibration option shows for the printers Bambu Studio
 * offers it for: two-nozzle printers and the H3C / P3C (#3886).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { PrintModal } from '../../components/PrintModal';
import { server } from '../mocks/server';

const printers = [
  { id: 1, name: 'Rack', model: 'H3C', nozzle_count: 1, ip_address: '192.168.1.100', enabled: true, is_active: true },
  { id: 2, name: 'Plain', model: 'P1S', nozzle_count: 1, ip_address: '192.168.1.101', enabled: true, is_active: true },
];

async function optionsFor(printerId: number) {
  // The printers list loads after the first render; the option follows it.
  render(
    <PrintModal
      mode="create"
      archiveId={1}
      archiveName="Benchy"
      initialSelectedPrinterIds={[printerId]}
      onClose={vi.fn()}
      onSuccess={vi.fn()}
    />,
  );
  // Expanded from the start: a printer is preselected.
  await waitFor(() => expect(screen.getByText('Timelapse')).toBeInTheDocument());
}

describe('PrintModal nozzle offset calibration (#3886)', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(printers)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
    );
  });

  it('shows the option for an H3C', async () => {
    await optionsFor(1);
    expect(await screen.findByText('Nozzle Offset Calibration')).toBeInTheDocument();
  });

  it('hides it for a single-nozzle printer', async () => {
    await optionsFor(2);
    await waitFor(() => expect(screen.getAllByText(/Plain/).length).toBeGreaterThan(0));
    expect(screen.queryByText('Nozzle Offset Calibration')).not.toBeInTheDocument();
  });
});
