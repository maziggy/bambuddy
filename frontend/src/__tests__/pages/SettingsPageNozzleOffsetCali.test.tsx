/**
 * The default Nozzle Offset Calibration shows when a printer takes it: a
 * two-nozzle printer or an H3C / P3C (#3886).
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { render } from '../utils';
import { SettingsPage } from '../../pages/SettingsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';

const settings = {
  auto_archive: true,
  currency: 'USD',
  time_format: 'system',
  date_format: 'system',
  check_updates: false,
  check_printer_firmware: false,
  external_url: window.location.origin,
};

function withPrinters(printers: Array<Record<string, unknown>>) {
  server.use(http.get('/api/v1/printers/', () => HttpResponse.json(printers)));
}

beforeEach(() => {
  window.history.replaceState({}, '', '/?tab=queue&sub=printing');
  vi.mocked(localStorage.getItem).mockReset();
  setAuthToken(null);
  server.use(
    http.get('/api/v1/settings/', () => HttpResponse.json(settings)),
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
  );
});

describe('SettingsPage - default nozzle offset calibration (#3886)', () => {
  it('shows it with an H3C', async () => {
    withPrinters([{ id: 1, name: 'Rack', model: 'H3C', nozzle_count: 1, is_active: true }]);
    render(<SettingsPage />);
    expect(await screen.findByText('Nozzle Offset Calibration')).toBeInTheDocument();
    expect(screen.getByText('Calibrate the offsets between hotends')).toBeInTheDocument();
  });

  it('hides it with only single-nozzle printers', async () => {
    withPrinters([{ id: 1, name: 'Plain', model: 'P1S', nozzle_count: 1, is_active: true }]);
    render(<SettingsPage />);
    await screen.findByText('Timelapse');
    await new Promise(resolve => setTimeout(resolve, 300));
    expect(screen.queryByText('Nozzle Offset Calibration')).not.toBeInTheDocument();
  });
});
