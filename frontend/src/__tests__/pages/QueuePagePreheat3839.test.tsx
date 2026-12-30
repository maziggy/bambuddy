/**
 * A queue row shows its job heating the printer (#3839).
 *
 * The job read as a plain pending one with a printer name while it heated
 * for up to twenty minutes. The row now says Preheating / Heat soak, counts
 * the wait into its ETA, offers Start now, and a job whose preheat ran out of
 * time keeps a note saying so.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { QueuePage } from '../../pages/QueuePage';
import { formatETA } from '../../utils/date';
import i18n from '../../i18n';

const base = {
  printer_id: 1,
  archive_id: 1,
  position: 1,
  scheduled_time: null,
  require_previous_success: false,
  auto_off_after: false,
  manual_start: false,
  ams_mapping: null,
  plate_id: null,
  bed_levelling: 'on',
  flow_cali: 'off',
  vibration_cali: true,
  layer_inspect: false,
  timelapse: false,
  use_ams: true,
  started_at: null,
  completed_at: null,
  error_message: null,
  created_at: '2024-01-01T00:00:00Z',
  archive_thumbnail: null,
  printer_name: 'H3C',
  print_time_seconds: 3600,
};

const heating = { ...base, id: 40, status: 'pending', archive_name: 'Window vent' };
const other = { ...base, id: 41, position: 2, status: 'pending', archive_name: 'Next in line' };

const preheat = {
  queue_item_id: 40,
  created_by_id: null,
  job_name: 'Window vent',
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

function serve(items: unknown[], queue_preheat: Record<string, unknown> | null) {
  server.use(
    http.get('/api/v1/queue/', () => HttpResponse.json(items)),
    http.get('/api/v1/queue/history', () => HttpResponse.json({ items: [], total: 0, locations: [] })),
    http.get('/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'H3C', model: 'H3C', enabled: true, is_active: true }])),
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({ id: 1, name: 'H3C', connected: true, state: 'FINISH', temperatures: { bed: 88, chamber: 43 }, queue_preheat }),
    ),
  );
}

const row = async (name: string) => (await screen.findByText(name)).closest('.group') as HTMLElement;

describe('QueuePage — a job heating its printer (#3839)', () => {
  let startedNow: string[];

  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'queue.viewMode' ? 'list' : null));
    startedNow = [];
    server.use(
      http.post('/api/v1/queue/:id/start-now', ({ params }) => {
        startedNow.push(String(params.id));
        return HttpResponse.json({ message: 'Starting now' });
      }),
    );
  });

  it('says Preheating on the printer, only on the job that heats', async () => {
    serve([heating, other], preheat);
    render(<QueuePage />);

    const mine = await row('Window vent');
    expect(await within(mine).findByTestId('queue-item-preheat')).toHaveTextContent('Preheating on H3C');
    expect(within(mine).getByText('Preheating', { selector: 'span' })).toBeInTheDocument();
    expect(within(await row('Next in line')).queryByTestId('queue-item-preheat')).not.toBeInTheDocument();
  });

  it('shows the soak left', async () => {
    serve([heating], { ...preheat, stage: 'soak', soak_ends_at: new Date(Date.now() + 192_000).toISOString() });
    render(<QueuePage />);

    const mine = await row('Window vent');
    expect((await within(mine).findByTestId('queue-item-preheat')).textContent).toMatch(/Heat soak on H3C · 3:1\d left/);
  });

  it('counts the wait left into the ETA', async () => {
    // A five-hour soak, so the ETA with the wait and without it are hours apart.
    const now = Date.now();
    serve([heating], { ...preheat, stage: 'soak', soak_ends_at: new Date(now + 5 * 3600_000).toISOString() });
    render(<QueuePage />);

    const mine = await row('Window vent');
    await within(mine).findByTestId('queue-item-preheat');
    const eta = within(mine).getByTestId('queue-item-eta').textContent ?? '';
    const finishing = [-1, 0, 1].map((m) => `ETA ${formatETA(6 * 60 + m, 'system', i18n.t, now)}`);
    expect(finishing).toContain(eta);
  });

  it("keeps the ETA moving when the page shows no ETA of its own", async () => {
    // Held back by require_previous_success: no if-started-now ETA, so the
    // page's clock stands still; the heating row must not.
    vi.useFakeTimers({ shouldAdvanceTime: true, toFake: ['Date', 'setInterval', 'clearInterval'] });
    try {
      const start = Date.now();
      const soak = { ...preheat, stage: 'soak', soak_ends_at: new Date(start + 5 * 3600_000).toISOString() };
      serve([{ ...heating, require_previous_success: true }], soak);
      render(<QueuePage />);
      const mine = await row('Window vent');
      await within(mine).findByTestId('queue-item-preheat');

      vi.setSystemTime(start + 10 * 60_000);
      await vi.advanceTimersByTimeAsync(31_000);

      // Ten minutes on, the soak has ten minutes less: the finish stays put.
      const eta = within(mine).getByTestId('queue-item-eta').textContent ?? '';
      // Shown from now, like the page, so "Tomorrow" comes out the same
      // when the finish is past midnight.
      const finish = start + 6 * 3600_000;
      const nowMs = Date.now();
      const left = (finish - nowMs) / 60_000;
      const expected = [-1, 0, 1].map((m) => `ETA ${formatETA(left + m, 'system', i18n.t, nowMs)}`);
      expect(expected).toContain(eta);
    } finally {
      vi.useRealTimers();
    }
  });

  it('Start now sends the job', async () => {
    const user = userEvent.setup();
    serve([heating], preheat);
    render(<QueuePage />);

    const mine = await row('Window vent');
    await user.click(await within(mine).findByRole('button', { name: /Start now/ }));

    await waitFor(() => expect(startedNow).toEqual(['40']));
  });

  it('keeps the note of a preheat that ran out of time', async () => {
    const note = { kind: 'max_wait', waited_seconds: 900, bed: 90, bed_target: 90, chamber: 41, chamber_target: 45 };
    serve([{ ...heating, status: 'printing', preheat_note: note }], null);
    render(<QueuePage />);

    const mine = await row('Window vent');
    expect(within(mine).getByTestId('queue-item-preheat-note')).toHaveTextContent(
      'Preheat stopped waiting after 15 min: chamber 41 of 45 °C, sent anyway',
    );
  });
});
