/**
 * The printer card shows a queue job heating the printer (#3839).
 *
 * The printer said Finished · No active job while it heated for ten minutes
 * for the next job, so it looked stuck. The card now names the stage, the job,
 * the temperatures or the soak left, and offers Start now.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintersPage } from '../../pages/PrintersPage';
import { setAuthToken } from '../../api/client';

const printer = {
  id: 1,
  name: 'H3C',
  ip_address: '192.168.20.10',
  model: 'H3C',
  serial_number: '00M09A350100001',
  access_code: '12345678',
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'hardened_steel',
  location: 'Workshop',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const preheat = {
  queue_item_id: 40,
  created_by_id: null,
  job_name: 'window-vent plate 14',
  stage: 'preheat',
  bed_target: 90,
  chamber_target: 45,
  chamber_measured: true,
  started_at: '2026-12-02T12:16:52Z',
  wait_ends_at: '2026-12-02T12:31:52Z',
  soak_seconds: 300,
  soak_ends_at: null,
  timed_out: false,
  bed_reached: null,
  chamber_reached: null,
};

const status = (queue_preheat: Record<string, unknown> | null) => ({
  connected: true,
  state: 'FINISH',
  awaiting_plate_clear: false,
  progress: 100,
  layer_num: 0,
  total_layers: 0,
  temperatures: { nozzle: 25, bed: 88.4, chamber: 43.2 },
  remaining_time: 0,
  wifi_signal: -50,
  vt_tray: [],
  queue_preheat,
});

describe('PrintersPage — queue preheat on the card (#3839)', () => {
  let startedNow: string[];

  const serve = (queue_preheat: Record<string, unknown> | null) =>
    server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status(queue_preheat))));

  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation(() => null);
    startedNow = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
      http.post('/api/v1/queue/:id/start-now', ({ params }) => {
        startedNow.push(String(params.id));
        return HttpResponse.json({ message: 'Starting now' });
      }),
    );
  });

  it('shows the heating stage, the job and the temperatures instead of Finished', async () => {
    serve(preheat);
    render(<PrintersPage />);

    expect(await screen.findByText('Preheating')).toBeInTheDocument();
    expect(screen.getByText('window-vent plate 14')).toBeInTheDocument();
    expect(screen.getByTestId('preheat-temperatures')).toHaveTextContent('Bed 88 / 90 °C · Chamber 43 / 45 °C');
    expect(screen.queryByText('No active job')).not.toBeInTheDocument();
  });

  it('counts down the heat soak', async () => {
    serve({ ...preheat, stage: 'soak', soak_ends_at: new Date(Date.now() + 192_000).toISOString() });
    render(<PrintersPage />);

    expect(await screen.findByText('Heat soak')).toBeInTheDocument();
    expect(screen.getByTestId('preheat-soak-left').textContent).toMatch(/^3:1\d left$/);
  });

  it('says when the wait ran out before the target', async () => {
    serve({ ...preheat, stage: 'soak', soak_ends_at: new Date(Date.now() + 60_000).toISOString(), timed_out: true, bed_reached: 90, chamber_reached: 41 });
    render(<PrintersPage />);

    expect(await screen.findByText('Chamber reached 41 of 45 °C, starting anyway')).toBeInTheDocument();
  });

  it('Start now sends the job', async () => {
    const user = userEvent.setup();
    serve(preheat);
    render(<PrintersPage />);

    await user.click(await screen.findByRole('button', { name: /Start now/ }));

    await waitFor(() => expect(startedNow).toEqual(['40']));
  });

  it('the small card names the stage and the soak left', async () => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'printerCardSize' ? '1' : null));
    serve({ ...preheat, stage: 'soak', soak_ends_at: new Date(Date.now() + 192_000).toISOString() });
    render(<PrintersPage />);

    expect((await screen.findByTestId('compact-preheat')).textContent).toMatch(/^Heat soak · 3:1\d left$/);
  });

  it('shows the finished printer as before without a heating job', async () => {
    serve(null);
    render(<PrintersPage />);

    expect(await screen.findByText('No active job')).toBeInTheDocument();
    expect(screen.queryByText('Preheating')).not.toBeInTheDocument();
  });
});

describe('PrintersPage — Stop during a queue preheat cancels the job (#3839)', () => {
  let cancelled: string[];
  let stopped: string[];

  const serve = (body: Record<string, unknown>) =>
    server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(body)));

  const signInWith = (permissions: string[], userId = 7) => {
    setAuthToken('test-token', 'session');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({ id: userId, username: 'member', is_admin: false, permissions }),
      ),
    );
  };

  const stopButton = async () => screen.findByRole('button', { name: /^Stop$/ });

  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation(() => null);
    cancelled = [];
    stopped = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
      http.post('/api/v1/queue/:id/cancel', ({ params }) => {
        cancelled.push(String(params.id));
        return HttpResponse.json({ message: 'Queue item cancelled' });
      }),
      http.post('/api/v1/printers/:id/print/stop', ({ params }) => {
        stopped.push(String(params.id));
        return HttpResponse.json({ success: true });
      }),
    );
  });

  afterEach(() => {
    setAuthToken(null);
  });

  it.each([
    ['preheat', preheat],
    ['soak', { ...preheat, stage: 'soak', soak_ends_at: new Date(Date.now() + 192_000).toISOString() }],
  ])('during %s Stop asks, then cancels the queued job', async (_stage, queuePreheat) => {
    const user = userEvent.setup();
    serve(status(queuePreheat));
    render(<PrintersPage />);

    const stop = await stopButton();
    await waitFor(() => expect(stop).toBeEnabled());
    await user.click(stop);

    expect(await screen.findByText('Cancel "window-vent plate 14" on H3C? The preheat stops and the heaters are switched off.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Cancel job' }));

    await waitFor(() => expect(cancelled).toEqual(['40']));
    expect(stopped).toEqual([]);
  });

  it('closing the question cancels nothing', async () => {
    const user = userEvent.setup();
    serve(status(preheat));
    render(<PrintersPage />);

    const stop = await stopButton();
    await waitFor(() => expect(stop).toBeEnabled());
    await user.click(stop);
    await screen.findByText('Cancel "window-vent plate 14" on H3C? The preheat stops and the heaters are switched off.');
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    await waitFor(() => expect(screen.queryByText('Cancel "window-vent plate 14" on H3C? The preheat stops and the heaters are switched off.')).toBeNull());
    expect(cancelled).toEqual([]);
  });

  it('is enabled for the job owner with queue:update_own and no printer control', async () => {
    signInWith(['printers:read', 'queue:read', 'queue:update_own'], 7);
    serve(status({ ...preheat, created_by_id: 7 }));
    render(<PrintersPage />);

    const stop = await stopButton();
    await waitFor(() => expect(stop).toBeEnabled());
    expect(stop).toHaveAttribute('title', 'Cancel the queued job and switch off the heaters');
  });

  it("is disabled for someone else's job with only queue:update_own", async () => {
    signInWith(['printers:read', 'printers:control', 'queue:read', 'queue:update_own'], 7);
    serve(status({ ...preheat, created_by_id: 8 }));
    render(<PrintersPage />);

    expect(await screen.findByText('Preheating')).toBeInTheDocument();
    const stop = await stopButton();
    expect(stop).toBeDisabled();
    expect(stop).toHaveAttribute('title', "You can't cancel this queued job");
  });

  it('while printing, Stop still stops the print', async () => {
    const user = userEvent.setup();
    serve({ ...status(null), state: 'RUNNING', progress: 40, layer_num: 10, total_layers: 100, remaining_time: 30 });
    render(<PrintersPage />);

    const stop = await stopButton();
    await waitFor(() => expect(stop).toBeEnabled());
    await user.click(stop);
    await screen.findByText(/Are you sure you want to stop the current print on "H3C"/);
    await user.click(screen.getByRole('button', { name: 'Stop Print' }));

    await waitFor(() => expect(stopped).toEqual(['1']));
    expect(cancelled).toEqual([]);
  });
});
