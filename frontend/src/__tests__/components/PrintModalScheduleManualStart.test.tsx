/**
 * A queued job that waits for a manual start, switched to Schedule (#3819).
 *
 * Schedule had no manual-start checkbox and kept the job's old value, so a
 * virtual printer's job (queued to wait for a manual start) never started at
 * its scheduled time. The checkbox now shows under Schedule too.
 */

import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, it, expect, vi, beforeEach } from 'vitest';

import { render } from '../utils';
import { server } from '../mocks/server';

const mockShowToast = vi.fn();

vi.mock('../../contexts/ToastContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/ToastContext')>();
  return { ...actual, useToast: () => ({ showToast: mockShowToast }) };
});

import { PrintModal } from '../../components/PrintModal';

const queueItem = {
  id: 9, printer_id: 1, archive_id: 1, position: 1, scheduled_time: null, require_previous_success: false,
  auto_off_after: false, gcode_injection: false, manual_start: true, ams_mapping: null, plate_id: null,
  bed_levelling: true, flow_cali: false, vibration_cali: true, layer_inspect: false, timelapse: false,
  use_ams: true, status: 'pending', started_at: null, completed_at: null, error_message: null,
  created_at: '2024-01-01T00:00:00Z', archive_name: 'VP Print', archive_thumbnail: null,
  printer_name: 'X1 Carbon', print_time_seconds: 3600, batch_id: null, batch_name: null,
};

function renderModal(onClose = vi.fn(), onSuccess = vi.fn()) {
  render(
    <PrintModal
      mode="edit-queue-item"
      archiveId={1}
      archiveName="Edit Print"
      queueItem={queueItem as never}
      onClose={onClose}
      onSuccess={onSuccess}
    />,
  );
  return { onClose, onSuccess };
}

describe('editing a job that waits for a manual start into a scheduled one (#3819)', () => {
  let saved: Record<string, unknown> | null;

  beforeEach(() => {
    vi.clearAllMocks();
    saved = null;
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([{ id: 1, name: 'X1 Carbon', model: 'X1C', ip_address: '192.168.1.100', enabled: true, is_active: true }]),
      ),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
      http.get('/api/v1/archives/:id', () => HttpResponse.json({ id: 1, sliced_for_model: null })),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        saved = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: 9, status: 'pending' });
      }),
    );
  });

  async function switchToSchedule() {
    const user = userEvent.setup();
    renderModal();
    await user.click(await screen.findByRole('button', { name: /^schedule$/i }));
    return user;
  }

  it('shows the wait under Schedule, so it can be cleared', async () => {
    const user = await switchToSchedule();

    const box = screen.getByLabelText(/require manual start/i) as HTMLInputElement;
    expect(box.checked).toBe(true);
    await user.click(box);
    await user.click(screen.getByRole('button', { name: /save/i }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({ manual_start: false });
  });

  it('keeps the wait when it is left ticked', async () => {
    const user = await switchToSchedule();

    await user.click(screen.getByRole('button', { name: /save/i }));

    await waitFor(() => expect(saved).not.toBeNull());
    expect(saved).toMatchObject({ manual_start: true });
  });
});

describe('a new scheduled job can wait for a manual start (#3819)', () => {
  it('sends manual_start for a job created under Schedule with the box ticked', async () => {
    const created: Record<string, unknown>[] = [];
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
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="New.3mf" onClose={vi.fn()} onSuccess={vi.fn()} />);

    await user.click(await screen.findByText('X1 Carbon'));
    await user.click(screen.getByRole('button', { name: /^schedule$/i }));
    await user.click(screen.getByLabelText(/require manual start/i));
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(created.length).toBe(1));
    expect(created[0]).toMatchObject({ manual_start: true });
  });
});

describe("a new job carries the user's label (#3847)", () => {
  it('sends the label typed in the dialog', async () => {
    const created: Record<string, unknown>[] = [];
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
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="New.3mf" onClose={vi.fn()} onSuccess={vi.fn()} />);

    await user.click(await screen.findByText('X1 Carbon'));
    await user.type(screen.getByLabelText('Label'), 'Order #7652');
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(created.length).toBe(1));
    expect(created[0]).toMatchObject({ label: 'Order #7652' });
  });
});
