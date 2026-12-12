/**
 * Tests for the AI failure detection badge on printer cards (#1546).
 *
 * The badge reflects /obico/printer-status: always shown for printers in the
 * monitored set while detection is enabled — gray "Idle" outside a monitored
 * print, class-colored (safe/warning/failure) during one.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, screen, waitFor } from '@testing-library/react';
import { useQueryClient } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const mockPrinters = [
  {
    id: 1,
    name: 'X1 Carbon',
    ip_address: '192.168.1.100',
    serial_number: '00M09A350100001',
    access_code: '12345678',
    model: 'X1C',
    enabled: true,
    is_active: true,
    nozzle_diameter: 0.4,
    nozzle_type: 'hardened_steel',
    location: 'Workshop',
    auto_archive: true,
    created_at: '2024-01-01T00:00:00Z',
    updated_at: '2024-01-01T00:00:00Z',
  },
  {
    id: 2,
    name: 'P1S Backup',
    ip_address: '192.168.1.101',
    serial_number: '00W00A123456789',
    access_code: '87654321',
    model: 'P1S',
    enabled: true,
    is_active: true,
    nozzle_diameter: 0.4,
    nozzle_type: 'stainless_steel',
    location: null,
    auto_archive: true,
    created_at: '2024-01-02T00:00:00Z',
    updated_at: '2024-01-02T00:00:00Z',
  },
];

const mockPrinterStatus = {
  connected: true,
  state: 'RUNNING',
  awaiting_plate_clear: false,
  progress: 42,
  layer_num: 10,
  total_layers: 100,
  temperatures: { nozzle: 220, bed: 55, chamber: 30 },
  remaining_time: 3600,
  filename: 'benchy.3mf',
  wifi_signal: -50,
  vt_tray: [],
};

function RefreshOctoEverywhereStatus() {
  const queryClient = useQueryClient();
  return (
    <button onClick={() => queryClient.invalidateQueries({ queryKey: ['octoeverywhere-printer-status'] })}>
      Refresh detection status
    </button>
  );
}

describe('PrintersPage AI detection badge (#1546)', () => {
  beforeEach(() => {
    localStorage.removeItem('printerCardSize');

    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(mockPrinterStatus)),
      http.get('/api/v1/settings/ui-preferences', () =>
        HttpResponse.json({
          ams_humidity_good: 40,
          ams_humidity_fair: 60,
          ams_temp_good: 30,
          ams_temp_fair: 35,
        })
      ),
      http.get('/api/v1/queue/', () => HttpResponse.json([]))
    );
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('discovers disabled OctoEverywhere once without continuing to poll', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    let requests = 0;
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () => {
        requests++;
        return HttpResponse.json({ enabled: false, monitored_printers: null, per_printer: {}, last_error: null });
      }),
    );

    render(<PrintersPage />);
    await screen.findByText('X1 Carbon');
    await waitFor(() => expect(requests).toBe(1));

    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(requests).toBe(1);
  });

  it('starts polling when settings invalidate enabled detection and stops again when disabled', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    let enabled = false;
    let requests = 0;
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () => {
        requests++;
        return HttpResponse.json({ enabled, monitored_printers: [1], per_printer: {}, last_error: null });
      }),
    );

    render(<><PrintersPage /><RefreshOctoEverywhereStatus /></>);
    await screen.findByText('X1 Carbon');
    await waitFor(() => expect(requests).toBe(1));

    enabled = true;
    await userEvent.click(screen.getByRole('button', { name: 'Refresh detection status' }));
    expect(await screen.findByText('Idle')).toBeInTheDocument();
    expect(requests).toBe(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    await waitFor(() => expect(requests).toBe(3));

    enabled = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    await waitFor(() => expect(screen.queryByText('Idle')).not.toBeInTheDocument());
    expect(requests).toBe(4);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(requests).toBe(4);

    enabled = true;
    await userEvent.click(screen.getByRole('button', { name: 'Refresh detection status' }));
    expect(await screen.findByText('Idle')).toBeInTheDocument();
    expect(requests).toBe(5);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    await waitFor(() => expect(requests).toBe(6));
  });

  it('shows the live class for a monitored print and Idle for other monitored printers', async () => {
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: null,
          per_printer: { '1': { class: 'warning', frame_count: 12, score: 0.31 } },
          last_error: null,
        })
      )
    );

    render(<PrintersPage />);

    const badge = await screen.findByText('Warning');
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection: Warning (score 0.310) - click for details'
    );
    // Printer 2 is monitored (null = all) but has no active print — gray Idle badge
    const idleBadge = await screen.findByText('Idle');
    expect(idleBadge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection enabled - monitoring starts with the next print - click for details'
    );
    expect(screen.getAllByText('Warning')).toHaveLength(1);
  });

  it('shows no badge for printers outside the monitored subset', async () => {
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: [2],
          per_printer: {},
          last_error: null,
        })
      )
    );

    render(<PrintersPage />);

    // Printer 2 gets the Idle badge; printer 1 (not monitored) gets none
    expect(await screen.findAllByText('Idle')).toHaveLength(1);
  });

  it('shows OctoEverywhere quality in the badge and detail modal for monitored printers', async () => {
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: [1],
          per_printer: { '1': { class: 'warning', frame_count: 12, print_quality: 5, error: null } },
          last_error: null,
        })
      )
    );
    render(<PrintersPage />);

    const badge = await screen.findByText('Warning');
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection: Warning (print quality 5/10) - click for details'
    );
    expect(screen.queryByText('Idle')).not.toBeInTheDocument();
    await userEvent.click(badge);
    expect(await screen.findByText('Print quality')).toBeInTheDocument();
    expect(screen.getByText('5/10')).toBeInTheDocument();
    expect(screen.queryByText('Score')).not.toBeInTheDocument();
  });

  it('shows an OctoEverywhere camera error without a made-up quality value', async () => {
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: [1],
          per_printer: { '1': { class: 'error', frame_count: 0, print_quality: null, error: 'Camera unavailable' } },
          last_error: null,
        })
      )
    );
    render(<PrintersPage />);

    await userEvent.click(await screen.findByText('Not checking'));
    expect(await screen.findByText('Camera unavailable')).toBeInTheDocument();
    expect(screen.queryByText('Print quality')).not.toBeInTheDocument();
    expect(screen.queryByText('Safe')).not.toBeInTheDocument();
  });

  it('localizes an OctoEverywhere usage-limit code in the badge and opens its billing setup link', async () => {
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () => HttpResponse.json({
        enabled: true,
        monitored_printers: [1],
        per_printer: {
          '1': { class: 'error', frame_count: 0, print_quality: null, error: 'Remote quota text', error_code: 'OE_FREE_USAGE_LIMIT_REACHED' },
        },
        last_error: 'Remote quota text',
        last_error_code: 'OE_FREE_USAGE_LIMIT_REACHED',
      })),
    );
    render(<PrintersPage />);

    const badge = await screen.findByText('Not checking');
    expect(badge.closest('button')?.getAttribute('title')).toContain('Usage limit reached.');
    expect(badge.closest('button')?.getAttribute('title')).not.toContain('Remote quota text');
    await userEvent.click(badge);
    expect(await screen.findByRole('link', { name: 'Set up billing to continue' })).toHaveAttribute('href', 'https://octoeverywhere.com/gadgetapi');
    expect(screen.queryByText('Remote quota text')).not.toBeInTheDocument();
  });

  it('keeps a redacted OctoEverywhere error generic without exposing a quota link', async () => {
    server.use(
      http.get('/api/v1/octoeverywhere/printer-status', () => HttpResponse.json({
        enabled: true,
        monitored_printers: [1],
        per_printer: {
          '1': { class: 'error', frame_count: 0, print_quality: null, error: null, error_code: null },
        },
        last_error: null,
        last_error_code: null,
      })),
    );
    render(<PrintersPage />);

    await userEvent.click(await screen.findByText('Not checking'));
    expect(screen.queryByText('Usage limit reached.')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /set up billing/i })).not.toBeInTheDocument();
  });

  it('clicking the badge opens a modal with live status and the last error', async () => {
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: null,
          per_printer: { '1': { class: 'failure', frame_count: 30, score: 0.92 } },
          last_error: 'ML API call failed for printer 1: connection refused',
        })
      )
    );

    render(<PrintersPage />);
    const user = userEvent.setup();

    await user.click(await screen.findByText('Failure'));

    expect(await screen.findByText('AI Failure Detection - X1 Carbon')).toBeInTheDocument();
    expect(screen.getByText('0.920')).toBeInTheDocument();
    expect(screen.getByText('30')).toBeInTheDocument();
    expect(screen.getByText('Last error')).toBeInTheDocument();
    expect(screen.getByText('ML API call failed for printer 1: connection refused')).toBeInTheDocument();
  });

  it('shows no badge when detection is disabled, even with stale per_printer state', async () => {
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: false,
          monitored_printers: null,
          per_printer: { '1': { class: 'failure', frame_count: 30, score: 0.92 } },
          last_error: null,
        })
      )
    );

    render(<PrintersPage />);

    await waitFor(() => {
      expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
    });
    expect(screen.queryByText('Failure')).not.toBeInTheDocument();
    expect(screen.queryByText('Idle')).not.toBeInTheDocument();
  });
});

describe('PrintersPage AI detection badge — no verdict is not Safe (#2952)', () => {
  beforeEach(() => {
    localStorage.removeItem('printerCardSize');
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(mockPrinterStatus)),
      http.get('/api/v1/settings/ui-preferences', () =>
        HttpResponse.json({
          ams_humidity_good: 40,
          ams_humidity_fair: 60,
          ams_temp_good: 30,
          ams_temp_fair: 35,
        })
      ),
      http.get('/api/v1/queue/', () => HttpResponse.json([]))
    );
  });

  const withPerPrinter = (entry: Record<string, unknown>) =>
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: [1],
          per_printer: { '1': entry },
          last_error: null,
        })
      )
    );

  it('a printer whose detection is failing reads "Not checking", never Safe', async () => {
    // The reporter's case: the loop is calling the ML API every 10s and being
    // turned away with a 401. This used to render as a green "Safe" pill at
    // score 0.000, indistinguishable from a healthy print.
    withPerPrinter({
      class: 'error',
      frame_count: 0,
      score: 0,
      error: 'Obico ML API rejected the token (401).',
    });

    render(<PrintersPage />);

    const badge = await screen.findByText('Not checking');
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection is not checking this print: Obico ML API rejected the token (401). - click for details'
    );
    expect(screen.queryByText('Safe')).not.toBeInTheDocument();
  });

  it('does not quote a score the model never produced', async () => {
    withPerPrinter({ class: 'error', frame_count: 0, score: 0, error: 'Failed to capture snapshot' });

    render(<PrintersPage />);
    const user = userEvent.setup();
    await user.click(await screen.findByText('Not checking'));

    expect(await screen.findByText('AI Failure Detection - X1 Carbon')).toBeInTheDocument();
    expect(screen.getByText('Failed to capture snapshot')).toBeInTheDocument();
    // "Score 0.000" next to "Not checking" reads as a measurement rather than
    // the absence of one, so neither figure is shown.
    expect(screen.queryByText('0.000')).not.toBeInTheDocument();
    expect(screen.queryByText('Frames analyzed')).not.toBeInTheDocument();
  });

  it('the window before the first result reads "Starting", never Safe', async () => {
    withPerPrinter({ class: 'unknown', frame_count: 0, score: 0, error: null });

    render(<PrintersPage />);

    expect(await screen.findByText('Starting')).toBeInTheDocument();
    expect(screen.queryByText('Safe')).not.toBeInTheDocument();
  });

  it('an unrecognised class falls back to Starting, not Safe', async () => {
    // A newer backend class must never be silently absorbed into a green badge.
    withPerPrinter({ class: 'something-new', frame_count: 5, score: 0.1, error: null });

    render(<PrintersPage />);

    expect(await screen.findByText('Starting')).toBeInTheDocument();
    expect(screen.queryByText('Safe')).not.toBeInTheDocument();
  });

  it('still shows Safe when an inference actually said so', async () => {
    withPerPrinter({ class: 'safe', frame_count: 216, score: 0, error: null });

    render(<PrintersPage />);

    const badge = await screen.findByText('Safe');
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection: Safe (score 0.000) - click for details'
    );
  });

  it('reads "AI paused" on a medium card when detection waits for its camera, with a reason for every viewer (#3870)', async () => {
    // What a viewer without settings:read gets: the code, no reason string.
    withPerPrinter({ class: 'error', frame_count: 0, score: 0, error: null, error_code: 'camera_not_live' });

    render(<PrintersPage />);

    // Names its subject and keeps the detection icon: a bare "Paused" with a
    // pause icon read as the print's state.
    const badge = await screen.findByText('AI paused');
    expect(badge.closest('button')?.querySelector('svg.lucide-scan-eye')).not.toBeNull();
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection is not checking this print: BirdsEye is live - click for details'
    );
    expect(screen.queryByText('Not checking')).not.toBeInTheDocument();
  });

  it('builds the paused reason from the code even when the backend sent its own (#3870)', async () => {
    withPerPrinter({
      class: 'error',
      frame_count: 0,
      score: 0,
      error: 'Detection reads the chamber camera, but the birdseye camera is live. It resumes when the chamber camera is live again.',
      error_code: 'camera_not_live',
    });

    render(<PrintersPage />);

    const badge = await screen.findByText('AI paused');
    expect(badge.closest('button')).toHaveAttribute(
      'title',
      'AI Failure Detection is not checking this print: BirdsEye is live - click for details'
    );
  });

  it('reads "Detection paused" in full on a large card (#3870)', async () => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'printerCardSize' ? '3' : null));
    withPerPrinter({ class: 'error', frame_count: 0, score: 0, error: null, error_code: 'camera_not_live' });

    try {
      render(<PrintersPage />);

      expect(await screen.findByText('Detection paused')).toBeInTheDocument();
      expect(screen.queryByText('AI paused')).not.toBeInTheDocument();
    } finally {
      vi.mocked(localStorage.getItem).mockReset();
    }
  });

  it("prefers this printer's own reason over the service-wide last error", async () => {
    server.use(
      http.get('/api/v1/obico/printer-status', () =>
        HttpResponse.json({
          enabled: true,
          monitored_printers: [1],
          per_printer: { '1': { class: 'error', frame_count: 0, score: 0, error: 'This printer: camera timed out' } },
          last_error: 'Some other printer: token rejected',
        })
      )
    );

    render(<PrintersPage />);
    const user = userEvent.setup();
    await user.click(await screen.findByText('Not checking'));

    expect(await screen.findByText('This printer: camera timed out')).toBeInTheDocument();
    expect(screen.queryByText('Some other printer: token rejected')).not.toBeInTheDocument();
  });
});
