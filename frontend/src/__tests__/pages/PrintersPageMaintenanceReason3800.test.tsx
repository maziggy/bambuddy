/**
 * The reason for maintenance mode (#3800): asked for when a printer enters the
 * mode, shown on its card and editable in the Edit Printer dialog.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { server } from '../mocks/server';

const REASON = 'Waiting for a new hotend';

const basePrinter = {
  id: 1,
  name: 'X1 Carbon',
  ip_address: '192.168.1.100',
  serial_number: '00M09A350100001',
  model: 'X1C',
  location: null,
  auto_archive: true,
  is_active: true,
  maintenance_reason: null as string | null,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

let printer = basePrinter;
let saved: Record<string, unknown>[] = [];

function mockPrinter(patch: Partial<typeof basePrinter>, state = 'IDLE') {
  printer = { ...basePrinter, ...patch };
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({ connected: printer.is_active, state, progress: 0, temperatures: {}, vt_tray: [] }),
    ),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.post('/api/v1/printers/diagnostic', () =>
      HttpResponse.json({ printer_id: null, ip_address: printer.ip_address, overall: 'ok', checks: [] }),
    ),
    http.patch('/api/v1/printers/:id', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      saved.push(body);
      printer = { ...printer, ...body };
      return HttpResponse.json(printer);
    }),
  );
}

async function openMenu() {
  render(<PrintersPage />);
  await screen.findByText('X1 Carbon');
  await userEvent.click([...document.querySelectorAll('button')].find((b) => b.querySelector('.lucide-ellipsis-vertical'))!);
}

const dialog = () => within(document.querySelector<HTMLElement>('[data-confirm-modal]')!);

describe('PrintersPage - reason for maintenance mode (#3800)', () => {
  beforeEach(() => {
    saved = [];
    localStorage.clear();
    vi.mocked(localStorage.getItem).mockReturnValue(null);
  });

  it('asks for a reason when an idle printer enters the mode, and shows it on the card', async () => {
    mockPrinter({});
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(saved).toEqual([]);
    expect(dialog().getByText(/X1 Carbon is disconnected and gets no queue jobs/)).toBeInTheDocument();
    expect(dialog().queryByText(/is currently printing/)).not.toBeInTheDocument();
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), ` ${REASON} `);
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));

    await waitFor(() => expect(saved).toEqual([{ is_active: false, maintenance_reason: REASON }]));
    expect(await screen.findByText(REASON)).toBeInTheDocument();
    expect(screen.getByTitle(REASON)).toHaveTextContent('Maintenance');

    // Once saved, the next time starts with an empty field.
    await userEvent.click(screen.getByRole('button', { name: 'Exit maintenance' }));
    await waitFor(() => expect(screen.queryByText(REASON)).not.toBeInTheDocument());
    await userEvent.click([...document.querySelectorAll('button')].find((b) => b.querySelector('.lucide-ellipsis-vertical'))!);
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(dialog().getByLabelText('Reason (optional)')).toHaveValue('');
  });

  it('needs no reason, and Cancel leaves the printer in service', async () => {
    mockPrinter({});
    await openMenu();
    const enter = await screen.findByRole('button', { name: 'Enter maintenance mode' });
    await userEvent.click(enter);
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), 'typo');
    await userEvent.click(dialog().getByRole('button', { name: 'Cancel' }));
    expect(saved).toEqual([]);

    await userEvent.click([...document.querySelectorAll('button')].find((b) => b.querySelector('.lucide-ellipsis-vertical'))!);
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(dialog().getByLabelText('Reason (optional)')).toHaveValue('');
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));
    await waitFor(() => expect(saved).toEqual([{ is_active: false, maintenance_reason: null }]));
  });

  it('has the field in the warning of a printing printer', async () => {
    mockPrinter({}, 'RUNNING');
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(dialog().getByText('Enter maintenance mode mid-print?')).toBeInTheDocument();
    expect(
      dialog().getByText(/is currently printing.*stop progress tracking and completion notifications for this job/),
    ).toBeInTheDocument();
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), REASON);
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));
    await waitFor(() => expect(saved).toEqual([{ is_active: false, maintenance_reason: REASON }]));
  });

  it('keeps a typed reason when the click lands outside the dialog', async () => {
    mockPrinter({});
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    const backdrop = () => document.querySelector<HTMLElement>('[data-confirm-modal]');
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), REASON);
    await userEvent.click(backdrop()!);
    expect(dialog().getByLabelText('Reason (optional)')).toHaveValue(REASON);

    // Nothing to lose without one: the click closes the dialog, as in other dialogs.
    await userEvent.clear(dialog().getByLabelText('Reason (optional)'));
    await userEvent.click(backdrop()!);
    expect(backdrop()).toBeNull();
    expect(saved).toEqual([]);
  });

  it('keeps the typed reason when the save fails', async () => {
    mockPrinter({});
    server.use(http.patch('/api/v1/printers/:id', () => HttpResponse.json({ detail: 'Server down' }, { status: 500 })));
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), REASON);
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));
    await waitFor(() => expect(document.querySelector('[data-confirm-modal]')).toBeNull());
    // Let the failure land before the dialog is opened again.
    await screen.findByText(/Server down|Failed/);

    await userEvent.click([...document.querySelectorAll('button')].find((b) => b.querySelector('.lucide-ellipsis-vertical'))!);
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(dialog().getByLabelText('Reason (optional)')).toHaveValue(REASON);
  });

  it('shows the reason after "Maintenance" on the compact card', async () => {
    // The harness's localStorage is a stub, so it has to be taught the card size.
    vi.mocked(localStorage.getItem).mockImplementation((key) => (key === 'printerCardSize' ? '1' : null));
    mockPrinter({ is_active: false, maintenance_reason: REASON });
    render(<PrintersPage />);
    const text = await screen.findByText(`Maintenance: ${REASON}`);
    expect(text.parentElement).toHaveAttribute('title', REASON);
  });

  it('leaves the clearing to the server when the printer goes back into service', async () => {
    mockPrinter({ is_active: false, maintenance_reason: REASON });
    render(<PrintersPage />);
    expect(await screen.findByText(REASON)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Exit maintenance' }));
    await waitFor(() => expect(saved).toEqual([{ is_active: true }]));
  });

  it('is edited in the printer settings, only while the mode is on', async () => {
    mockPrinter({ is_active: false, maintenance_reason: REASON });
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: /^edit$/i }));
    await screen.findByText('Edit Printer');
    const field = screen.getByLabelText('Reason (optional)');
    expect(field).toHaveValue(REASON);
    const mode = screen.getByLabelText('Maintenance mode');
    await userEvent.click(mode);
    expect(screen.queryByLabelText('Reason (optional)')).not.toBeInTheDocument();
    await userEvent.click(mode);
    await userEvent.clear(screen.getByLabelText('Reason (optional)'));
    await userEvent.type(screen.getByLabelText('Reason (optional)'), 'Belt broken');
    await userEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({ is_active: false, maintenance_reason: 'Belt broken' });
  });

  it('leaves the reason out of an Edit Printer save that did not change it', async () => {
    // Someone else may have changed it since this page loaded.
    mockPrinter({ is_active: false, maintenance_reason: REASON });
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: /^edit$/i }));
    await screen.findByText('Edit Printer');
    await userEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({ is_active: false });
    expect(saved[0]).not.toHaveProperty('maintenance_reason');
  });
});
