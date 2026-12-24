/**
 * Switch on a printer waiting for plate confirmation (#3345): an opt-in toggle
 * in the Plate-Clear Confirmation card, off by default.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { SettingsPage } from '../../pages/SettingsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';

const base: Record<string, unknown> = {
  auto_archive: true,
  currency: 'USD',
  time_format: 'system',
  date_format: 'system',
  check_updates: false,
  check_printer_firmware: false,
  external_url: window.location.origin,
};

let saved: Array<Record<string, unknown>>;

function serve(current: Record<string, unknown>) {
  server.use(
    http.get('/api/v1/settings/', () => HttpResponse.json(current)),
    http.put('/api/v1/settings/', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      saved.push(body);
      return HttpResponse.json({ ...current, ...body });
    }),
    http.get('/api/v1/printers/', () => HttpResponse.json([])),
    http.get('/api/v1/notifications/', () => HttpResponse.json([])),
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
  );
}

beforeEach(() => {
  window.history.replaceState({}, '', '/?tab=queue&sub=dispatch');
  vi.mocked(localStorage.getItem).mockReset();
  setAuthToken(null);
  saved = [];
});

async function toggle() {
  const text = await screen.findByText('Switch on a printer waiting for plate confirmation');
  const row = text.closest('div.flex.items-center') as HTMLElement;
  const input = row.querySelector('input[type="checkbox"]') as HTMLInputElement;
  // Let the loaded settings land first; a change before that is overwritten.
  await new Promise((resolve) => setTimeout(resolve, 200));
  return input;
}

describe('SettingsPage - switch on a printer waiting for its plate (#3345)', () => {
  it('is off when the setting is missing', async () => {
    serve({ ...base, require_plate_clear: true });
    render(<SettingsPage />);

    expect((await toggle()).checked).toBe(false);
  });

  it('saves queue_wake_awaiting_plate_clear: true', async () => {
    serve({ ...base, require_plate_clear: true, queue_wake_awaiting_plate_clear: false });
    render(<SettingsPage />);
    const input = await toggle();

    fireEvent.click(input);

    await waitFor(() => expect(saved.at(-1)?.queue_wake_awaiting_plate_clear).toBe(true), { timeout: 3000 });
  });

  it('shows a stored true and saves false when switched off', async () => {
    serve({ ...base, require_plate_clear: true, queue_wake_awaiting_plate_clear: true });
    render(<SettingsPage />);
    const input = await toggle();
    expect(input.checked).toBe(true);

    fireEvent.click(input);

    await waitFor(() => expect(saved.at(-1)?.queue_wake_awaiting_plate_clear).toBe(false), { timeout: 3000 });
  });
});
