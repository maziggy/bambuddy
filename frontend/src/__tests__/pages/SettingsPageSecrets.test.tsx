/**
 * Saved settings secrets come back as a placeholder. Kept, they are not sent
 * anywhere new: changing the MQTT broker holds the auto-save until the
 * password is entered again, and the field says so.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { SettingsPage } from '../../pages/SettingsPage';
import { setAuthToken } from '../../api/client';

const M = '********';

const settings = {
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
  mqtt_username: 'u',
  mqtt_password: M,
  mqtt_topic_prefix: 'bambuddy',
  mqtt_use_tls: false,
  ha_enabled: false,
  ha_url: '',
  ha_token: '',
  check_updates: false,
  check_printer_firmware: false,
};

describe('SettingsPage saved secrets', () => {
  let saves: Record<string, unknown>[];

  beforeEach(() => {
    window.history.replaceState({}, '', '/');
    vi.mocked(localStorage.getItem).mockReset();
    localStorage.clear();
    setAuthToken(null);
    saves = [];
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(settings)),
      http.put('/api/v1/settings/', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        saves.push(body);
        return HttpResponse.json({ ...settings, ...body });
      }),
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
      http.get('/api/v1/smart-plugs/', () => HttpResponse.json([])),
      http.get('/api/v1/notifications/', () => HttpResponse.json([])),
      http.get('/api/v1/api-keys/', () => HttpResponse.json([])),
      http.get('/api/v1/mqtt/status', () => HttpResponse.json({ enabled: true })),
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

  it('saves a new Home Assistant URL when the token comes from the environment', async () => {
    server.use(
      http.get('/api/v1/settings/', () =>
        HttpResponse.json({ ...settings, ha_enabled: true, ha_url: 'http://ha.example:8123', ha_token: M, ha_token_from_env: true }),
      ),
    );
    const user = userEvent.setup();
    render(<SettingsPage />);
    await screen.findByText('Date Format');
    await user.click(screen.getByText('Network'));
    await new Promise((resolve) => setTimeout(resolve, 200));

    const url = await screen.findByDisplayValue('http://ha.example:8123');
    await user.clear(url);
    await user.type(url, 'http://ha.new.example:8123');

    await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(saves.at(-1)).toMatchObject({ ha_url: 'http://ha.new.example:8123' });
  });

  it('says the saved password is kept', async () => {
    await openNetwork();

    expect(await screen.findByText(/leave it as is to keep it/i)).toBeInTheDocument();
  });

  it('holds the save and asks for the password again when the broker changes', async () => {
    const user = await openNetwork();

    const broker = screen.getByPlaceholderText('mqtt.example.com or 192.168.1.100');
    await user.clear(broker);
    await user.type(broker, 'broker.elsewhere.example');

    expect(await screen.findByText(/the address changed: enter it again/i)).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(saves).toEqual([]);

    const password = screen
      .getAllByPlaceholderText('Leave empty for anonymous')
      .find((el) => el.getAttribute('type') === 'password')!;
    await user.click(password);
    await user.keyboard('new-pw');

    await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(saves.at(-1)).toMatchObject({ mqtt_broker: 'broker.elsewhere.example', mqtt_password: 'new-pw' });
  });

  describe('a saved secret comes back as the placeholder (#3809)', () => {
    const SECRETS = ['mqtt_password', 'ha_token', 'prometheus_token'];
    // Set to hold the next save's answer until released.
    let hold: Promise<void> | null;
    let release: () => void;

    beforeEach(() => {
      hold = null;
      release = () => {};
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...settings, ha_enabled: true, ha_url: 'http://ha.example:8123', ha_token: M }),
        ),
        // Like the backend: a secret that is set is never sent back.
        http.put('/api/v1/settings/', async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          saves.push(body);
          if (hold) {
            const held = hold;
            hold = null;
            await held;
          }
          const answer: Record<string, unknown> = { ...settings, ha_enabled: true, ha_url: 'http://ha.example:8123', ...body };
          for (const key of SECRETS) if (answer[key]) answer[key] = M;
          return HttpResponse.json(answer);
        }),
      );
    });

    const tokenInput = () => screen.getByPlaceholderText('eyJ0eXAiOiJKV1QiLC...') as HTMLInputElement;

    it('saves a new Home Assistant token once, not over and over', async () => {
      const user = await openNetwork();

      await user.click(tokenInput());
      await user.keyboard('new-token');

      await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
      expect(saves[0]).toMatchObject({ ha_token: 'new-token' });
      // The page used to save again about every second for as long as it was open.
      await new Promise((resolve) => setTimeout(resolve, 1500));
      expect(saves).toHaveLength(1);
      // The field keeps what was typed; it is not swapped for the placeholder.
      expect(tokenInput().value).toBe('new-token');
    });

    it('keeps what is typed while the save is on its way, and saves that too', async () => {
      const user = await openNetwork();
      hold = new Promise<void>((resolve) => (release = resolve));

      await user.click(tokenInput());
      await user.keyboard('first');
      await waitFor(() => expect(saves.length).toBe(1), { timeout: 3000 });
      // Still typing while the first save has not been answered yet.
      await user.keyboard('-second');
      release();

      await waitFor(() => expect(saves.length).toBe(2), { timeout: 3000 });
      expect(saves[1]).toMatchObject({ ha_token: 'first-second' });
      await new Promise((resolve) => setTimeout(resolve, 1500));
      expect(saves).toHaveLength(2);
      expect(tokenInput().value).toBe('first-second');
    });

    it('saves the whole token when typing goes on after a save', async () => {
      const user = await openNetwork();

      await user.click(tokenInput());
      await user.keyboard('abc');
      await waitFor(() => expect(saves.length).toBe(1), { timeout: 3000 });
      await new Promise((resolve) => setTimeout(resolve, 300));
      // Still in the field: the next keystrokes add to the token, not to "********".
      await user.keyboard('def');

      await waitFor(() => expect(saves.length).toBe(2), { timeout: 3000 });
      expect(saves[1]).toMatchObject({ ha_token: 'abcdef' });
    });

    it('sends a just-saved MQTT password along when TLS is switched on', async () => {
      const user = await openNetwork();
      const password = screen
        .getAllByPlaceholderText('Leave empty for anonymous')
        .find((el) => el.getAttribute('type') === 'password')!;

      await user.click(password);
      await user.keyboard('new-pw');
      await waitFor(() => expect(saves.length).toBe(1), { timeout: 3000 });
      await new Promise((resolve) => setTimeout(resolve, 300));

      // The saved password must not be asked for again for the new connection.
      const tls = screen.getByText('Use TLS').previousElementSibling!.querySelector('input')!;
      await user.click(tls);
      await waitFor(() => expect(saves.length).toBe(2), { timeout: 3000 });
      expect(saves[1]).toMatchObject({ mqtt_use_tls: true, mqtt_password: 'new-pw' });
      expect(screen.queryByText(/the address changed: enter it again/i)).not.toBeInTheDocument();
    });
  });
});
