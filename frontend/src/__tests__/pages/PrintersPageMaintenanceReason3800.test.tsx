/**
 * The reason for maintenance mode (#3800): asked for when a printer enters the
 * mode, shown on its card and editable in the Edit Printer dialog.
 */

import { beforeEach, describe, expect, it } from 'vitest';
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
  });

  it('asks for a reason when an idle printer enters the mode, and shows it on the card', async () => {
    mockPrinter({});
    await openMenu();
    await userEvent.click(await screen.findByRole('button', { name: 'Enter maintenance mode' }));
    expect(saved).toEqual([]);
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), ` ${REASON} `);
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));

    await waitFor(() => expect(saved).toEqual([{ is_active: false, maintenance_reason: REASON }]));
    expect(await screen.findByText(REASON)).toBeInTheDocument();
    expect(screen.getByTitle(REASON)).toHaveTextContent('Maintenance');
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
    await userEvent.type(dialog().getByLabelText('Reason (optional)'), REASON);
    await userEvent.click(dialog().getByRole('button', { name: 'Enter maintenance mode' }));
    await waitFor(() => expect(saved).toEqual([{ is_active: false, maintenance_reason: REASON }]));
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
});
