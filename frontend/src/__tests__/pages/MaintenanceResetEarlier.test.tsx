/**
 * Maintenance logged after the fact (#3923): the reset dialog's "Earlier"
 * choice, the counter it shows for the task's own interval type, and the
 * log's mark on entries recorded later.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { MaintenancePage } from '../../pages/MaintenancePage';
import { MaintenanceLogModal } from '../../components/MaintenanceLogModal';

type Sent = { path: string; body: Record<string, unknown> };

function item(id: number, name: string, intervalType: string) {
  return {
    id,
    printer_id: 1,
    printer_name: 'Alpha Printer',
    printer_model: 'X1C',
    maintenance_type_id: id,
    maintenance_type_name: name,
    maintenance_type_icon: null,
    maintenance_type_wiki_url: null,
    enabled: true,
    interval_hours: 100,
    interval_type: intervalType,
    current_hours: 100,
    hours_since_maintenance: 50,
    hours_until_due: 50,
    days_since_maintenance: intervalType === 'days' ? 5 : null,
    days_until_due: intervalType === 'days' ? 95 : null,
    count_since_maintenance: intervalType === 'prints' || intervalType === 'grams' ? 5 : null,
    count_until_due: intervalType === 'prints' || intervalType === 'grams' ? 95 : null,
    is_due: false,
    is_warning: false,
    last_performed_at: null,
  };
}

const COUNTERS = {
  at: '2026-12-01T10:00:00',
  hours: 93,
  prints: 38,
  grams: 1800,
  current_hours: 100,
  current_prints: 40,
  current_grams: 2000,
};

let sent: Sent[];
let countersAsked: string[];

beforeEach(() => {
  sent = [];
  countersAsked = [];
  server.use(
    http.get('*/api/v1/maintenance/overview', () =>
      HttpResponse.json([
        {
          printer_id: 1,
          printer_name: 'Alpha Printer',
          printer_model: 'X1C',
          total_print_hours: 100,
          due_count: 0,
          warning_count: 0,
          maintenance_items: [
            item(11, 'Hours Task', 'hours'),
            item(12, 'Prints Task', 'prints'),
            item(13, 'Days Task', 'days'),
          ],
        },
      ]),
    ),
    http.get('*/api/v1/maintenance/types', () => HttpResponse.json([])),
    http.get('*/api/v1/maintenance/printers/:id/counters-at', ({ request }) => {
      countersAsked.push(new URL(request.url).searchParams.get('at') ?? '');
      return HttpResponse.json(COUNTERS);
    }),
    http.post('*/api/v1/maintenance/items/:id/perform', async ({ request }) => {
      sent.push({ path: new URL(request.url).pathname, body: (await request.json()) as Record<string, unknown> });
      return HttpResponse.json(item(11, 'Hours Task', 'hours'));
    }),
  );
});

async function openReset(user: ReturnType<typeof userEvent.setup>, task: string): Promise<HTMLElement> {
  const heading = await screen.findByRole('heading', { name: 'Alpha Printer' });
  let card: HTMLElement | null = heading;
  while (card && !within(card).queryByText('Total Print Time')) card = card.parentElement;
  const printer = card!.parentElement!;
  const expand = within(printer).queryByRole('button', { name: /expand/i });
  if (expand) await user.click(expand);
  const taskRow = (await within(printer).findByText(task)).closest('.rounded-lg, .rounded-xl') as HTMLElement;
  let row: HTMLElement | null = taskRow;
  while (row && !within(row).queryByRole('button', { name: 'Reset' })) row = row.parentElement;
  await user.click(within(row!).getByRole('button', { name: 'Reset' }));
  const dialogHeading = await screen.findByRole('heading', { name: `Reset "${task}"?` });
  return dialogHeading.closest('div.fixed') as HTMLElement;
}

