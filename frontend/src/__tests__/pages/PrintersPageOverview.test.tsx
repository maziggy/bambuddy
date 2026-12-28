import { afterEach, describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { setAuthToken } from '../../api/client';
import type { PreviewPrinter } from '../../api/client/printer-previews';
import { PrintersPage } from '../../pages/printers/PrintersPageView';
import { server } from '../mocks/server';
import { render } from '../utils';

afterEach(() => setAuthToken(null));

function mockSignedInAdmin() {
  setAuthToken('test-token');
  server.use(
    http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
    http.get('*/api/v1/auth/me', () => HttpResponse.json({
      id: 1, username: 'admin', role: 'admin', is_active: true, is_admin: true,
      groups: [], permissions: [], created_at: '2024-01-01T00:00:00Z',
    })),
    // An installation without Bambu printers: every card comes from the beta
    // preview overview.
    http.get('*/api/v1/printers/', () => HttpResponse.json([])),
  );
}

function previewPrinter(status: PreviewPrinter['status']): PreviewPrinter {
  return {
    id: 51,
    name: 'Werkstatt Klipper',
    provider: 'moonraker',
    location: 'Werkstatt',
    status,
  };
}

function mockOverview(printer: PreviewPrinter) {
  server.use(
    http.get('*/api/v1/printer-previews/configuration', () =>
      HttpResponse.json({ enabled: true, providers: { moonraker: true } })),
    http.get('*/api/v1/bulk/printer-overview', () => HttpResponse.json({
      bambu: [], moonraker_enabled: true, moonraker: [printer],
    })),
  );
}

describe('PrintersPage preview overview', () => {
  it('offers the status and location filters when only preview printers exist', async () => {
    mockSignedInAdmin();
    mockOverview(previewPrinter({
      freshness: 'fresh', observed_at: '2026-12-13T06:00:00Z', error: null, observation: null,
    }));

    render(<PrintersPage />);

    expect(await screen.findByText('Werkstatt Klipper')).toBeInTheDocument();
    // Regression: both gates were bound to the Bambu-only /printers/ list, so
    // these filters disappeared on installations without Bambu printers.
    expect(await screen.findByRole('button', { name: /All statuses/ })).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /All locations/ })).toBeInTheDocument();
  });

  it('reports an unreachable preview configuration instead of hiding the preview printers', async () => {
    mockSignedInAdmin();
    server.use(http.get('*/api/v1/printer-previews/configuration', () =>
      new HttpResponse(null, { status: 500 })));

    render(<PrintersPage />);

    const message = await screen.findByText('The preview configuration is not reachable. Preview printers stay hidden.');
    expect(message.closest('[role="alert"]')).not.toBeNull();
    expect(screen.queryByText('Printer status could not be loaded.')).not.toBeInTheDocument();
  });

  it('reports a failing status read next to the preview cards', async () => {
    mockSignedInAdmin();
    server.use(
      http.get('*/api/v1/printer-previews/configuration', () =>
        HttpResponse.json({ enabled: true, providers: { moonraker: true } })),
      http.get('*/api/v1/bulk/printer-overview', () => new HttpResponse(null, { status: 500 })),
    );

    render(<PrintersPage />);

    const message = await screen.findByText('Printer status could not be loaded.');
    expect(message.closest('[role="alert"]')).not.toBeNull();
    expect(screen.queryByText(/preview configuration is not reachable/)).not.toBeInTheDocument();
  });

  it('counts a stale preview printer by the job its card shows', async () => {
    mockSignedInAdmin();
    mockOverview(previewPrinter({
      freshness: 'stale',
      observed_at: '2026-12-13T06:00:00Z',
      error: 'unreachable',
      observation: {
        activity: 'printing',
        api_version: '1.5.0',
        provider_version: 'v0.9.3',
        filename: 'test.gcode',
        progress: 60,
        nozzle_temperature: 201,
        bed_temperature: null,
        history_available: true,
      },
    }));

    render(<PrintersPage />);

    expect(await screen.findByText('Werkstatt Klipper')).toBeInTheDocument();
    expect(await screen.findByText('Status is stale')).toBeInTheDocument();
    // Summary and card must agree: a stale printer with a running job is not
    // "available".
    expect(await screen.findByText('printing')).toBeInTheDocument();
    expect(screen.queryByText('available')).not.toBeInTheDocument();
  });
});
