/**
 * Saving an edited queue item reports and closes once.
 *
 * The update mutation toasted, called onSuccess and closed the dialog on its
 * own, and the submit handler then did all three again: two "Queue item
 * updated" toasts, two closes, and on a failure two error toasts.
 */

import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { render } from '../utils';
import { server } from '../mocks/server';
import { parseTimeInput } from '../../utils/date';

const mockShowToast = vi.fn();

vi.mock('../../contexts/ToastContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/ToastContext')>();
  return { ...actual, useToast: () => ({ showToast: mockShowToast }) };
});

import { PrintModal } from '../../components/PrintModal';

const queueItem = {
  id: 9, printer_id: 1, archive_id: 1, position: 1, scheduled_time: null, require_previous_success: false,
  label: 'AUF-631',
  auto_off_after: false, gcode_injection: false, manual_start: false, ams_mapping: null, plate_id: null,
  bed_levelling: true, flow_cali: false, vibration_cali: true, layer_inspect: false, timelapse: false,
  use_ams: true, status: 'pending', started_at: null, completed_at: null, error_message: null,
  created_at: '2024-01-01T00:00:00Z', archive_name: 'Edit Print', archive_thumbnail: null,
  printer_name: 'X1 Carbon', print_time_seconds: 3600, batch_id: null, batch_name: null,
};

function renderModal(onClose = vi.fn(), onSuccess = vi.fn(), scheduledTime: string | null = null) {
  const view = render(
    <PrintModal
      mode="edit-queue-item"
      archiveId={1}
      archiveName="Edit Print"
      queueItem={{ ...queueItem, scheduled_time: scheduledTime } as never}
      onClose={onClose}
      onSuccess={onSuccess}
    />,
  );
  return { ...view, onClose, onSuccess };
}

beforeEach(() => {
  vi.clearAllMocks();
  server.use(
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([{ id: 1, name: 'X1 Carbon', model: 'X1C', ip_address: '192.168.1.100', enabled: true, is_active: true }]),
    ),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
    http.get('/api/v1/archives/:id', () => HttpResponse.json({ id: 1, sliced_for_model: null })),
    http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
    http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
  );
});

