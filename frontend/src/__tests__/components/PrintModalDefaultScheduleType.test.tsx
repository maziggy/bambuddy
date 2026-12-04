/**
 * The print dialog opens on the configured "When to print" option (#3861).
 *
 * It always opened on ASAP, so a job meant for the back of the queue jumped
 * ahead of everything already waiting whenever the user forgot to click
 * Queue. Settings > Default Print Options now picks the starting option.
 */

import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, it, expect, vi, beforeEach } from 'vitest';

import { render } from '../utils';
import { server } from '../mocks/server';

vi.mock('../../contexts/ToastContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/ToastContext')>();
  return { ...actual, useToast: () => ({ showToast: vi.fn() }) };
});

import { PrintModal } from '../../components/PrintModal';

const queueItem = {
  id: 9, printer_id: 1, archive_id: 1, position: 1, scheduled_time: null, require_previous_success: false,
  auto_off_after: false, gcode_injection: false, manual_start: false, ams_mapping: null, plate_id: null,
  bed_levelling: 'auto', flow_cali: 'auto', vibration_cali: true, layer_inspect: false, timelapse: false,
  use_ams: true, status: 'pending', started_at: null, completed_at: null, error_message: null,
  created_at: '2024-01-01T00:00:00Z', archive_name: 'Queued Print', archive_thumbnail: null,
  printer_name: 'X1 Carbon', print_time_seconds: 3600, batch_id: null, batch_name: null,
};

let created: Record<string, unknown>[];

function useSettings(extra: Record<string, unknown>) {
  const settings = { currency: 'USD', date_format: 'system', time_format: 'system', ...extra };
  server.use(
    http.get('/api/v1/settings/', () => HttpResponse.json(settings)),
    http.get('/api/v1/settings/ui-flags', () => HttpResponse.json(settings)),
  );
}

function selected(name: RegExp) {
  return screen.getByRole('button', { name }).className.includes('bg-bambu-green');
}

beforeEach(() => {
  created = [];
  server.use(
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([{ id: 1, name: 'X1 Carbon', model: 'X1C', ip_address: '192.168.1.100', enabled: true, is_active: true }]),
    ),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
    http.get('/api/v1/archives/:id', () => HttpResponse.json({ id: 1, sliced_for_model: null })),
    http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
    http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
    http.post('/api/v1/queue/', async ({ request }) => {
      created.push((await request.json()) as Record<string, unknown>);
      return HttpResponse.json({ id: created.length, status: 'pending' });
    }),
  );
});

function renderCreate() {
  render(<PrintModal mode="create" archiveId={1} archiveName="New.3mf" onClose={vi.fn()} onSuccess={vi.fn()} />);
}

describe('the print dialog\'s default "When to print" option (#3861)', () => {
  it('opens on ASAP when nothing is set, as before', async () => {
    useSettings({});
    renderCreate();

    await screen.findByText('X1 Carbon');
    expect(selected(/^asap$/i)).toBe(true);
    expect(selected(/^queue$/i)).toBe(false);
  });

  it('opens on Queue when that is the default', async () => {
    useSettings({ default_schedule_type: 'queue' });
    renderCreate();

    await waitFor(() => expect(selected(/^queue$/i)).toBe(true));
    expect(selected(/^asap$/i)).toBe(false);
  });

  it('opens on Schedule with a time filled in when that is the default', async () => {
    useSettings({ default_schedule_type: 'scheduled' });
    const user = userEvent.setup();
    renderCreate();

    await waitFor(() => expect(selected(/^schedule$/i)).toBe(true));
    await user.click(await screen.findByText('X1 Carbon'));
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(created.length).toBe(1));
    expect(typeof created[0].scheduled_time).toBe('string');
    expect(new Date(created[0].scheduled_time as string).getTime()).toBeGreaterThan(Date.now());
  });

  it('can still be changed for one print', async () => {
    useSettings({ default_schedule_type: 'queue' });
    const user = userEvent.setup();
    renderCreate();

    await waitFor(() => expect(selected(/^queue$/i)).toBe(true));
    await user.click(screen.getByRole('button', { name: /^asap$/i }));
    expect(selected(/^asap$/i)).toBe(true);
    expect(selected(/^queue$/i)).toBe(false);
  });

  it('leaves a queued job being edited as it is', async () => {
    useSettings({ default_schedule_type: 'scheduled' });
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Edit Print"
        queueItem={queueItem as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />,
    );

    await screen.findByRole('button', { name: /save/i });
    // Give the settings query time to land; the default must not apply.
    await waitFor(() => expect(selected(/^queue$/i)).toBe(true));
    expect(selected(/^schedule$/i)).toBe(false);
  });
});