describe('Reset dialog: done earlier', () => {
  it('Now stays the default and sends no time', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const dialog = await openReset(user, 'Hours Task');

    expect(within(dialog).getByLabelText('Now')).toBeChecked();
    await user.click(within(dialog).getByRole('button', { name: 'Reset' }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({});
    expect(countersAsked).toEqual([]);
  });

  it('Earlier shows the estimated print hours and sends the time with a zone, leaving the estimate to the server', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const dialog = await openReset(user, 'Hours Task');

    await user.click(within(dialog).getByLabelText('Earlier'));
    const hours = await within(dialog).findByLabelText('Print hours at that time');
    await waitFor(() => expect(hours).toHaveValue(93));
    expect(within(dialog).getByText(/Now: 100\.0 h/)).toBeInTheDocument();
    expect(countersAsked[0]).toMatch(/Z$/);

    await user.click(within(dialog).getByRole('button', { name: 'Reset' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].path).toBe('/api/v1/maintenance/items/11/perform');
    expect(Object.keys(sent[0].body)).toEqual(['performed_at']);
    expect(sent[0].body.performed_at).toMatch(/Z$/);
    expect(Date.parse(sent[0].body.performed_at as string)).toBeLessThan(Date.now());
  });

  it('a prints task shows its print count, and a corrected one is sent', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const dialog = await openReset(user, 'Prints Task');

    await user.click(within(dialog).getByLabelText('Earlier'));
    const prints = await within(dialog).findByLabelText('Prints at that time');
    await waitFor(() => expect(prints).toHaveValue(38));
    expect(within(dialog).queryByLabelText('Print hours at that time')).not.toBeInTheDocument();

    await user.clear(prints);
    await user.type(prints, '35');
    await user.click(within(dialog).getByRole('button', { name: 'Reset' }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toMatchObject({ prints_at_maintenance: 35 });
    expect(sent[0].body).not.toHaveProperty('hours_at_maintenance');
  });

  it('a value above the printer\'s current one blocks the reset', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const dialog = await openReset(user, 'Prints Task');

    await user.click(within(dialog).getByLabelText('Earlier'));
    const prints = await within(dialog).findByLabelText('Prints at that time');
    await waitFor(() => expect(prints).toHaveValue(38));
    await user.clear(prints);
    await user.type(prints, '41');

    expect(within(dialog).getByText(/between 0 and the current 40 prints/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Reset' })).toBeDisabled();
  });

  it('a days task asks for a date only, and no counter', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const dialog = await openReset(user, 'Days Task');

    await user.click(within(dialog).getByLabelText('Earlier'));
    const date = within(dialog).getByLabelText('Earlier', { selector: 'input[type="date"]' });
    fireEvent.change(date, { target: { value: '2026-11-20' } });
    expect(within(dialog).queryByRole('spinbutton')).not.toBeInTheDocument();

    await user.click(within(dialog).getByRole('button', { name: 'Reset' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    const performed = new Date(sent[0].body.performed_at as string);
    expect(performed.getFullYear()).toBe(2026);
    expect(performed.getMonth()).toBe(10);
    expect(performed.getDate()).toBe(20);
    expect(countersAsked).toEqual([]);
  });
});

describe('Maintenance log: entries logged later', () => {
  it('marks an entry with a recorded time, and only that one', async () => {
    server.use(
      http.get('*/api/v1/maintenance/printers/:id/log', () =>
        HttpResponse.json({
          total: 2,
          items: [
            {
              id: 2,
              printer_id: 1,
              printer_name: 'Alpha Printer',
              maintenance_type_id: 11,
              maintenance_type_name: 'Late Task',
              hours_at_maintenance: 93,
              notes: null,
              performed_by_id: null,
              performed_by_username: null,
              performed_at: '2026-12-01T10:00:00Z',
              recorded_at: '2026-12-08T09:00:00Z',
            },
            {
              id: 1,
              printer_id: 1,
              printer_name: 'Alpha Printer',
              maintenance_type_id: 11,
              maintenance_type_name: 'On Time Task',
              hours_at_maintenance: 80,
              notes: null,
              performed_by_id: null,
              performed_by_username: null,
              performed_at: '2026-11-20T10:00:00Z',
              recorded_at: null,
            },
          ],
        }),
      ),
    );
    render(<MaintenanceLogModal printerId={1} printerName="Alpha Printer" onClose={() => {}} />);

    const late = (await screen.findByText('Late Task')).closest('li') as HTMLElement;
    const onTime = screen.getByText('On Time Task').closest('li') as HTMLElement;
    expect(within(late).getByText('logged later')).toBeInTheDocument();
    expect(within(onTime).queryByText('logged later')).not.toBeInTheDocument();
  });
});