describe('PrintModal edit-queue-item save', () => {

  it('can clear the existing order number', async () => {
    let update: Record<string, unknown> | undefined;
    server.use(http.patch('/api/v1/queue/:id', async ({ request }) => {
      update = await request.json() as Record<string, unknown>;
      return HttpResponse.json({ id: 9, status: 'pending' });
    }));
    const user = userEvent.setup();
    renderModal();
    const label = screen.getByRole('textbox', { name: 'Order number' });
    expect(label).toHaveValue('AUF-631');
    await user.clear(label);
    await user.click(await screen.findByRole('button', { name: /save/i }));
    await waitFor(() => expect(update?.label).toBeNull());
  });

  it('toasts, reports success and closes once', async () => {
    server.use(http.patch('/api/v1/queue/:id', () => HttpResponse.json({ id: 9, status: 'pending' })));
    const user = userEvent.setup();
    const { onClose, onSuccess } = renderModal();

    await user.click(await screen.findByRole('button', { name: /save/i }));

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    // Let anything still queued behind the first close run before counting.
    await new Promise((r) => setTimeout(r, 50));
    expect(mockShowToast).toHaveBeenCalledTimes(1);
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('shows one error toast on a failure and stays open', async () => {
    server.use(
      http.patch('/api/v1/queue/:id', () => HttpResponse.json({ detail: 'Queue item is printing' }, { status: 409 })),
    );
    const user = userEvent.setup();
    const { onClose } = renderModal();

    await user.click(await screen.findByRole('button', { name: /save/i }));

    await waitFor(() => expect(mockShowToast).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 50));
    expect(mockShowToast).toHaveBeenCalledTimes(1);
    expect(mockShowToast.mock.calls[0][1]).toBe('error');
    expect(onClose).not.toHaveBeenCalled();
  });
});


describe('PrintModal scheduled queue edits', () => {
  const savedTime = '2027-03-28T01:30:00Z';

  beforeEach(() => {
    vi.stubEnv('TZ', 'Europe/Berlin');
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2027-03-27T10:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  function captureUpdate() {
    const update = vi.fn(async (request: Request) => await request.json() as { scheduled_time: string });
    server.use(http.patch('/api/v1/queue/:id', async ({ request }) => {
      await update(request);
      return HttpResponse.json({ id: 9, status: 'pending' });
    }));
    return update;
  }

  async function saveButton() {
    const save = await screen.findByRole('button', { name: /save/i });
    await waitFor(() => expect(save).toBeEnabled());
    return save;
  }

  it.each([
    ['cleared', ''],
    ['invalid', '25:00'],
    ['skipped by the spring clock change', '02:30'],
  ])('blocks a time that is %s instead of sending the previous value', async (_description, value) => {
    const update = captureUpdate();
    const { onClose } = renderModal(undefined, undefined, savedTime);
    const save = await saveButton();
    const time = screen.getByRole('textbox', { name: /^time$/i });
    expect(parseTimeInput((time as HTMLInputElement).value)).toEqual({ hours: 3, minutes: 30 });

    fireEvent.change(time, { target: { value } });

    expect(save).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    expect(update).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('blocks an explicitly cleared date', async () => {
    const update = captureUpdate();
    renderModal(undefined, undefined, savedTime);
    const save = await saveButton();
    fireEvent.keyDown(screen.getByRole('button', { name: /open calendar/i }), { key: 'Delete' });

    expect(save).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    expect(update).not.toHaveBeenCalled();
  });

  it('blocks a past date chosen in the calendar', async () => {
    const update = captureUpdate();
    const user = userEvent.setup();
    renderModal(undefined, undefined, savedTime);
    const save = await saveButton();
    await user.click(screen.getByRole('button', { name: /open calendar/i }));
    await user.click(screen.getByRole('button', { name: /march 26, 2027/i }));

    expect(save).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    expect(update).not.toHaveBeenCalled();
  });

  it('preserves the second occurrence of a repeated hour when an existing job is saved', async () => {
    const update = captureUpdate();
    const user = userEvent.setup();
    vi.setSystemTime(new Date('2027-10-30T10:00:00Z'));
    renderModal(undefined, undefined, '2027-10-31T01:30:42Z');
    const save = await saveButton();
    const time = screen.getByRole<HTMLInputElement>('textbox', { name: /^time$/i });
    expect(parseTimeInput(time.value)).toEqual({ hours: 2, minutes: 30 });

    await user.click(save);

    await waitFor(() => expect(update).toHaveBeenCalledOnce());
    await expect(update.mock.results[0].value).resolves.toMatchObject({
      scheduled_time: '2027-10-31T01:30:42.000Z',
    });
  });

  it('saves the shown evening time and reopens it on the same local date west of UTC', async () => {
    vi.stubEnv('TZ', 'America/Los_Angeles');
    vi.setSystemTime(new Date('2027-03-12T12:00:00Z'));
    const update = captureUpdate();
    const user = userEvent.setup();
    const { unmount, onClose } = renderModal(undefined, undefined, '2027-03-14T05:30:00Z');
    const save = await saveButton();
    const calendar = screen.getByRole('button', { name: /open calendar/i });
    expect(calendar).toHaveTextContent('03/13/2027');
    const time = screen.getByRole('textbox', { name: /^time$/i });
    expect(parseTimeInput((time as HTMLInputElement).value)).toEqual({ hours: 21, minutes: 30 });
    fireEvent.change(time, { target: { value: '23:45' } });
    await user.click(save);
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());

    const { scheduled_time: saved } = await update.mock.results[0].value;
    expect(saved).toBe('2027-03-14T07:45:00.000Z');
    unmount();

    renderModal(undefined, undefined, saved);
    await saveButton();
    expect(screen.getByRole('button', { name: /open calendar/i })).toHaveTextContent('03/13/2027');
    expect(parseTimeInput(screen.getByRole<HTMLInputElement>('textbox', { name: /^time$/i }).value))
      .toEqual({ hours: 23, minutes: 45 });
  });
});
