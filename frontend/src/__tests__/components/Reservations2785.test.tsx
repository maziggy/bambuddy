/**
 * Printer reservations (#2785): starting a held job by hand asks first, and a
 * printer card says "Reserved for X until ..." for the whole window, or warns
 * when a print started outside Bambuddy runs in it.
 */

import { describe, it, expect } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import type { QueueTodo, ReservationOccurrence } from '../../api/client';
import { QueueTodoList } from '../../components/QueueTodoList';
import { PrinterReservationNotice } from '../../components/PrinterReservationNotice';

const todo: QueueTodo = {
  count: 1,
  groups: [
    {
      printer_id: 1,
      printer_name: 'Alpha',
      target_model: null,
      entries: [
        { kind: 'start_staged', jobs: [{ id: 14, name: 'Staged job', can_start: true }], filaments: [], printers: [], detail: null },
      ],
    },
  ],
};

const REASON = 'Reserved: Alpha (Project X) until Tue 05:00 — start it by hand to override';

describe('starting a job held by a reservation', () => {
  it('asks, shows why, and resends with override_reservation', async () => {
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/queue/14/start', ({ request }) => {
        const url = new URL(request.url);
        calls.push(url.search);
        if (url.searchParams.get('override_reservation')) return HttpResponse.json({ id: 14 });
        return HttpResponse.json({ detail: { code: 'reserved', reason: REASON } }, { status: 409 });
      }),
    );
    render(<QueueTodoList todo={todo} />);
    fireEvent.click(screen.getByRole('button', { name: /Start Print/ }));

    expect(await screen.findByText('Start despite the reservation?')).toBeInTheDocument();
    expect(screen.getByText(/Project X/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Start anyway' }));
    await waitFor(() => expect(calls).toEqual(['', '?override_reservation=true']));
  });

  it('keeps the reservation answer through a filament confirm', async () => {
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/queue/14/start', ({ request }) => {
        const url = new URL(request.url);
        calls.push(url.search);
        if (!url.searchParams.get('override_reservation')) {
          return HttpResponse.json({ detail: { code: 'reserved', reason: REASON } }, { status: 409 });
        }
        if (!url.searchParams.get('skip_filament_check')) {
          return HttpResponse.json(
            { detail: { code: 'insufficient_filament', deficit: [{ slot_id: 1, required_grams: 50, remaining_grams: 10 }] } },
            { status: 409 },
          );
        }
        return HttpResponse.json({ id: 14 });
      }),
    );
    render(<QueueTodoList todo={todo} />);
    fireEvent.click(screen.getByRole('button', { name: /Start Print/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Start anyway' }));
    fireEvent.click(await screen.findByRole('button', { name: /Print Anyway/i }));
    await waitFor(() =>
      expect(calls).toEqual(['', '?override_reservation=true', '?skip_filament_check=true&override_reservation=true']),
    );
  });
});

const occ = (startOffsetH: number, endOffsetH: number, over: Partial<ReservationOccurrence> = {}) =>
  ({
    reservation_id: 1,
    label: 'Project X',
    printer_ids: [1],
    created_by_id: 3,
    created_by_username: 'alice',
    start: new Date(Date.now() + startOffsetH * 3600_000).toISOString(),
    end: new Date(Date.now() + endOffsetH * 3600_000).toISOString(),
    ...over,
  }) as ReservationOccurrence;

describe('PrinterReservationNotice', () => {
  it('says who the printer is reserved for while the window runs', () => {
    render(<PrinterReservationNotice printerId={1} occurrences={[occ(-1, 2)]} timeFormat="24h" />);
    expect(screen.getByTestId('reservation-badge')).toHaveTextContent(/^Reserved for Project X until /);
  });

  it('falls back to the creator when the reservation has no label', () => {
    render(<PrinterReservationNotice printerId={1} occurrences={[occ(-1, 2, { label: '' })]} />);
    expect(screen.getByTestId('reservation-badge')).toHaveTextContent(/^Reserved for alice until /);
  });

  it('shows nothing before the window or on another printer', () => {
    render(<PrinterReservationNotice printerId={1} occurrences={[occ(1, 3), occ(-1, 2, { printer_ids: [2] })]} />);
    expect(screen.queryByTestId('reservation-badge')).toBeNull();
  });

  it('warns about a print started outside Bambuddy in the reservation', () => {
    render(
      <PrinterReservationNotice
        printerId={1}
        occurrences={[occ(-1, 2)]}
        warning={{ label: 'Project X', end: new Date(Date.now() + 2 * 3600_000).toISOString() }}
      />,
    );
    expect(screen.getByTestId('reservation-warning')).toHaveTextContent(
      /^Started outside Bambuddy during the reservation for Project X/,
    );
    expect(screen.queryByTestId('reservation-badge')).toBeNull();
  });
});
