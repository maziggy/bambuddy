/**
 * Maintenance intervals counted in prints or grams of filament (#3086).
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { MaintenancePage } from '../../pages/MaintenancePage';
import { setAuthToken } from '../../api/client';

function item(id: number, name: string, overrides: Record<string, unknown> = {}) {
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
    interval_hours: 50,
    interval_type: 'prints',
    current_hours: 10,
    hours_since_maintenance: 10,
    hours_until_due: 0,
    days_since_maintenance: null,
    days_until_due: null,
    count_since_maintenance: 38,
    count_until_due: 12,
    is_due: false,
    is_warning: false,
    last_performed_at: null,
    ...overrides,
  };
}

const ITEMS = [
  item(1, 'Empty Purge Chute'),
  item(2, 'Clean Waste Bin', {
    interval_type: 'grams',
    interval_hours: 5000,
    count_since_maintenance: 6200,
    count_until_due: -1200,
    is_due: true,
  }),
  item(3, 'Wipe Nozzle', { interval_type: 'grams', interval_hours: 1000, count_since_maintenance: 850, count_until_due: 150 }),
  item(4, 'Lubricate Rods', { interval_type: 'hours', interval_hours: 100, hours_until_due: 90, count_since_maintenance: null, count_until_due: null }),
];

const OVERVIEW = [
  {
    printer_id: 1,
    printer_name: 'Alpha Printer',
    printer_model: 'X1C',
    total_print_hours: 10,
    due_count: 1,
    warning_count: 0,
    maintenance_items: ITEMS,
  },
];

const TYPES = ITEMS.map((i) => ({
  id: i.id,
  name: i.maintenance_type_name,
  description: null,
  default_interval_hours: i.interval_hours,
  interval_type: i.interval_type,
  icon: null,
  wiki_url: null,
  is_system: i.id === 4,
  created_at: '2026-01-01T00:00:00Z',
}));

let patched: Array<{ path: string; body: unknown }>;

beforeEach(() => {
  patched = [];
  server.use(
    http.get('*/api/v1/maintenance/overview', () => HttpResponse.json(OVERVIEW)),
    http.get('*/api/v1/maintenance/types', () => HttpResponse.json(TYPES)),
    http.patch('*/api/v1/maintenance/items/:id', async ({ request }) => {
      patched.push({ path: new URL(request.url).pathname, body: await request.json() });
      return HttpResponse.json({});
    }),
  );
});

afterEach(() => {
  setAuthToken(null);
  vi.restoreAllMocks();
});

async function expandedCard(user: ReturnType<typeof userEvent.setup>): Promise<HTMLElement> {
  const heading = await screen.findByRole('heading', { name: 'Alpha Printer' });
  let el: HTMLElement | null = heading;
  while (el && !within(el).queryByText('Total Print Time')) el = el.parentElement;
  const card = el!.parentElement!;
  await user.click(within(card).getByRole('button', { name: /expand/i }));
  return card;
}

describe('Maintenance: counted intervals (#3086)', () => {
  it('shows what is left of a print or filament interval', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    const card = await expandedCard(user);

    expect(await within(card).findByText('12 prints left')).toBeInTheDocument();
    expect(within(card).getByText('Overdue by 1.2 kg')).toBeInTheDocument();
    expect(within(card).getByText('150 g left')).toBeInTheDocument();
    expect(within(card).getAllByTitle('Counted in prints')).toHaveLength(1);
    expect(within(card).getAllByTitle('Counted in grams of filament')).toHaveLength(2);

    // The bar fills with the count: 38 of 50 prints.
    const chute = within(card).getByText('Empty Purge Chute').closest('.rounded-xl') as HTMLElement;
    expect(chute.querySelector('[style*="width"]')).toHaveStyle({ width: '76%' });
  });

  it('a printer can count a task in prints instead of hours', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    await user.click(await screen.findByRole('button', { name: 'Settings' }));

    await user.click(await screen.findByRole('button', { name: /100h/ }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Interval Type' }), 'Number of Prints');
    const value = screen.getByDisplayValue('100');
    await user.clear(value);
    await user.type(value, '40');
    await user.click(screen.getByRole('button', { name: 'OK' }));

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0]).toEqual({
      path: '/api/v1/maintenance/items/4',
      body: { custom_interval_hours: 40, custom_interval_type: 'prints' },
    });
  });

  it('keeps the number when only the unit changes, so the task is not tied to the hours default', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    await user.click(await screen.findByRole('button', { name: 'Settings' }));

    await user.click(await screen.findByRole('button', { name: /100h/ }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Interval Type' }), 'Number of Prints');
    await user.click(screen.getByRole('button', { name: 'OK' }));

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].body).toEqual({ custom_interval_hours: 100, custom_interval_type: 'prints' });
  });

  it('lists the interval of a counted task in its own unit', async () => {
    const user = userEvent.setup();
    render(<MaintenancePage />);
    await user.click(await screen.findByRole('button', { name: 'Settings' }));

    expect((await screen.findAllByText('50 prints')).length).toBeGreaterThan(0);
    expect(screen.getAllByText('5.0 kg').length).toBeGreaterThan(0);
  });
});
