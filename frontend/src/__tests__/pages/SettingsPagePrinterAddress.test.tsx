/**
 * Printer address changes (#3598): an offline printer heard at another address
 * is offered on its card; moving it there without asking is opt-in.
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
  currency: 'USD',
  time_format: 'system',
  date_format: 'system',
  mqtt_enabled: true,
  mqtt_broker: 'broker.example',
  mqtt_port: 1883,
  mqtt_username: '',
  mqtt_password: '',
  mqtt_topic_prefix: 'bambuddy',
  mqtt_use_tls: false,
  mqtt_ha_discovery_enabled: false,
  mqtt_ha_discovery_prefix: 'homeassistant',
  panda_breath_enabled: false,
  ha_enabled: false,
  ha_url: '',
  ha_token: '',
  check_updates: false,
  check_printer_firmware: false,
};

describe('SettingsPage: printer address changes', () => {
  let saves: Record<string, unknown>[];

  function serve(overrides: Record<string, unknown> = {}) {
    const settings = { ...baseSettings, ...overrides };
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(settings)),
      http.put('/api/v1/settings/', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        saves.push(body);
        return HttpResponse.json({ ...settings, ...body });
      }),
    );
  }

  beforeEach(() => {
    window.history.replaceState({}, '', '/');
    vi.mocked(localStorage.getItem).mockReset();
    localStorage.clear();
    setAuthToken(null);
    saves = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
      http.get('/api/v1/smart-plugs/', () => HttpResponse.json([])),
      http.get('/api/v1/notifications/', () => HttpResponse.json([])),
      http.get('/api/v1/api-keys/', () => HttpResponse.json([])),
      http.get('/api/v1/virtual-printer/status', () => HttpResponse.json({ running: false })),
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
      http.get('/api/v1/external-links/', () => HttpResponse.json([])),
    );
  });

  async function openNetwork() {
    const user = userEvent.setup();
    render(<SettingsPage />);
    await screen.findByText('Date Format');
    await user.click(screen.getByText('Network'));
    await screen.findByText('MQTT Publishing');
    // The page suppresses auto-save right after the settings load.
    await new Promise((resolve) => setTimeout(resolve, 200));
    return user;
  }

  it('does not move printers without asking by default', async () => {
    serve();
    await openNetwork();

    expect(screen.getByText('Printer Address Changes')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Update the address automatically' })).not.toBeChecked();
  });

  it('switching it on saves printer_address_auto_update', async () => {
    serve();
    const user = await openNetwork();

    await user.click(screen.getByRole('checkbox', { name: 'Update the address automatically' }));

    await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(saves.at(-1)).toMatchObject({ printer_address_auto_update: true });
  });

  it('shows a saved choice', async () => {
    serve({ printer_address_auto_update: true });
    await openNetwork();

    expect(screen.getByRole('checkbox', { name: 'Update the address automatically' })).toBeChecked();
  });
});
