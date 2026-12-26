/**
 * A job for any printer of a model may also go to more models of its G-code
 * family (#2590): queued with them, and an edit shows and keeps them.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintModal } from '../../components/PrintModal';
import type { PrintQueueItem } from '../../api/client';

const PRINTERS = [
  { id: 1, name: 'Printer 01', model: 'X1C', ip_address: '192.168.1.101', enabled: true, is_active: true },
  { id: 2, name: 'Printer 02', model: 'P1S', ip_address: '192.168.1.102', enabled: true, is_active: true },
  { id: 3, name: 'Printer 03', model: 'H2D', ip_address: '192.168.1.103', enabled: true, is_active: true },
];

type Body = { target_model?: string | null; extra_target_models?: string[] | null };

const anyX1cItem = (extra: string[]): PrintQueueItem =>
  ({
    id: 1,
    printer_id: null,
    target_model: 'X1C',
    extra_target_models: extra,
    target_location: null,
    archive_id: 1,
    position: 1,
    scheduled_time: null,
    require_previous_success: false,
    auto_off_after: false,
    gcode_injection: false,
    manual_start: false,
    ams_mapping: null,
    plate_id: null,
    bed_levelling: 'on',
    flow_cali: 'off',
    vibration_cali: true,
    layer_inspect: false,
    timelapse: false,
    use_ams: true,
    status: 'pending',
    started_at: null,
    completed_at: null,
    error_message: null,
    created_at: '2024-01-01T00:00:00Z',
    archive_name: 'Job',
    archive_thumbnail: null,
    printer_name: null,
    print_time_seconds: 3600,
    batch_id: null,
    batch_name: null,
  }) as unknown as PrintQueueItem;

describe('PrintModal — more models for a model job (#2590)', () => {
  let patched: Body[];
  let posted: Body[];

  beforeEach(() => {
    patched = [];
    posted = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
      http.get('/api/v1/settings/', () => HttpResponse.json({ default_printer_id: null, currency: 'USD' })),
      http.get('/api/v1/archives/:id', () => HttpResponse.json({ id: 1, filename: 'job.3mf', sliced_for_model: 'X1C' })),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.get('/api/v1/printers/available-filaments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Body);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as Body);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });
  afterEach(() => cleanup());

  const submit = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
  };

  it('queues a job with the ticked model', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="add-to-queue" archiveId={1} archiveName="Job" onClose={vi.fn()} />);

    await user.click(await screen.findByRole('button', { name: /any x1c/i }));
    await user.click(await screen.findByRole('checkbox', { name: 'P1S' }));
    await submit(user);

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].target_model).toBe('X1C');
    expect(posted[0].extra_target_models).toEqual(['P1S']);
  });

  it('shows the stored models when editing and saves them back', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyX1cItem(['P1S'])} onClose={vi.fn()} />);

    expect(await screen.findByRole('checkbox', { name: 'P1S' })).toBeChecked();
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].extra_target_models).toEqual(['P1S']);
  });

  it('clears them when unticked', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyX1cItem(['P1S'])} onClose={vi.fn()} />);

    await user.click(await screen.findByRole('checkbox', { name: 'P1S' }));
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].extra_target_models).toEqual([]);
  });
});
