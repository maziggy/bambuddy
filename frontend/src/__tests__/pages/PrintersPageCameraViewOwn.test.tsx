/**
 * The printer card's camera button with camera:view_own (#3854).
 *
 * camera:view_own lets a user watch a printer's camera only while it runs a
 * queue job of theirs. The server decides (GET /camera/access); the card asks
 * while a print runs and enables the button only on its yes. camera:view
 * keeps the button as it was, without asking.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const permissions = { granted: [] as string[] };

const mockUseAuth = {
  user: { id: 5, username: 'friend', permissions: [] as string[] },
  authEnabled: true,
  loading: false,
  isAdmin: false,
  login: vi.fn(),
  loginWithToken: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
  hasPermission: vi.fn((permission: string) => permissions.granted.includes(permission)),
  hasAnyPermission: vi.fn((...wanted: string[]) => wanted.some(p => permissions.granted.includes(p))),
  canModify: vi.fn(() => false),
};

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';

const mockPrinter = {
  id: 1,
  name: 'H2C',
  ip_address: '192.168.1.100',
  serial_number: '01P00A000000001',
  access_code: '12345678',
  model: 'X1C',
  enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  location: 'Workshop',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

let accessCalls = 0;

function renderPage(state: string, allowed: boolean) {
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({
        connected: true,
        state,
        progress: 40,
        layer_num: 10,
        total_layers: 100,
        temperatures: { nozzle: 220, bed: 60, chamber: 30 },
        remaining_time: 30,
        filename: 'part.3mf',
        subtask_name: 'part',
        wifi_signal: -29,
        speed_level: 2,
        vt_tray: [],
        ams: [],
      })
    ),
    http.get('/api/v1/printers/:id/camera/access', () => {
      accessCalls += 1;
      return HttpResponse.json({ allowed });
    }),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/settings/ui-preferences', () => HttpResponse.json({ camera_view_mode: 'window' })),
  );
  return render(<PrintersPage />);
}

async function cameraButton(): Promise<HTMLElement> {
  await waitFor(() => expect(document.getElementById('printer-card-1')).not.toBeNull());
  // The caret is the half with a stable label; the icon is its sibling.
  const caret = await screen.findByLabelText('Camera View Mode');
  return caret.previousElementSibling as HTMLElement;
}

let openSpy: ReturnType<typeof vi.spyOn>;

describe('PrintersPage — camera button with camera:view_own', () => {
  beforeEach(() => {
    accessCalls = 0;
    permissions.granted = ['printers:read', 'camera:view_own'];
    openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it('opens the camera of a printer running their own print', async () => {
    renderPage('RUNNING', true);
    const button = await cameraButton();
    await waitFor(() => expect(button).not.toBeDisabled());

    fireEvent.click(button);

    expect(openSpy).toHaveBeenCalledWith('/camera/1', 'camera-1', expect.stringContaining('width=640'));
  });

  it("stays disabled during someone else's print, and says why", async () => {
    renderPage('RUNNING', false);
    const button = await cameraButton();
    await waitFor(() => expect(accessCalls).toBeGreaterThan(0));

    expect(button).toBeDisabled();
    expect(button).toHaveAttribute(
      'title',
      'You can only watch the camera while a print you queued is running here'
    );
  });

  it('does not ask while nothing is printing', async () => {
    renderPage('IDLE', true);
    const button = await cameraButton();
    // Let the status arrive so the card has had the chance to ask.
    await waitFor(() => expect(screen.getByLabelText('Camera View Mode')).toBeInTheDocument());
    await new Promise(resolve => setTimeout(resolve, 50));

    expect(button).toBeDisabled();
    expect(accessCalls).toBe(0);
  });

  it('leaves camera:view as it was: enabled without asking', async () => {
    permissions.granted = ['printers:read', 'camera:view'];
    renderPage('RUNNING', false);
    const button = await cameraButton();
    await waitFor(() => expect(button).not.toBeDisabled());

    expect(accessCalls).toBe(0);
  });
});
