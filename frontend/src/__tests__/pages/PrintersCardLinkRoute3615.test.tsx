/**
 * The queue "To do" list links a printer as /#printer-card-<id> (#3615). It
 * pointed at /printers, a path the app does not serve, so the link opened an
 * empty page; the page-level tests render PrintersPage directly and never saw
 * it. Here the whole app is rendered at the link's URL.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import App from '../../App';

const printer = {
  id: 2,
  name: 'P1S Backup',
  serial_number: '00W00A123456789',
  model: 'P1S',
  location: null,
  ip_address: '192.168.1.100',
  access_code: '12345678',
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'hardened_steel',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

describe('the To do list printer link in the app (#3615)', () => {
  beforeEach(() => {
    window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
      http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
    );
  });

  afterEach(() => {
    window.history.pushState(null, '', '/');
  });

  it('opens the Printers page', async () => {
    window.history.pushState(null, '', '/#printer-card-2');
    render(<App />);
    expect(await screen.findByText('P1S Backup', {}, { timeout: 8000 })).toBeInTheDocument();
  }, 15000);
});
