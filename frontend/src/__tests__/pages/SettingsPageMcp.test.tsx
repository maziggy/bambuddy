/**
 * The MCP endpoint switch on the API Keys tab (#3818): it saves mcp_enabled,
 * can only be switched on with auth on, and once on shows the address an
 * assistant connects to.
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
  check_updates: false,
  check_printer_firmware: false,
};

describe('SettingsPage: MCP endpoint', () => {
  let saves: Record<string, unknown>[];

  function serve(mcp_enabled: boolean) {
    const settings = { ...baseSettings, mcp_enabled };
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

  // /mcp needs auth (#3818), so the switch is only live for a signed-in admin.
  const signInAsAdmin = () => {
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('/api/v1/auth/me', () => HttpResponse.json({
        id: 1, username: 'admin', role: 'admin', is_active: true, is_admin: true,
        groups: [{ id: 1, name: 'Administrators' }], permissions: ['settings:read', 'settings:update', 'api_keys:read'],
        created_at: '2026-01-01T00:00:00Z',
      })),
    );
    setAuthToken('test-token');
  };

  async function openApiKeys() {
    const user = userEvent.setup();
    render(<SettingsPage />);
    await screen.findByText('Date Format');
    await user.click(screen.getByText('API Keys'));
    await screen.findByText('MCP server (AI assistants)');
    // The page suppresses auto-save right after the settings load.
    await new Promise((resolve) => setTimeout(resolve, 200));
    return user;
  }

  it('is off by default and shows no address', async () => {
    serve(false);
    await openApiKeys();

    expect(screen.getByRole('checkbox', { name: 'Enable MCP endpoint' })).not.toBeChecked();
    expect(screen.queryByText(`${window.location.origin}/mcp`)).not.toBeInTheDocument();
  });

  it('switching it on saves mcp_enabled', async () => {
    serve(false);
    signInAsAdmin();
    const user = await openApiKeys();

    await user.click(screen.getByRole('checkbox', { name: 'Enable MCP endpoint' }));

    await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(saves.at(-1)).toMatchObject({ mcp_enabled: true });
  });

  it('cannot be switched on while auth is off, and says why', async () => {
    serve(false);
    await openApiKeys();

    const toggle = screen.getByRole('checkbox', { name: 'Enable MCP endpoint' });
    expect(toggle).toBeDisabled();
    expect(screen.getByText('Needs authentication: turn it on in the Authentication tab first.')).toBeInTheDocument();
  });

  it('a stored "on" can still be switched off while auth is off', async () => {
    serve(true);
    const user = await openApiKeys();

    const toggle = screen.getByRole('checkbox', { name: 'Enable MCP endpoint' });
    expect(toggle).toBeEnabled();
    await user.click(toggle);

    await waitFor(() => expect(saves.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(saves.at(-1)).toMatchObject({ mcp_enabled: false });
  });

  it('switched on, it shows the server address', async () => {
    serve(true);
    await openApiKeys();

    expect(screen.getByText(`${window.location.origin}/mcp`)).toBeInTheDocument();
  });

  describe('settings search', () => {
    const signInWith = (permissions: string[]) => {
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/auth/me', () => HttpResponse.json({
          id: 2, username: 'operator', role: 'user', is_active: true, is_admin: false,
          groups: [{ id: 2, name: 'Operators' }], permissions, created_at: '2026-01-01T00:00:00Z',
        })),
      );
      setAuthToken('test-token');
    };

    async function search(text: string) {
      render(<SettingsPage />);
      await screen.findByRole('heading', { name: 'Settings' });
      await new Promise((resolve) => setTimeout(resolve, 200));
      await userEvent.type(screen.getByPlaceholderText(/Search settings/), text);
      await new Promise((resolve) => setTimeout(resolve, 100));
    }

    it('finds the card for a user who can see it', async () => {
      serve(false);
      signInWith(['settings:read', 'settings:update', 'api_keys:read']);
      await search('model context');

      expect(await screen.findByText('MCP server (AI assistants)', { selector: 'button *, button' })).toBeInTheDocument();
    });

    it('does not lead a user without api_keys:read to a card that is not there', async () => {
      // settings:update shows the API Keys tab, but not the cards on it that need api_keys:read.
      serve(false);
      signInWith(['settings:read', 'settings:update']);
      await search('model context');

      expect(screen.queryByText('MCP server (AI assistants)')).toBeNull();
    });
  });
});
