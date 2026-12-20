/**
 * An offline printer heard at another address is offered on its card (#3598).
 *
 * Updating goes through the ordinary printer edit (PATCH /printers/{id}), the
 * same as changing the address by hand; keeping the address dismisses the
 * sighting so the card stops asking about it.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '../utils';
import { server } from '../mocks/server';
import { PrinterAddressSighting } from '../../components/PrinterAddressSighting';

const printer = { id: 7, name: 'Pebbles', ip_address: '192.168.1.50' };

function sightingAt(ip: string | null) {
  server.use(
    http.get('/api/v1/printers/7/address-sighting', () =>
      HttpResponse.json({ ip_address: ip, seen_at: ip ? '2026-12-18T10:00:00Z' : null }),
    ),
  );
}

describe('PrinterAddressSighting', () => {
  beforeEach(() => sightingAt('192.168.1.57'));

  it('shows nothing when the printer was not seen elsewhere', async () => {
    sightingAt(null);
    const { container } = render(<PrinterAddressSighting printer={printer} />);

    await waitFor(() => expect(container.querySelector('[data-testid="printer-address-sighting"]')).toBeNull());
  });

  it('offers the address the printer was seen at', async () => {
    render(<PrinterAddressSighting printer={printer} />);

    await userEvent.click(await screen.findByText('Seen at 192.168.1.57'));

    expect(screen.getByText('Printer seen at a new address')).toBeInTheDocument();
    expect(
      screen.getByText('Pebbles is offline at 192.168.1.50, but it was just seen at 192.168.1.57. Use the new address?'),
    ).toBeInTheDocument();
  });

  it('updates the address through the printer edit', async () => {
    let patched: unknown = null;
    server.use(
      http.patch('/api/v1/printers/7', async ({ request }) => {
        patched = await request.json();
        return HttpResponse.json({ ...printer, ip_address: '192.168.1.57' });
      }),
    );
    render(<PrinterAddressSighting printer={printer} />);

    await userEvent.click(await screen.findByText('Seen at 192.168.1.57'));
    await userEvent.click(screen.getByRole('button', { name: 'Update address' }));

    await waitFor(() => expect(patched).toEqual({ ip_address: '192.168.1.57' }));
  });

  it('keeps the current address by dismissing the sighting', async () => {
    let dismissed = false;
    server.use(
      http.delete('/api/v1/printers/7/address-sighting', () => {
        dismissed = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    render(<PrinterAddressSighting printer={printer} />);

    await userEvent.click(await screen.findByText('Seen at 192.168.1.57'));
    await userEvent.click(screen.getByRole('button', { name: 'Keep 192.168.1.50' }));

    await waitFor(() => expect(dismissed).toBe(true));
  });
});
