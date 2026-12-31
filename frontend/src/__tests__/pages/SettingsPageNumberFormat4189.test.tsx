/**
 * The number format setting (#4189): picked next to the date and time
 * formats, saved with the other general settings.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { SettingsPage } from '../../pages/SettingsPage';
import { setAuthToken } from '../../api/client';

const baseSettings = {
  auto_archive: true,
  save_thumbnails: true,
  capture_finish_photo: true,
  default_filament_cost: 25.0,
  currency: 'ARS',
  time_format: 'system',
  date_format: 'system',
  check_updates: false,
  check_printer_firmware: false,
};

describe('SettingsPage: number format (#4189)', () => {
  let saves: Record<string, unknown>[];

  beforeEach(() => {
    window.history.replaceState({}, '', '/');
    vi.mocked(localStorage.getItem).mockReset();
    localStorage.clear();
    setAuthToken(null);
    saves = [];
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(baseSettings)),
      http.put('/api/v1/settings/', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        saves.push(body);
        return HttpResponse.json({ ...baseSettings, ...body });
      }),
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
      http.get('/api/v1/smart-plugs/', () => HttpResponse.json([])),
      http.get('/api/v1/notifications/', () => HttpResponse.json([])),
      http.get('/api/v1/api-keys/', () => HttpResponse.json([])),
      http.get('/api/v1/virtual-printer/status', () => HttpResponse.json({ running: false })),
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
      http.get('/api/v1/external-links/', () => HttpResponse.json([])),
    );
  });

  it('starts on the system default and saves the format picked', async () => {
    const user = userEvent.setup();
    const view = render(<SettingsPage />);
    let select = await screen.findByLabelText('Number Format');
    expect(select).toHaveValue('system');
    expect(screen.getByText('CSV exports keep plain numbers.', { exact: false })).toBeInTheDocument();
    // The page suppresses auto-save right after the settings load.
    await new Promise((resolve) => setTimeout(resolve, 200));
    await user.selectOptions(select, '1.234,56');
    await waitFor(() => expect(saves.at(-1)).toMatchObject({ number_format: 'comma' }), { timeout: 3000 });

    // Loaded again with everything the page saves, the number format is the only change.
    const stored = { ...saves.at(-1) };
    view.unmount();
    saves = [];
    server.use(http.get('/api/v1/settings/', () => HttpResponse.json(stored)));
    render(<SettingsPage />);
    select = await screen.findByLabelText('Number Format');
    expect(select).toHaveValue('comma');
    await new Promise((resolve) => setTimeout(resolve, 1500));
    expect(saves).toEqual([]);

    await user.selectOptions(select, '1 234,56');
    await waitFor(() => expect(saves.at(-1)).toMatchObject({ number_format: 'space' }), { timeout: 3000 });
  });
});
