/**
 * Tests for the SettingsPage component.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { act, fireEvent, render as rtlRender, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter } from 'react-router-dom';
import { render } from '../utils';
import { ThemeProvider } from '../../contexts/ThemeContext';
import { ToastProvider } from '../../contexts/ToastContext';
import { AuthProvider } from '../../contexts/AuthContext';
import { SettingsPage } from '../../pages/SettingsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY, SIDEBAR_ORDER_KEY } from '../../utils/sidebarLayout';
import { setAuthToken } from '../../api/client';

const mockSettings = {
  auto_archive: true,
  save_thumbnails: true,
  capture_finish_photo: true,
  default_filament_cost: 25.0,
  currency: 'USD',
  ams_humidity_good: 40,
  ams_humidity_fair: 60,
  ams_temp_good: 30,
  ams_temp_fair: 35,
  ams_temp_alarm: null,
  time_format: 'system',
  date_format: 'system',
  mqtt_enabled: false,
  mqtt_host: '',
  mqtt_port: 1883,
  spoolman_enabled: false,
  spoolman_url: '',
  ha_enabled: false,
  ha_url: '',
  ha_token: '',
  check_updates: false,
  check_printer_firmware: false,
  bed_cooled_threshold: 35,
};

describe('SettingsPage', () => {
  beforeEach(() => {
    // BrowserRouter shares window.location across tests; reset it so a tab
    // switch in one test (e.g. clicking "Workflow") doesn't carry into
    // sibling tests that expect to land on the default General tab.
    window.history.replaceState({}, '', '/');
    vi.mocked(localStorage.getItem).mockReset();
    vi.mocked(localStorage.setItem).mockReset();
    vi.mocked(localStorage.removeItem).mockReset();
    vi.mocked(localStorage.clear).mockReset();
    localStorage.clear();
    setAuthToken(null);

    server.use(
      http.get('/api/v1/settings/', () => {
        return HttpResponse.json(mockSettings);
      }),
      http.put('/api/v1/settings/', async ({ request }) => {
        const body = await request.json();
        return HttpResponse.json({ ...mockSettings, ...body });
      }),
      http.get('/api/v1/printers/', () => {
        return HttpResponse.json([]);
      }),
      http.get('/api/v1/smart-plugs/', () => {
        return HttpResponse.json([]);
      }),
      http.get('/api/v1/notifications/', () => {
        return HttpResponse.json([]);
      }),
      http.get('/api/v1/api-keys/', () => {
        return HttpResponse.json([]);
      }),
      http.get('/api/v1/mqtt/status', () => {
        return HttpResponse.json({ enabled: false });
      }),
      http.get('/api/v1/virtual-printer/status', () => {
        return HttpResponse.json({ running: false });
      }),
      http.get('/api/v1/auth/status', () => {
        return HttpResponse.json({ auth_enabled: false, requires_setup: false });
      }),
      http.get('/api/v1/external-links/', () => {
        return HttpResponse.json([]);
      })
    );
  });

  describe('rendering', () => {
    it('opens notification settings from the OctoEverywhere readiness link', async () => {
      window.history.replaceState({}, '', '/settings?tab=failure-detection');
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json({
          ...mockSettings,
          octoeverywhere_enabled: true,
          octoeverywhere_api_key: '',
          octoeverywhere_api_key_configured: true,
        })),
      );
      render(<SettingsPage />);

      await userEvent.click(await screen.findByRole('link', { name: 'Configure notifications' }));

      expect(await screen.findByRole('button', { name: /add provider/i })).toBeInTheDocument();
      expect(screen.queryByRole('heading', { name: 'OctoEverywhere AI Detection' })).not.toBeInTheDocument();
      expect(window.location.search).toBe('?tab=notifications');
    });

    it('renders the page title', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        // Use role-based query to avoid conflicts with dropdown options
        expect(screen.getByRole('heading', { name: 'Settings' })).toBeInTheDocument();
      });
    });

    it('shows settings tabs', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        // Use getAllByText since "General" appears both as tab and section heading
        expect(screen.getAllByText('General').length).toBeGreaterThan(0);
        expect(screen.getByText('Smart Plugs')).toBeInTheDocument();
        expect(screen.getAllByText('Notifications').length).toBeGreaterThan(0);
        expect(screen.getAllByText('Filament').length).toBeGreaterThan(0);
        expect(screen.getByText('Network')).toBeInTheDocument();
        expect(screen.getByText('API Keys')).toBeInTheDocument();
      });
    });
  });

  describe('finish photo plate restore (#2547)', () => {
    const restoreLabel = 'Restore plate for finish photo';

    it('offers the toggle while finish photos are enabled', async () => {
      render(<SettingsPage />);

      expect(await screen.findByText(restoreLabel)).toBeInTheDocument();
    });

    it('hides the toggle when finish photos are switched off', async () => {
      // It only describes how the finish photo is framed, so it is meaningless
      // when no finish photo is taken at all.
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...mockSettings, capture_finish_photo: false })
        )
      );
      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Settings' });
      await waitFor(() => {
        expect(screen.queryByText(restoreLabel)).not.toBeInTheDocument();
      });
    });

    it('defaults to on when the backend has never stored the setting', async () => {
      // Existing installs have no row for it; the UI must not read that as off.
      render(<SettingsPage />);

      const label = await screen.findByText(restoreLabel);
      const row = label.closest('div')!.parentElement!;
      expect(within(row).getByRole('checkbox')).toBeChecked();
    });

    it('sends the new value on save', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );
      render(<SettingsPage />);

      const label = await screen.findByText(restoreLabel);
      // The page suppresses auto-save for 100ms after the settings load, so a
      // click landing inside that window is swallowed with no re-trigger.
      await new Promise((resolve) => setTimeout(resolve, 200));
      const row = label.closest('div')!.parentElement!;
      await userEvent.click(within(row).getByRole('checkbox'));

      // The page auto-saves on a 500ms debounce, so the default 1s waitFor
      // window is only just wide enough — give the request room to land.
      // Wait for the value, not just any save: on a loaded runner the page can
      // save the external_url it detected before the click lands.
      await waitFor(() => {
        expect(saved?.finish_photo_restore_plate).toBe(false);
      }, { timeout: 3000 });
    });
  });

  describe('delete timelapses from the printer (#2842)', () => {
    const deleteLabel = 'Delete timelapses from the printer after archiving';

    it('defaults to off when the backend has never stored the setting', async () => {
      render(<SettingsPage />);

      const label = await screen.findByText(deleteLabel);
      const row = label.closest('div')!.parentElement!;
      expect(within(row).getByRole('checkbox')).not.toBeChecked();
    });

    it('sends on on save', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );
      render(<SettingsPage />);

      const label = await screen.findByText(deleteLabel);
      await new Promise((resolve) => setTimeout(resolve, 200));
      const row = label.closest('div')!.parentElement!;
      await userEvent.click(within(row).getByRole('checkbox'));

      await waitFor(() => {
        expect(saved?.delete_timelapse_from_printer).toBe(true);
      }, { timeout: 3000 });
    });
  });

  describe('electricity price source (#1251)', () => {
    const haSettings = {
      ...mockSettings,
      ha_enabled: true,
      energy_cost_per_kwh: 0.42,
      energy_price_source: 'homeassistant',
      energy_price_ha_entity: 'sensor.amber_general_price',
    };

    beforeEach(() => {
      server.use(
        http.get('/api/v1/ha-sensors/entities', () =>
          HttpResponse.json([
            { entity_id: 'sensor.amber_general_price', friendly_name: 'Amber price', state: '0.42', domain: 'sensor', device_class: null, unit_of_measurement: 'AUD/kWh' },
            { entity_id: 'sensor.room_temperature', friendly_name: 'Room', state: '21', domain: 'sensor', device_class: 'temperature', unit_of_measurement: '°C' },
          ])
        )
      );
    });

    it('offers a fixed price by default, with no sensor field', async () => {
      render(<SettingsPage />);

      const input = (await screen.findByText('Electricity cost per kWh')).parentElement!.querySelector('input')!;
      expect(input).not.toBeDisabled();
      expect(screen.queryByPlaceholderText('sensor.electricity_price')).not.toBeInTheDocument();
    });

    it('shows the sensor and the last price read, read-only, with Home Assistant as the source', async () => {
      server.use(http.get('/api/v1/settings/', () => HttpResponse.json(haSettings)));
      render(<SettingsPage />);

      expect(await screen.findByPlaceholderText('sensor.electricity_price')).toHaveValue('sensor.amber_general_price');
      const input = screen.getByText('Last price read per kWh').parentElement!.querySelector('input')!;
      expect(input).toBeDisabled();
      expect(input).toHaveValue(0.42);
      // Only price sensors are suggested, not every sensor in Home Assistant.
      await waitFor(() => {
        const options = document.querySelectorAll('#ha-price-entities option');
        expect(Array.from(options).map((o) => o.getAttribute('value'))).toEqual(['sensor.amber_general_price']);
      });
    });

    it('warns when Home Assistant is not connected', async () => {
      server.use(http.get('/api/v1/settings/', () => HttpResponse.json({ ...haSettings, ha_enabled: false })));
      render(<SettingsPage />);

      expect(await screen.findByText(/Home Assistant is not set up/)).toBeInTheDocument();
    });

    it('does not send its stale copy of a price read from Home Assistant', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json(haSettings)),
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...haSettings, ...saved });
        })
      );
      render(<SettingsPage />);

      const label = await screen.findByText('Restore plate for finish photo');
      await new Promise((resolve) => setTimeout(resolve, 200));
      await userEvent.click(within(label.closest('div')!.parentElement!).getByRole('checkbox'));

      // The save the click made, not the external_url one that can come first.
      await waitFor(() => {
        expect(saved?.finish_photo_restore_plate).toBe(false);
      }, { timeout: 3000 });
      expect(saved!).not.toHaveProperty('energy_cost_per_kwh');
      expect(saved!.energy_price_source).toBe('homeassistant');
      expect(saved!.energy_price_ha_entity).toBe('sensor.amber_general_price');
    });
  });

  describe('general settings', () => {
    it('shows date format setting', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Date Format')).toBeInTheDocument();
      });
    });

    it('shows time format setting', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Time Format')).toBeInTheDocument();
      });
    });

    it('no longer offers Camera View Mode, which moved to the printer card', async () => {
      // The camera button on each printer card is a split control now, so the
      // choice is made per stream rather than once for the whole install. The
      // External Cameras section is still here, which is what keeps this from
      // passing merely because the Camera card failed to render.
      window.history.replaceState({}, '', '/?tab=camera');
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('External Cameras')).toBeInTheDocument();
      });
      expect(screen.queryByText('Camera View Mode')).toBeNull();
    });

    it('shows default printer setting', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Default Printer')).toBeInTheDocument();
      });
    });

    it('shows preferred slicer setting on Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));
      await user.click(await screen.findByText('Slicer & Pipelines'));

      await waitFor(() => {
        expect(screen.getByText('Preferred Slicer')).toBeInTheDocument();
      });
    });

    it('shows slicer dropdown with both options on Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));
      await user.click(await screen.findByText('Slicer & Pipelines'));

      await waitFor(() => {
        const slicerSelect = screen.getAllByDisplayValue('Bambu Studio');
        expect(slicerSelect.length).toBeGreaterThan(0);
      });
    });

    it('shows appearance section', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Appearance')).toBeInTheDocument();
      });
    });

    it('shows updates section with firmware toggle', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Updates')).toBeInTheDocument();
        expect(screen.getByText('Check for updates')).toBeInTheDocument();
        expect(screen.getByText('Check printer firmware')).toBeInTheDocument();
      });
    });

    it('hides a Bambuddy sidebar page from Sidebar', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Sidebar' });
      await screen.findAllByText('Visible in sidebar');

      vi.mocked(localStorage.setItem).mockClear();
      await user.click((await screen.findAllByLabelText('Hide page'))[0]);

      expect(localStorage.setItem).toHaveBeenCalledWith(SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY, JSON.stringify(['printers']));
      expect(screen.getByText('Hidden from sidebar')).toBeInTheDocument();
    });

    it('shows a previously hidden Bambuddy sidebar page from Sidebar', async () => {
      vi.mocked(localStorage.getItem).mockImplementation((key) => {
        if (key === SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY) return JSON.stringify(['printers']);
        return null;
      });

      const user = userEvent.setup();
      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Sidebar' });
      await screen.findByText('Hidden from sidebar');

      vi.mocked(localStorage.setItem).mockClear();
      await user.click(await screen.findByLabelText('Show page'));

      expect(localStorage.setItem).toHaveBeenCalledWith(SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY, JSON.stringify([]));
      expect(screen.getAllByText('Visible in sidebar').length).toBeGreaterThan(0);
    });

    it('does not allow Settings to be hidden from Sidebar', async () => {
      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Sidebar' });
      await screen.findByText('Required in sidebar');

      const settingsVisibilityButton = await screen.findByLabelText('Settings cannot be hidden');
      expect(settingsVisibilityButton).toBeDisabled();
      expect(screen.getByText('Required in sidebar')).toBeInTheDocument();
    });

    it('presents external links and Bambuddy pages in saved sidebar order', async () => {
      vi.mocked(localStorage.getItem).mockImplementation((key) => {
        if (key === SIDEBAR_ORDER_KEY) return JSON.stringify(['ext-7', 'printers', 'settings']);
        return null;
      });
      server.use(
        http.get('/api/v1/external-links/', () =>
          HttpResponse.json([
            {
              id: 7,
              name: 'Docs',
              url: 'https://docs.example.test',
              icon: 'Link',
              open_in_new_tab: true,
              custom_icon: null,
              sort_order: 0,
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ]),
        ),
      );

      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Sidebar' });
      const docs = await screen.findByText('Docs');
      const printers = screen.getAllByText('Printers').find(element => element.closest('[draggable="true"]'));

      expect(printers).toBeDefined();
      expect(docs.compareDocumentPosition(printers) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    });

    it('saves mixed Sidebar order when items are dragged', async () => {
      server.use(
        http.get('/api/v1/external-links/', () =>
          HttpResponse.json([
            {
              id: 7,
              name: 'Docs',
              url: 'https://docs.example.test',
              icon: 'Link',
              open_in_new_tab: true,
              custom_icon: null,
              sort_order: 0,
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ]),
        ),
      );

      render(<SettingsPage />);

      await screen.findByRole('heading', { name: 'Sidebar' });
      const docsRow = (await screen.findByText('Docs')).closest('[draggable="true"]');
      const printersRow = screen.getAllByText('Printers')
        .find(element => element.closest('[draggable="true"]'))
        ?.closest('[draggable="true"]');

      expect(docsRow).not.toBeNull();
      expect(printersRow).not.toBeNull();

      vi.mocked(localStorage.setItem).mockClear();
      const dataTransfer = {
        effectAllowed: '',
        dropEffect: '',
        setData: vi.fn(),
      };
      fireEvent.dragStart(docsRow!, { dataTransfer });
      fireEvent.dragOver(printersRow!, { dataTransfer });
      fireEvent.drop(printersRow!, { dataTransfer });

      expect(localStorage.setItem).toHaveBeenCalledWith(
        SIDEBAR_ORDER_KEY,
        JSON.stringify(['ext-7', 'printers', 'inventory', 'archives', 'queue', 'projects', 'files', 'makerworld', 'profiles', 'maintenance', 'stats', 'finance', 'notifications', 'settings']),
      );
    });

    it('resets Sidebar to all pages first and configured links at the bottom', async () => {
      vi.mocked(localStorage.getItem).mockImplementation((key) => {
        if (key === SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY) return JSON.stringify(['printers', 'stats']);
        if (key === SIDEBAR_ORDER_KEY) return JSON.stringify(['ext-7', 'settings', 'printers']);
        return null;
      });
      server.use(
        http.get('/api/v1/external-links/', () =>
          HttpResponse.json([
            {
              id: 7,
              name: 'Docs',
              url: 'https://docs.example.test',
              icon: 'Link',
              open_in_new_tab: true,
              custom_icon: null,
              sort_order: 0,
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ]),
        ),
      );

      const user = userEvent.setup();
      render(<SettingsPage />);

      const heading = await screen.findByRole('heading', { name: 'Sidebar' });
      const card = heading.closest('#card-sidebar-links');
      expect(card).not.toBeNull();
      await screen.findByText('Docs');

      vi.mocked(localStorage.setItem).mockClear();
      await user.click(within(card as HTMLElement).getByRole('button', { name: /reset/i }));

      expect(localStorage.setItem).toHaveBeenCalledWith(SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY, JSON.stringify([]));
      expect(localStorage.setItem).toHaveBeenCalledWith(
        SIDEBAR_ORDER_KEY,
        JSON.stringify(['printers', 'inventory', 'archives', 'queue', 'projects', 'files', 'makerworld', 'profiles', 'maintenance', 'stats', 'finance', 'notifications', 'settings', 'ext-7']),
      );

      const settingsRow = screen.getAllByText('Settings')
        .find(element => element.closest('[draggable="true"]'))
        ?.closest('[draggable="true"]');
      const docsRow = screen.getByText('Docs').closest('[draggable="true"]');
      expect(settingsRow).not.toBeNull();
      expect(docsRow).not.toBeNull();
      expect(settingsRow!.compareDocumentPosition(docsRow!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(screen.queryByText('Hidden from sidebar')).not.toBeInTheDocument();
    });

    it('sets the current Sidebar order as the backend default for settings admins', async () => {
      let defaultSidebarOrderPayload: string | null = null;
      vi.mocked(localStorage.getItem).mockImplementation((key) => {
        if (key === SIDEBAR_HIDDEN_SYSTEM_ITEMS_KEY) return JSON.stringify(['stats']);
        return null;
      });

      server.use(
        http.get('/api/v1/auth/status', () =>
          HttpResponse.json({ auth_enabled: true, requires_setup: false }),
        ),
        http.get('/api/v1/auth/me', () =>
          HttpResponse.json({
            id: 1,
            username: 'admin',
            role: 'admin',
            is_active: true,
            is_admin: false,
            groups: [{ id: 1, name: 'Administrators' }],
            permissions: ['settings:update'],
            created_at: '2026-01-01T00:00:00Z',
          }),
        ),
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...mockSettings, default_sidebar_order: '' }),
        ),
        http.put('/api/v1/settings/', async ({ request }) => {
          const body = await request.json() as { default_sidebar_order?: string };
          defaultSidebarOrderPayload = body.default_sidebar_order ?? null;
          return HttpResponse.json({ ...mockSettings, ...body });
        }),
      );
      setAuthToken('test-token');

      const user = userEvent.setup();
      render(<SettingsPage />);

      const heading = await screen.findByRole('heading', { name: 'Sidebar' });
      const card = heading.closest('#card-sidebar-links');
      expect(card).not.toBeNull();

      await user.click(within(card as HTMLElement).getByRole('switch', { name: 'Set Default' }));

      await waitFor(() => {
        expect(defaultSidebarOrderPayload).not.toBeNull();
      });
      expect(JSON.parse(defaultSidebarOrderPayload!)).toEqual({
        order: [
          'printers',
          'inventory',
          'archives',
          'queue',
          'projects',
          'files',
          'makerworld',
          'profiles',
          'maintenance',
          'stats',
          'finance',
          'notifications',
          'settings',
        ],
        hiddenSystemItemIds: ['stats'],
      });
    });
  });

  describe('update CTA per deployment shape', () => {
    // The update card branches on the deployment shape returned by
    // /updates/check. Each branch is mutually exclusive — verify the right
    // one wins so HA addon users never see the docker-compose snippet
    // (which they can't run from inside an HA addon container) and Docker
    // users never see the in-app Install button (which would no-op).
    const renderWithUpdateCheck = async (
      checkBody: Record<string, unknown>,
      settingsOverrides: Record<string, unknown> = {},
    ) => {
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...mockSettings, check_updates: true, ...settingsOverrides }),
        ),
        http.get('/api/v1/updates/check', () => HttpResponse.json(checkBody)),
      );
      render(<SettingsPage />);
      await waitFor(() => {
        expect(screen.getByText('Updates')).toBeInTheDocument();
      });
    };

    it('shows the HA Supervisor message when running as an HA addon', async () => {
      await renderWithUpdateCheck({
        update_available: true,
        current_version: '0.2.4',
        latest_version: '0.2.5',
        release_name: '0.2.5',
        release_notes: '',
        release_url: 'https://example.invalid/r',
        published_at: '2099-01-01T00:00:00Z',
        is_docker: true,
        is_ha_addon: true,
        update_method: 'ha_addon',
      });

      await waitFor(() => {
        expect(
          screen.getByText(/Home Assistant Supervisor/i),
        ).toBeInTheDocument();
      });
      // Docker hint must NOT render — HA branch wins.
      expect(screen.queryByText('docker compose pull && docker compose up -d')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /install update/i })).not.toBeInTheDocument();
    });

    it('shows the docker-compose snippet for Docker (non-HA) deployments', async () => {
      await renderWithUpdateCheck({
        update_available: true,
        current_version: '0.2.4',
        latest_version: '0.2.5',
        release_name: '0.2.5',
        release_notes: '',
        release_url: 'https://example.invalid/r',
        published_at: '2099-01-01T00:00:00Z',
        is_docker: true,
        is_ha_addon: false,
        update_method: 'docker',
      });

      await waitFor(() => {
        expect(screen.getByText('docker compose pull && docker compose up -d')).toBeInTheDocument();
      });
      expect(screen.queryByText(/Home Assistant Supervisor/i)).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /install update/i })).not.toBeInTheDocument();
    });

    // #2664: the bare command only works if the user is already standing in
    // the directory holding their compose file, which is exactly the thing
    // they came to the page not knowing.
    const DOCKER_CHECK = {
      update_available: true,
      current_version: '0.2.4',
      latest_version: '0.2.5',
      release_name: '0.2.5',
      release_notes: '',
      release_url: 'https://example.invalid/r',
      published_at: '2099-01-01T00:00:00Z',
      is_docker: true,
      is_ha_addon: false,
      update_method: 'docker',
    };

    it('prefixes the command with cd when the backend detected a compose directory', async () => {
      await renderWithUpdateCheck({ ...DOCKER_CHECK, compose_dir_detected: '/opt/bambuddy' });

      await waitFor(() => {
        expect(
          screen.getByText('cd /opt/bambuddy && docker compose pull && docker compose up -d'),
        ).toBeInTheDocument();
      });
    });

    it('prefers the saved directory over the detected one', async () => {
      await renderWithUpdateCheck(
        { ...DOCKER_CHECK, compose_dir_detected: '/opt/guessed' },
        { docker_compose_dir: '/srv/stacks/bambuddy' },
      );

      await waitFor(() => {
        expect(
          screen.getByText('cd /srv/stacks/bambuddy && docker compose pull && docker compose up -d'),
        ).toBeInTheDocument();
      });
      expect(screen.queryByText(/\/opt\/guessed/)).not.toBeInTheDocument();
    });

    it('quotes a directory containing a space so the cd does not split', async () => {
      await renderWithUpdateCheck(DOCKER_CHECK, { docker_compose_dir: '/srv/bambu buddy' });

      await waitFor(() => {
        expect(
          screen.getByText('cd "/srv/bambu buddy" && docker compose pull && docker compose up -d'),
        ).toBeInTheDocument();
      });
    });

    it('copies the full command including the cd', async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
      Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true });

      await renderWithUpdateCheck({ ...DOCKER_CHECK, compose_dir_detected: '/opt/bambuddy' });

      const copy = await screen.findByRole('button', { name: /copy update command/i });
      await userEvent.click(copy);

      expect(writeText).toHaveBeenCalledWith(
        'cd /opt/bambuddy && docker compose pull && docker compose up -d',
      );
    });

    it('offers an editable compose directory field seeded with the detected path', async () => {
      await renderWithUpdateCheck({ ...DOCKER_CHECK, compose_dir_detected: '/opt/bambuddy' });

      const field = await screen.findByPlaceholderText('/opt/bambuddy');
      // Placeholder, not value — the detected path is a guess the user has
      // not accepted, so saving must not silently adopt it.
      expect(field).toHaveValue('');
    });

    it('shows the installer-download link for Windows installer installs', async () => {
      const downloadUrl =
        'https://github.com/maziggy/bambuddy/releases/download/v0.2.5/bambuddy-0.2.5-windows-x64-setup.exe';
      await renderWithUpdateCheck({
        update_available: true,
        current_version: '0.2.4',
        latest_version: '0.2.5',
        release_name: '0.2.5',
        release_notes: '',
        release_url: 'https://github.com/maziggy/bambuddy/releases/tag/v0.2.5',
        published_at: '2099-01-01T00:00:00Z',
        is_docker: false,
        is_ha_addon: false,
        is_windows_installer: true,
        update_method: 'windows_installer',
        installer_download_url: downloadUrl,
      });

      const link = await screen.findByRole('link', { name: /download installer for v0\.2\.5/i });
      expect(link).toHaveAttribute('href', downloadUrl);
      expect(link).toHaveAttribute('target', '_blank');
      expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'));
      // The in-app update button must NOT render — the git-fetch path can't
      // work from an installer payload.
      expect(screen.queryByRole('button', { name: /install update/i })).not.toBeInTheDocument();
      expect(screen.queryByText(/Home Assistant Supervisor/i)).not.toBeInTheDocument();
      expect(screen.queryByText('docker compose pull && docker compose up -d')).not.toBeInTheDocument();
    });
  });

  describe('tabs navigation', () => {
    it('can switch to Network tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      // Wait for settings to load first
      await waitFor(() => {
        expect(screen.getByText('Date Format')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Network'));

      await waitFor(() => {
        // Network tab contains MQTT Publishing section
        expect(screen.getByText('MQTT Publishing')).toBeInTheDocument();
      });
    });

    it('can switch to Smart Plugs tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Smart Plugs')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Smart Plugs'));

      await waitFor(() => {
        expect(screen.getByText('Add Smart Plug')).toBeInTheDocument();
      });
    });

    it('can switch to Notifications tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Notifications').length).toBeGreaterThan(0);
      });

      // Click the tab button (not the mobile dropdown option)
      const notificationButtons = screen.getAllByText('Notifications');
      const tabButton = notificationButtons.find(el => el.tagName === 'BUTTON') || notificationButtons[0];
      await user.click(tabButton);

      await waitFor(() => {
        expect(screen.getByText('Add Provider')).toBeInTheDocument();
      });
    });

    it('can switch to Filament tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Filament').length).toBeGreaterThan(0);
      });

      await user.click(screen.getAllByText('Filament')[0]);

      await waitFor(() => {
        expect(screen.getByText('AMS Display Thresholds')).toBeInTheDocument();
      });
    });

    // #2770: an AMS reads 15-20% while its own heater runs, so a drying
    // threshold set below that can never be met and auto-drying ends one
    // cycle only to arm the next. The default of 60 must stay quiet.
    const openFilamentTab = async (humidityFair: number) => {
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...mockSettings, ams_humidity_fair: humidityFair })
        )
      );
      const user = userEvent.setup();
      render(<SettingsPage />);
      await waitFor(() => {
        expect(screen.getAllByText('Filament').length).toBeGreaterThan(0);
      });
      await user.click(screen.getAllByText('Filament')[0]);
      await waitFor(() => {
        expect(screen.getByText('AMS Display Thresholds')).toBeInTheDocument();
      });
    };

    it('warns when the humidity threshold is below what a drying AMS reports', async () => {
      await openFilamentTab(14);

      expect(await screen.findByText(/Auto-drying cannot reach this value/)).toBeInTheDocument();
    });

    it('stays quiet for a humidity threshold auto-drying can actually reach', async () => {
      await openFilamentTab(60);

      expect(screen.queryByText(/Auto-drying cannot reach this value/)).not.toBeInTheDocument();
    });

    // #2905: the alarm threshold is a separate value from the Fair display
    // band, and unset means "use Fair" rather than "never alarm". Everything
    // below turns on telling those two apart.
    const openFilamentTabWith = async (overrides: Record<string, unknown>) => {
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json({ ...mockSettings, ...overrides }))
      );
      const user = userEvent.setup();
      render(<SettingsPage />);
      await waitFor(() => {
        expect(screen.getAllByText('Filament').length).toBeGreaterThan(0);
      });
      await user.click(screen.getAllByText('Filament')[0]);
      await waitFor(() => {
        expect(screen.getByText('AMS Display Thresholds')).toBeInTheDocument();
      });
    };

    const alarmInput = () =>
      within(screen.getByText('Alarm above').parentElement!).getByRole('spinbutton');

    it('shows the fair threshold as the placeholder while the alarm threshold is unset', async () => {
      // The fallback has to be visible in the field itself. Blank with no hint
      // reads as "no alarm", which is the opposite of what unset does.
      await openFilamentTabWith({ ams_temp_fair: 38, ams_temp_alarm: null });

      const input = alarmInput();
      expect(input).toHaveValue(null);
      expect(input).toHaveAttribute('placeholder', '38');
    });

    it('sends the typed alarm threshold on save', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );
      await openFilamentTabWith({ ams_temp_alarm: null });
      // The page suppresses auto-save for 100ms after the settings load.
      await new Promise((resolve) => setTimeout(resolve, 200));

      await userEvent.type(alarmInput(), '45');

      // Assert on the value rather than merely on a save having happened: two
      // keystrokes can straddle the 500ms debounce on a slow runner, and the
      // first save would then carry 4. Waiting for 45 rides that out.
      await waitFor(() => {
        expect(saved?.ams_temp_alarm).toBe(45);
      }, { timeout: 3000 });
    });

    it('sends null when the alarm threshold is cleared', async () => {
      // The one path the backend tests cannot reach on their own: clearing has
      // to send an explicit null, not omit the key, or the old threshold stays.
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );
      await openFilamentTabWith({ ams_temp_alarm: 45 });
      await new Promise((resolve) => setTimeout(resolve, 200));

      await userEvent.clear(alarmInput());

      await waitFor(() => {
        expect(saved).not.toBeNull();
        expect(saved!.ams_temp_alarm).toBeNull();
      }, { timeout: 3000 });
    });

    it('warns that a non-positive alarm threshold is ignored', async () => {
      // The backend refuses <= 0 and falls back to Fair. Saying so beats a min=
      // attribute the browser only enforces on submit.
      await openFilamentTabWith({ ams_temp_alarm: 0 });

      expect(await screen.findByText(/A threshold of 0 or less is ignored/)).toBeInTheDocument();
    });

    it('stays quiet for an alarm threshold the backend will honour', async () => {
      await openFilamentTabWith({ ams_temp_alarm: 45 });

      expect(screen.queryByText(/A threshold of 0 or less is ignored/)).not.toBeInTheDocument();
    });
  });

  describe('Workflow tab', () => {
    it('can switch to Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));

      await waitFor(() => {
        expect(screen.getByText('Staggered Start')).toBeInTheDocument();
      });
    });

    it('shows stagger settings on Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));

      await waitFor(() => {
        expect(screen.getByText('Staggered Start')).toBeInTheDocument();
        expect(screen.getByText('Group size')).toBeInTheDocument();
        expect(screen.getByText('Interval (minutes)')).toBeInTheDocument();
      });
    });

    it('shows auto-drying settings on Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));

      await waitFor(() => {
        expect(screen.getByText('Queue Auto-Drying')).toBeInTheDocument();
      });
    });

    it('shows per-filament humidity threshold editor on Workflow tab (#1605)', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));

      await waitFor(() => {
        expect(screen.getByText('Humidity Thresholds')).toBeInTheDocument();
        // Default row is unique to the humidity editor (drying presets has no
        // default row), so we can pin it without disambiguating from the
        // adjacent drying-presets table that also lists PLA/ASA/etc.
        expect(screen.getByText('Default (unknown types)')).toBeInTheDocument();
        // Filament rows render in both tables — assert by count instead of
        // a single getByText. 8 default filaments × 2 tables = 16 PLAs etc.
        expect(screen.getAllByText('PLA').length).toBeGreaterThanOrEqual(2);
        expect(screen.getAllByText('ASA').length).toBeGreaterThanOrEqual(2);
      });
    });

    it('shows default print options on Workflow tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));
      await user.click(await screen.findByText('Printing'));

      await waitFor(() => {
        expect(screen.getByText('Default Print Options')).toBeInTheDocument();
        expect(screen.getByText('Bed Levelling')).toBeInTheDocument();
        expect(screen.getByText('Flow Calibration')).toBeInTheDocument();
        expect(screen.getByText('Vibration Calibration')).toBeInTheDocument();
        expect(screen.getByText('First Layer Inspection')).toBeInTheDocument();
        expect(screen.getByText('Timelapse')).toBeInTheDocument();
      });
    });

    it('shows default print options description', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Workflow'));
      await user.click(await screen.findByText('Printing'));

      await waitFor(() => {
        expect(screen.getByText(/overridden per print in the print dialog/)).toBeInTheDocument();
      });
    });
  });

  describe('sustained-minutes input drafts while typing (#2518)', () => {
    const openWorkflowTab = async (user: ReturnType<typeof userEvent.setup>) => {
      render(<SettingsPage />);
      await waitFor(() => {
        expect(screen.getByText('Workflow')).toBeInTheDocument();
      });
      await user.click(screen.getByText('Workflow'));
      await waitFor(() => {
        expect(screen.getByText('Queue Auto-Drying')).toBeInTheDocument();
      });
      // 15 is unique to this input in the mock settings below
      return screen.getByDisplayValue('15') as HTMLInputElement;
    };

    beforeEach(() => {
      server.use(
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            ...mockSettings,
            ambient_drying_enabled: true,
            ambient_drying_sustained_minutes: 15,
          });
        })
      );
    });

    it('seeds a new sustained wait at 15 minutes when enabled from off', async () => {
      const user = userEvent.setup();
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({
            ...mockSettings,
            ambient_drying_enabled: true,
            ambient_drying_sustained_minutes: 0,
          })
        ),
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );

      render(<SettingsPage />);
      await user.click(await screen.findByText('Workflow'));
      const label = await screen.findByText('Require sustained humidity');
      const row = label.closest('div')!.parentElement!;
      const toggle = within(row).getByRole('checkbox');
      expect(toggle).not.toBeChecked();

      // Wait out the page's initial-load save suppression before toggling.
      await new Promise((resolve) => setTimeout(resolve, 200));
      await user.click(toggle);

      expect(toggle).toBeChecked();
      expect(screen.getByDisplayValue('15')).toBeInTheDocument();
      // Wait for the value, not just any save: on a loaded runner the page can
      // save the external_url it detected before the click lands.
      await waitFor(() => {
        expect(saved?.ambient_drying_sustained_minutes).toBe(15);
      }, { timeout: 3000 });
    });

    it('clearing the field does not snap it to a value mid-edit', async () => {
      const user = userEvent.setup();
      const input = await openWorkflowTab(user);

      await user.clear(input);
      // The old per-keystroke clamp rewrote '' to 10 immediately.
      expect(input.value).toBe('');
    });

    it('intermediate below-minimum digits are not rewritten while typing', async () => {
      const user = userEvent.setup();
      const input = await openWorkflowTab(user);

      await user.clear(input);
      await user.type(input, '2');
      // The old clamp turned the '2' (on the way to '25') into 5.
      expect(input.value).toBe('2');
      await user.type(input, '5');
      expect(input.value).toBe('25');

      await user.tab();
      await waitFor(() => {
        expect(input.value).toBe('25');
      });
    });

    it('blur with an empty field reverts to the saved value instead of inventing one', async () => {
      const user = userEvent.setup();
      const input = await openWorkflowTab(user);

      await user.clear(input);
      await user.tab();
      await waitFor(() => {
        expect(input.value).toBe('15');
      });
    });

    it('still clamps an out-of-range value on blur', async () => {
      const user = userEvent.setup();
      const input = await openWorkflowTab(user);

      await user.clear(input);
      await user.type(input, '500');
      await user.tab();
      await waitFor(() => {
        expect(input.value).toBe('240');
      });
    });
  });

  describe('API Keys tab', () => {
    it('can switch to API Keys tab', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByText('API Keys')).toBeInTheDocument();
      });

      await user.click(screen.getByText('API Keys'));

      await waitFor(() => {
        // Button text is "Create Key"
        expect(screen.getByText('Create Key')).toBeInTheDocument();
      });
    });
  });

  describe('SpoolBuddy tab badge', () => {
    const baseDevice = {
      id: 1,
      device_id: 'sb-0001',
      hostname: 'sb-kitchen',
      ip_address: '10.0.0.1',
      backend_url: null,
      firmware_version: '1.0.0',
      has_nfc: true,
      has_scale: true,
      tare_offset: 0,
      calibration_factor: 1.0,
      nfc_reader_type: null,
      nfc_connection: null,
      display_brightness: 100,
      display_blank_timeout: 0,
      has_backlight: false,
      last_calibrated_at: null,
      last_seen: new Date().toISOString(),
      pending_command: null,
      nfc_ok: true,
      scale_ok: true,
      uptime_s: 100,
      update_status: null,
      update_message: null,
      system_stats: null,
      online: true,
      created_at: '2024-01-01T00:00:00Z',
      updated_at: '2024-01-01T00:00:00Z',
    };

    it('shows device count and green bullet when at least one device is online', async () => {
      server.use(
        http.get('/api/v1/spoolbuddy/devices', () => {
          return HttpResponse.json([
            { ...baseDevice, id: 1, device_id: 'sb-0001', hostname: 'sb-kitchen', online: true },
            { ...baseDevice, id: 2, device_id: 'sb-0002', hostname: 'sb-ghost', online: false },
          ]);
        })
      );
      render(<SettingsPage />);

      // Find the tab button (not the header) — it's the <button> containing the SpoolBuddy text
      const tabButton = await waitFor(() => {
        const buttons = screen.getAllByRole('button').filter((b) => b.textContent?.includes('SpoolBuddy'));
        expect(buttons.length).toBeGreaterThan(0);
        return buttons[0];
      });

      // Count pill rendered
      await waitFor(() => {
        expect(tabButton.textContent).toContain('2');
      });

      // Green status bullet (at least one device online)
      await waitFor(() => {
        expect(tabButton.querySelector('.bg-green-400')).not.toBeNull();
      });
    });

    it('shows gray bullet when all devices are offline', async () => {
      server.use(
        http.get('/api/v1/spoolbuddy/devices', () => {
          return HttpResponse.json([{ ...baseDevice, online: false }]);
        })
      );
      render(<SettingsPage />);

      const tabButton = await waitFor(() => {
        const buttons = screen.getAllByRole('button').filter((b) => b.textContent?.includes('SpoolBuddy'));
        expect(buttons.length).toBeGreaterThan(0);
        return buttons[0];
      });

      await waitFor(() => {
        expect(tabButton.querySelector('.bg-gray-500')).not.toBeNull();
        expect(tabButton.querySelector('.bg-green-400')).toBeNull();
      });
    });

    it('hides the count pill when no devices are registered', async () => {
      server.use(
        http.get('/api/v1/spoolbuddy/devices', () => HttpResponse.json([]))
      );
      render(<SettingsPage />);

      const tabButton = await waitFor(() => {
        const buttons = screen.getAllByRole('button').filter((b) => b.textContent?.includes('SpoolBuddy'));
        expect(buttons.length).toBeGreaterThan(0);
        return buttons[0];
      });

      // The only numeric content should NOT be present — tab label only
      await waitFor(() => {
        expect(tabButton.textContent).toBe('SpoolBuddy');
      });
    });
  });

  describe('API Keys tab — delete flow', () => {
    // Without setQueryData on success the deleted row stayed visible until a
    // manual reload — invalidateQueries didn't reliably trigger a UI swap on
    // every browser. Pin the synchronous-removal contract here.
    it('removes a deleted key from the list without a page reload', async () => {
      const initialKeys = [
        {
          id: 42,
          name: 'CI deploy key',
          key_prefix: 'bk_abcd1234',
          can_queue: true,
          can_control_printer: false,
          can_read_status: true,
          printer_ids: null,
          enabled: true,
          last_used: null,
          created_at: '2026-01-01T00:00:00Z',
          expires_at: null,
        },
      ];

      let deleteCallCount = 0;
      server.use(
        http.get('/api/v1/api-keys/', () => HttpResponse.json(initialKeys)),
        http.delete('/api/v1/api-keys/:id', ({ params }) => {
          deleteCallCount += 1;
          expect(params.id).toBe('42');
          return HttpResponse.json({ message: 'API key deleted' });
        })
      );

      const user = userEvent.setup();
      render(<SettingsPage />);

      // Switch to API Keys tab. Both desktop tab + mobile dropdown render
      // the label, so just grab the button form.
      await waitFor(() => {
        expect(screen.getAllByText('API Keys').length).toBeGreaterThan(0);
      });
      const tabButton = screen.getAllByText('API Keys').find((el) => el.tagName === 'BUTTON');
      expect(tabButton).toBeDefined();
      await user.click(tabButton!);

      // Key is listed
      await waitFor(() => {
        expect(screen.getByText('CI deploy key')).toBeInTheDocument();
      });

      // Click the trash button on the row
      const cards = screen.getByText('CI deploy key').closest('.flex.items-center.justify-between');
      expect(cards).not.toBeNull();
      const trashButton = cards!.querySelectorAll('button');
      await user.click(trashButton[trashButton.length - 1]);

      // Confirm the deletion in the modal
      const confirmButton = await screen.findByRole('button', { name: /delete/i });
      await user.click(confirmButton);

      // The deleted key disappears from the list immediately — no manual
      // reload required. setQueryData drops it before any refetch could fire.
      await waitFor(() => {
        expect(screen.queryByText('CI deploy key')).not.toBeInTheDocument();
      });

      expect(deleteCallCount).toBe(1);
    });
  });

  describe('API Keys tab — #1182 cloud access + ownership UI', () => {
    // The list now exposes two new bits of information per row:
    //   - "Cloud" badge when can_access_cloud=true
    //   - "Legacy" badge when user_id IS NULL (created before per-user ownership)
    // These tell the operator at a glance which keys can read /cloud/* data
    // and which keys need to be recreated to gain that capability.
    it('renders the Cloud badge for keys with can_access_cloud=true and the Legacy badge for ownerless keys', async () => {
      const keys = [
        {
          id: 1,
          name: 'cloud-reader',
          key_prefix: 'bk_cloud123',
          user_id: 7,
          can_queue: false,
          can_control_printer: false,
          can_read_status: true,
          can_access_cloud: true,
          printer_ids: null,
          enabled: true,
          last_used: null,
          created_at: '2026-04-30T00:00:00Z',
          expires_at: null,
        },
        {
          id: 2,
          name: 'legacy-key',
          key_prefix: 'bk_legacy01',
          user_id: null,
          can_queue: true,
          can_control_printer: false,
          can_read_status: true,
          can_access_cloud: false,
          printer_ids: null,
          enabled: true,
          last_used: null,
          created_at: '2025-01-01T00:00:00Z',
          expires_at: null,
        },
      ];

      server.use(http.get('/api/v1/api-keys/', () => HttpResponse.json(keys)));

      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('API Keys').length).toBeGreaterThan(0);
      });
      const tabButton = screen.getAllByText('API Keys').find((el) => el.tagName === 'BUTTON');
      await user.click(tabButton!);

      await waitFor(() => {
        expect(screen.getByText('cloud-reader')).toBeInTheDocument();
        expect(screen.getByText('legacy-key')).toBeInTheDocument();
      });

      // Cloud-enabled key gets the Cloud badge but NOT the Legacy badge.
      const cloudRow = screen.getByText('cloud-reader').closest('.flex.items-center.justify-between');
      expect(cloudRow).not.toBeNull();
      expect(cloudRow!.textContent).toContain('Cloud');
      expect(cloudRow!.textContent).not.toContain('Legacy');

      // Ownerless key gets Legacy but NOT Cloud (can_access_cloud=false).
      const legacyRow = screen.getByText('legacy-key').closest('.flex.items-center.justify-between');
      expect(legacyRow).not.toBeNull();
      expect(legacyRow!.textContent).toContain('Legacy');
      // Strip the Cloud-flag check by limiting to badge area — the
      // "Allow cloud access" text from the create form isn't visible here.
      expect(legacyRow!.querySelector('.bg-purple-500\\/20')).toBeNull();
    });

    it('passes can_access_cloud through to the create call when the toggle is checked', async () => {
      let posted: { name?: string; can_access_cloud?: boolean } | null = null;

      server.use(
        http.get('/api/v1/api-keys/', () => HttpResponse.json([])),
        http.post('/api/v1/api-keys/', async ({ request }) => {
          posted = (await request.json()) as { name?: string; can_access_cloud?: boolean };
          return HttpResponse.json({
            id: 99,
            key: 'bk_returnedkey',
            name: posted.name,
            key_prefix: 'bk_returne',
            user_id: 1,
            can_queue: true,
            can_control_printer: false,
            can_read_status: true,
            can_access_cloud: posted.can_access_cloud ?? false,
            printer_ids: null,
            enabled: true,
            last_used: null,
            created_at: '2026-05-01T00:00:00Z',
            expires_at: null,
          });
        })
      );

      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('API Keys').length).toBeGreaterThan(0);
      });
      const tabButton = screen.getAllByText('API Keys').find((el) => el.tagName === 'BUTTON');
      await user.click(tabButton!);

      // Open the create form. With an empty key list the empty-state card
      // shows "Create Your First Key" — click that to open the form.
      const openButton = await screen.findByRole('button', { name: /Create Your First Key/i });
      await user.click(openButton);

      // Tick the new "Allow cloud access" checkbox. The label wraps the
      // input AND a sibling description div, so getByLabelText doesn't
      // resolve via implicit-label traversal — locate via text + closest
      // label, then grab the checkbox from the same scope.
      const cloudLabelText = await screen.findByText(/Allow cloud access/i);
      const cloudLabel = cloudLabelText.closest('label');
      expect(cloudLabel).not.toBeNull();
      const cloudCheckbox = cloudLabel!.querySelector('input[type="checkbox"]') as HTMLInputElement;
      expect(cloudCheckbox).not.toBeNull();
      await user.click(cloudCheckbox);

      // Submit. Two "Create Key" buttons exist once the form is open (header
      // CTA + form footer); the form-footer one is the actual submit and
      // calls the mutation — find it by walking up from the cloud checkbox
      // we just clicked, since both share the same form container.
      const submitButtons = screen.getAllByRole('button', { name: /^Create Key$/i });
      // Footer submit is the one inside the same form section as the
      // checkbox. The header CTA is in a separate flex row.
      const formSubmit = submitButtons.find(
        (b) => b.closest('div')?.contains(cloudCheckbox) || cloudLabel?.parentElement?.parentElement?.contains(b),
      );
      await user.click(formSubmit ?? submitButtons[submitButtons.length - 1]);

      await waitFor(() => {
        expect(posted).not.toBeNull();
        expect(posted!.can_access_cloud).toBe(true);
      });
    });
  });

  describe('API Keys tab — #1356 energy-cost write scope', () => {
    /**
     * The narrowly-scoped settings-write toggle. We pin two contracts here:
     *
     *   1. The "Energy" badge renders for keys that have can_update_energy_cost=true.
     *      Without a visible signal, an operator can't tell which key in their
     *      list is the one their HA automation depends on.
     *   2. The create form sends can_update_energy_cost=true to the backend
     *      when the toggle is checked. The whole point of #1356 is that the
     *      flag must actually be persisted — a UI that drops it silently
     *      would put us right back where the bug started.
     */
    it('renders the Energy badge for keys with can_update_energy_cost=true', async () => {
      const keys = [
        {
          id: 1,
          name: 'tariff-pusher',
          key_prefix: 'bk_tariff01',
          user_id: 7,
          can_queue: false,
          can_control_printer: false,
          can_read_status: true,
          can_access_cloud: false,
          can_update_energy_cost: true,
          printer_ids: null,
          enabled: true,
          last_used: null,
          created_at: '2026-05-15T00:00:00Z',
          expires_at: null,
        },
      ];

      server.use(http.get('/api/v1/api-keys/', () => HttpResponse.json(keys)));

      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('API Keys').length).toBeGreaterThan(0);
      });
      const tabButton = screen.getAllByText('API Keys').find((el) => el.tagName === 'BUTTON');
      await user.click(tabButton!);

      await waitFor(() => {
        expect(screen.getByText('tariff-pusher')).toBeInTheDocument();
      });

      const row = screen.getByText('tariff-pusher').closest('.flex.items-center.justify-between');
      expect(row).not.toBeNull();
      expect(row!.textContent).toContain('Energy');
    });

    it('passes can_update_energy_cost through to the create call when the toggle is checked', async () => {
      let posted: { name?: string; can_update_energy_cost?: boolean } | null = null;

      server.use(
        http.get('/api/v1/api-keys/', () => HttpResponse.json([])),
        http.post('/api/v1/api-keys/', async ({ request }) => {
          posted = (await request.json()) as { name?: string; can_update_energy_cost?: boolean };
          return HttpResponse.json({
            id: 99,
            key: 'bk_returnedkey',
            name: posted.name,
            key_prefix: 'bk_returne',
            user_id: 1,
            can_queue: true,
            can_control_printer: false,
            can_read_status: true,
            can_access_cloud: false,
            can_update_energy_cost: posted.can_update_energy_cost ?? false,
            printer_ids: null,
            enabled: true,
            last_used: null,
            created_at: '2026-05-15T00:00:00Z',
            expires_at: null,
          });
        })
      );

      const user = userEvent.setup();
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getAllByText('API Keys').length).toBeGreaterThan(0);
      });
      const tabButton = screen.getAllByText('API Keys').find((el) => el.tagName === 'BUTTON');
      await user.click(tabButton!);

      const openButton = await screen.findByRole('button', { name: /Create Your First Key/i });
      await user.click(openButton);

      const energyLabelText = await screen.findByText(/Update electricity price/i);
      const energyLabel = energyLabelText.closest('label');
      expect(energyLabel).not.toBeNull();
      const energyCheckbox = energyLabel!.querySelector('input[type="checkbox"]') as HTMLInputElement;
      expect(energyCheckbox).not.toBeNull();
      await user.click(energyCheckbox);

      const submitButtons = screen.getAllByRole('button', { name: /^Create Key$/i });
      const formSubmit = submitButtons.find(
        (b) => b.closest('div')?.contains(energyCheckbox) || energyLabel?.parentElement?.parentElement?.contains(b),
      );
      await user.click(formSubmit ?? submitButtons[submitButtons.length - 1]);

      await waitFor(() => {
        expect(posted).not.toBeNull();
        expect(posted!.can_update_energy_cost).toBe(true);
      });
    });
  });

  describe('Camera tab and menu order', () => {
    const tabLabels = () => Array.from(document.querySelectorAll('nav button')).map((button) => button.textContent?.trim() ?? '');

    it('lists General first and the other tabs alphabetically', async () => {
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByRole('button', { name: 'Camera' })).toBeInTheDocument());
      const labels = tabLabels().map((label) => label.replace(/\d+$/, ''));
      expect(labels[0]).toBe('General');
      const rest = labels.slice(1);
      expect(rest).toEqual([...rest].sort((a, b) => a.localeCompare(b, 'en')));
      expect(rest).toContain('Camera');
    });

    it('holds external cameras, camera tokens and the streaming overlay', async () => {
      window.history.replaceState({}, '', '/?tab=camera');
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByText('External Cameras')).toBeInTheDocument());
      expect(document.getElementById('card-camera-tokens')).not.toBeNull();
      expect(document.getElementById('card-stream-overlay')).not.toBeNull();
    });

    it('no longer shows camera settings on General or API Keys', async () => {
      const user = userEvent.setup();
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByText('Default Printer')).toBeInTheDocument());
      expect(screen.queryByText('External Cameras')).toBeNull();
      await user.click(screen.getByRole('button', { name: /^API Keys/ }));
      await waitFor(() => expect(document.getElementById('card-createapi')).not.toBeNull());
      expect(document.getElementById('card-camera-tokens')).toBeNull();
      expect(document.getElementById('card-stream-overlay')).toBeNull();
    });

    const signInWith = (permissions: string[]) => {
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/auth/me', () => HttpResponse.json({
          id: 2, username: 'viewer', role: 'user', is_active: true, is_admin: false,
          groups: [{ id: 2, name: 'Viewers' }], permissions, created_at: '2026-01-01T00:00:00Z',
        })),
      );
      setAuthToken('test-token');
    };

    it('hides API Keys from a user who may see nothing on it, but keeps Camera', async () => {
      signInWith(['settings:read', 'camera:view']);
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByRole('button', { name: 'Camera' })).toBeInTheDocument());
      expect(screen.queryByRole('button', { name: /^API Keys/ })).toBeNull();
    });

    it('sends an API Keys link to the Camera tab for a user who cannot see API Keys', async () => {
      signInWith(['settings:read', 'camera:view']);
      window.history.replaceState({}, '', '/?tab=apikeys');
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByText('External Cameras')).toBeInTheDocument());
    });

    it.each([['api_keys:read'], ['settings:update']])('shows API Keys to a user with %s', async (permission) => {
      signInWith(['settings:read', permission]);
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByRole('button', { name: /^API Keys/ })).toBeInTheDocument());
    });

    it.each(['#card-camera-tokens', '#card-stream-overlay'])('opens the Camera tab for an old API Keys link to %s', async (hash) => {
      window.history.replaceState({}, '', `/?tab=apikeys${hash}`);
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByText('External Cameras')).toBeInTheDocument());
    });

    describe('WLED permission', () => {
      const serveWledPrinter = (onPresetRequest: () => void) => server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([{
          id: 1, name: 'Printer 1', wled_config: {
            enabled: true, base_url: 'http://wled.local', presets: { printing: 3 }, finished_timeout_seconds: 0,
          },
        }])),
        http.post('/api/v1/printers/1/wled/presets', () => {
          onPresetRequest();
          return HttpResponse.json([{ id: 3, name: 'Printing' }]);
        }),
      );

      it.each([true, false])('shows WLED and loads presets when auth enabled=%s with access', async (authEnabled) => {
        if (authEnabled) signInWith(['settings:read', 'printers:update']);
        let presetRequests = 0;
        serveWledPrinter(() => { presetRequests += 1; });
        render(<SettingsPage />);
        await userEvent.click(await screen.findByRole('button', { name: 'WLED' }));
        expect(await screen.findByText('1 presets loaded')).toBeInTheDocument();
        expect(document.getElementById('card-wled')).not.toBeNull();
        expect(presetRequests).toBeGreaterThan(0);
      });

      it('hides WLED from navigation and search without printers:update', async () => {
        signInWith(['settings:read']);
        let presetRequests = 0;
        serveWledPrinter(() => { presetRequests += 1; });
        render(<SettingsPage />);
        await screen.findByRole('heading', { name: 'Settings' });
        expect(screen.queryByRole('button', { name: 'WLED' })).toBeNull();
        await userEvent.type(screen.getByPlaceholderText(/Search settings/), 'wled');
        expect(screen.queryByText('WLED')).toBeNull();
        expect(document.getElementById('card-wled')).toBeNull();
        expect(presetRequests).toBe(0);
      });

      it('shows only the spool search section for inventory:update without printers:update', async () => {
        signInWith(['settings:read', 'inventory:update']);
        let configRequests = 0;
        server.use(http.get('/api/v1/inventory/wled-search/config', () => {
          configRequests += 1;
          return HttpResponse.json({
            enabled: false,
            brightness: 100,
            color: '#00E676',
            spool_color: false,
          });
        }));
        render(<SettingsPage />);
        await userEvent.click(await screen.findByRole('button', { name: 'WLED' }));
        expect(await screen.findByRole('heading', { name: 'Spool search highlighting' })).toBeInTheDocument();
        expect(document.getElementById('card-wled')).toBeNull();
        expect(configRequests).toBeGreaterThan(0);
      });

      it('redirects an unauthorized WLED deep link without mounting or loading presets', async () => {
        signInWith(['settings:read']);
        window.history.replaceState({}, '', '/settings?tab=wled');
        let presetRequests = 0;
        serveWledPrinter(() => { presetRequests += 1; });
        render(<SettingsPage />);
        await waitFor(() => expect(window.location.search).toBe(''));
        expect(screen.getByRole('button', { name: 'General' })).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'WLED' })).toBeNull();
        expect(document.getElementById('card-wled')).toBeNull();
        expect(presetRequests).toBe(0);
      });

      it('unmounts WLED when printers:update is revoked during the session', async () => {
        let permissions = ['settings:read', 'printers:update'];
        signInWith(permissions);
        server.use(http.get('/api/v1/auth/me', () => HttpResponse.json({
          id: 2, username: 'viewer', role: 'user', is_active: true, is_admin: false,
          groups: [], permissions, created_at: '2026-01-01T00:00:00Z',
        })));
        let presetRequests = 0;
        serveWledPrinter(() => { presetRequests += 1; });
        render(<SettingsPage />);
        await userEvent.click(await screen.findByRole('button', { name: 'WLED' }));
        expect(await screen.findByText('1 presets loaded')).toBeInTheDocument();
        const requestsBeforeRevocation = presetRequests;

        permissions = ['settings:read'];
        window.dispatchEvent(new CustomEvent('auth:recheck'));
        await waitFor(() => expect(document.getElementById('card-wled')).toBeNull());
        await waitFor(() => expect(window.location.search).toBe(''));
        expect(screen.queryByRole('button', { name: 'WLED' })).toBeNull();
        expect(presetRequests).toBe(requestsBeforeRevocation);
      });
    });
  });

  describe('external camera snapshot URL override (#1177)', () => {
    /**
     * The snapshot URL input only appears for stream camera types where the
     * MJPEG warm-up problem can occur (mjpeg / rtsp / usb). Pure HTTP
     * snapshot sources don't need an override since their stream URL is
     * already a single-frame endpoint.
     */
    const mjpegPrinter = {
      id: 7,
      name: 'go2rtc Cam',
      serial_number: 'TEST123',
      ip_address: '192.168.1.100',
      access_code: 'XXXX',
      model: 'P1S',
      location: null,
      nozzle_count: 1,
      is_active: true,
      auto_archive: true,
      external_camera_url: 'http://192.168.1.61:1984/api/stream.mjpeg?src=printer',
      external_camera_type: 'mjpeg',
      external_camera_enabled: true,
      external_camera_snapshot_url: null,
      camera_rotation: 0,
      plate_detection_enabled: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };

    // External cameras live on the Camera tab.
    beforeEach(() => {
      window.history.replaceState({}, '', '/?tab=camera');
    });

    // A camera's fields stay folded until its row is opened.
    const openCameraFields = async () => {
      await userEvent.setup().click(await screen.findByLabelText('Camera settings: go2rtc Cam'));
    };

    it('renders the snapshot URL input when camera_type is mjpeg', async () => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([mjpegPrinter])),
      );

      render(<SettingsPage />);
      await openCameraFields();

      await waitFor(() => {
        expect(screen.getByPlaceholderText(/api\/frame\.jpeg\?src=printer/)).toBeInTheDocument();
      });
    });

    it('hides the snapshot URL input when camera_type is snapshot (already a single-frame source)', async () => {
      server.use(
        http.get('/api/v1/printers/', () =>
          HttpResponse.json([{ ...mjpegPrinter, external_camera_type: 'snapshot' }]),
        ),
      );

      render(<SettingsPage />);
      await openCameraFields();

      // Wait for the live-stream URL placeholder to render so we know the
      // camera section finished mounting before asserting absence of the
      // snapshot input below.
      await waitFor(() => {
        expect(screen.getByPlaceholderText(/Camera URL/i)).toBeInTheDocument();
      });
      expect(screen.queryByPlaceholderText(/api\/frame\.jpeg\?src=printer/)).not.toBeInTheDocument();
    });

    it(
      'PATCHes the printer with external_camera_snapshot_url when the user types into the input',
      async () => {
        let receivedBody: Record<string, unknown> | null = null;
        server.use(
          http.get('/api/v1/printers/', () => HttpResponse.json([mjpegPrinter])),
          http.patch('/api/v1/printers/7', async ({ request }) => {
            receivedBody = (await request.json()) as Record<string, unknown>;
            return HttpResponse.json({ ...mjpegPrinter, ...receivedBody });
          }),
        );

        render(<SettingsPage />);
        await openCameraFields();

        const input = await waitFor(() =>
          screen.getByPlaceholderText(/api\/frame\.jpeg\?src=printer/),
        );

        const user = userEvent.setup();
        await user.type(input, 'http://192.168.1.61:1984/api/frame.jpeg?src=printer');

        // Save is debounced by 800ms; assert the PATCH eventually fires with
        // the typed snapshot URL.
        await waitFor(
          () => {
            expect(receivedBody).not.toBeNull();
            expect(receivedBody!.external_camera_snapshot_url).toBe(
              'http://192.168.1.61:1984/api/frame.jpeg?src=printer',
            );
          },
          { timeout: 5000 },
        );
      },
      // Per-test timeout raised to 15s — `user.type()` of a 49-char URL plus
      // the 800ms save debounce fits in 5s locally (~2.3s typical) but blows
      // past it on slow GitHub Actions runners (5000ms timeout was the failure
      // mode on PR #1263).
      15_000,
    );
  });

  describe('chamber light for the camera (#1655)', () => {
    const base = {
      serial_number: 'S',
      ip_address: '192.168.1.100',
      access_code: 'XXXX',
      model: 'P1S',
      location: null,
      nozzle_count: 1,
      is_active: true,
      auto_archive: true,
      external_camera_url: null,
      external_camera_type: null,
      external_camera_enabled: false,
      external_camera_snapshot_url: null,
      camera_rotation: 0,
      camera_light_auto: false,
      plate_detection_enabled: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const farm = (n: number) =>
      Array.from({ length: n }, (_, i) => ({ ...base, id: 100 + i, name: `Farm ${i + 1}`, serial_number: `S${i}` }));

    const withSettings = (overrides: Record<string, unknown>) =>
      http.get('/api/v1/settings/', () => HttpResponse.json({ ...mockSettings, ...overrides }));

    // The page ignores edits for 100ms after the settings load.
    const settle = () => new Promise(resolve => setTimeout(resolve, 200));

    beforeEach(() => {
      window.history.replaceState({}, '', '/?tab=camera');
    });

    it('is off by default and lists no printers, however many there are', async () => {
      server.use(http.get('/api/v1/printers/', () => HttpResponse.json(farm(120))));

      render(<SettingsPage />);

      expect(await screen.findByRole('radio', { name: 'Off' })).toBeChecked();
      expect(screen.queryByLabelText('Wait before snapshot')).toBeNull();
      expect(screen.queryByTestId('camera-light-printers')).toBeNull();
      expect(within(document.getElementById('card-camera')!).queryByText('Farm 77')).toBeNull();
    });

    it('switches every printer on with one choice and saves it', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        }),
      );

      render(<SettingsPage />);
      const all = await screen.findByRole('radio', { name: 'All printers' });
      await settle();
      await userEvent.click(all);

      await waitFor(() => expect(saved?.camera_light_mode).toBe('all'), { timeout: 3000 });
      expect(screen.getByLabelText('Wait before snapshot')).toHaveValue(2);
      expect(screen.queryByTestId('camera-light-printers')).toBeNull();
    });

    it('saves one delay for all printers, never one the server would refuse', async () => {
      const saves: Record<string, unknown>[] = [];
      server.use(
        withSettings({ camera_light_mode: 'all', camera_light_delay: 2 }),
        http.put('/api/v1/settings/', async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          saves.push(body);
          return HttpResponse.json({ ...mockSettings, camera_light_mode: 'all', ...body });
        }),
      );

      render(<SettingsPage />);
      const input = await screen.findByLabelText('Wait before snapshot');
      await settle();
      const user = userEvent.setup();
      await user.clear(input);
      await user.type(input, '9');
      await new Promise(resolve => setTimeout(resolve, 1000));
      expect(saves.some(b => b.camera_light_delay === 9)).toBe(false);

      await user.clear(input);
      await user.type(input, '1.5');
      await waitFor(() => expect(saves.some(b => b.camera_light_delay === 1.5)).toBe(true), { timeout: 3000 });
    }, 10_000);

    it('picks printers for the selected mode from a searchable list and removes them again', async () => {
      const printers = farm(120);
      printers[41] = { ...printers[41], camera_light_auto: true };
      const patches: { id: number; body: Record<string, unknown> }[] = [];
      server.use(
        withSettings({ camera_light_mode: 'selected' }),
        http.get('/api/v1/printers/', () => HttpResponse.json(printers)),
        http.patch('/api/v1/printers/:id', async ({ params, request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          patches.push({ id: Number(params.id), body });
          return HttpResponse.json({ ...printers[Number(params.id) - 100], ...body });
        }),
      );

      render(<SettingsPage />);
      const chips = await screen.findByTestId('camera-light-printers');
      expect(within(chips).getByText('Farm 42')).toBeInTheDocument();
      expect(within(chips).queryByText('Farm 7')).toBeNull();

      const user = userEvent.setup();
      await user.click(within(chips).getByRole('button', { name: 'Add printer' }));
      await user.type(screen.getByLabelText('Search printers'), 'farm 7');
      const options = within(screen.getByRole('listbox', { name: 'Add printer' })).getAllByRole('option');
      // Farm 7 and Farm 70-79; Farm 42, already picked, is not offered.
      expect(options).toHaveLength(11);
      await user.click(within(options[0]).getByRole('button', { name: 'Farm 7' }));
      await waitFor(() => expect(patches).toContainEqual({ id: 106, body: { camera_light_auto: true } }));

      await user.click(screen.getByRole('button', { name: 'Remove Farm 42' }));
      await waitFor(() => expect(patches).toContainEqual({ id: 141, body: { camera_light_auto: false } }));
    });
  });

  describe('external cameras list only the printers that have one', () => {
    const cam = (id: number, name: string, extra: Record<string, unknown> = {}) => ({
      id,
      name,
      serial_number: `S${id}`,
      ip_address: '192.168.1.100',
      access_code: 'XXXX',
      model: 'P1S',
      location: null,
      nozzle_count: 1,
      is_active: true,
      auto_archive: true,
      external_camera_url: null,
      external_camera_type: null,
      external_camera_enabled: false,
      external_camera_snapshot_url: null,
      camera_rotation: 0,
      camera_light_auto: false,
      plate_detection_enabled: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      ...extra,
    });

    beforeEach(() => {
      window.history.replaceState({}, '', '/?tab=camera');
    });

    it('shows a farm\'s two external cameras, not its 120 printers, folded with where each points', async () => {
      const printers = Array.from({ length: 120 }, (_, i) => cam(100 + i, `Farm ${i + 1}`));
      printers[4] = cam(104, 'Farm 5', {
        external_camera_enabled: true,
        external_camera_type: 'mjpeg',
        external_camera_url: 'http://192.168.1.60:1984/api/stream.mjpeg',
      });
      printers[9] = cam(109, 'Farm 10', {
        external_camera_enabled: true,
        external_camera_type: 'rtsp',
        external_camera_url: 'rtsp://user:pw@192.168.1.61:554/live',
      });
      server.use(http.get('/api/v1/printers/', () => HttpResponse.json(printers)));

      render(<SettingsPage />);
      const list = await screen.findByTestId('external-camera-list');

      expect(within(list).getAllByRole('button', { name: /^Camera settings:/ })).toHaveLength(2);
      expect(within(list).getByText('MJPEG · 192.168.1.60:1984')).toBeInTheDocument();
      expect(within(list).getByText('RTSP · 192.168.1.61:554')).toBeInTheDocument();
      expect(screen.queryByPlaceholderText(/Camera URL/i)).toBeNull();

      const user = userEvent.setup();
      await user.click(screen.getByLabelText('Camera settings: Farm 5'));
      expect(screen.getByDisplayValue('http://192.168.1.60:1984/api/stream.mjpeg')).toBeInTheDocument();
      await user.click(screen.getByLabelText('Camera settings: Farm 10'));
      expect(screen.getByDisplayValue('rtsp://user:pw@192.168.1.61:554/live')).toBeInTheDocument();
      expect(screen.queryByDisplayValue('http://192.168.1.60:1984/api/stream.mjpeg')).toBeNull();
    });

    it('adds an external camera from the printer picker and opens its fields', async () => {
      const printers = [cam(1, 'Garage X1C'), cam(2, 'Office A1')];
      let body: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json(printers)),
        http.patch('/api/v1/printers/2', async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          Object.assign(printers[1], body);
          return HttpResponse.json(printers[1]);
        }),
      );

      render(<SettingsPage />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole('button', { name: 'Add external camera' }));
      await user.click(screen.getByRole('button', { name: 'Office A1' }));

      await waitFor(() => expect(body).toEqual({ external_camera_enabled: true }));
      expect(await screen.findByPlaceholderText(/Camera URL/i)).toBeInTheDocument();
    });

    it('removes an external camera', async () => {
      const printers = [cam(1, 'Garage X1C', { external_camera_enabled: true, external_camera_url: 'http://192.168.1.9/s' })];
      let body: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json(printers)),
        http.patch('/api/v1/printers/1', async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...printers[0], ...body });
        }),
      );

      render(<SettingsPage />);
      await userEvent.click(await screen.findByRole('button', { name: 'Remove the external camera from Garage X1C' }));

      await waitFor(() => expect(body).toEqual({ external_camera_enabled: false }));
    });
  });

  describe('theme mode buttons', () => {
    it('renders Dark, Light, and System buttons', async () => {
      render(<SettingsPage />);

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Dark' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Light' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'System' })).toBeInTheDocument();
      });
    });

    it('highlights the active mode button with green border', async () => {
      render(<SettingsPage />);
      const user = userEvent.setup();

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'System' })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: 'System' }));

      await waitFor(() => {
        const systemBtn = screen.getByRole('button', { name: 'System' });
        expect(systemBtn.className).toContain('border-bambu-green');
      });
    });

    it('clicking a theme button switches mode', async () => {
      localStorage.setItem('theme-mode', 'dark');
      render(<SettingsPage />);
      const user = userEvent.setup();

      await waitFor(() => {
        const darkBtn = screen.getByRole('button', { name: 'Dark' });
        expect(darkBtn.className).toContain('border-bambu-green');
      });

      const lightBtn = screen.getByRole('button', { name: 'Light' });
      await user.click(lightBtn);

      await waitFor(() => {
        expect(lightBtn.className).toContain('border-bambu-green');
      });
    });

    it('shows a toast when theme button is clicked', async () => {
      render(<SettingsPage />);
      const user = userEvent.setup();

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'System' })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: 'System' }));

      await waitFor(() => {
        expect(screen.getByText('Settings saved')).toBeInTheDocument();
      });
    });
  });

  // --------------------------------------------------------------------
  // Slicer Pipelines (#1425) — Workflow tab sub-tabs
  // --------------------------------------------------------------------
  describe('workflow sub-tabs (#1425)', () => {
    beforeEach(() => {
      // Endpoints the Pipelines panel calls (#1425).
      server.use(
        http.get('/api/v1/slicer-pipelines/', () => HttpResponse.json({ pipelines: [] })),
        http.get('/api/v1/slicer/presets', () =>
          HttpResponse.json({
            orca_cloud: { printer: [], process: [], filament: [] },
            cloud: { printer: [], process: [], filament: [] },
            local: { printer: [], process: [], filament: [] },
            standard: { printer: [], process: [], filament: [] },
            cloud_status: 'ok',
            orca_cloud_status: 'ok',
          }),
        ),
      );
    });

    const openWorkflow = async () => {
      render(<SettingsPage />);
      const user = userEvent.setup();
      await waitFor(() => expect(screen.getByRole('button', { name: 'Workflow' })).toBeInTheDocument());
      await user.click(screen.getByRole('button', { name: 'Workflow' }));
      return user;
    };

    it('renders the four sub-tabs under Workflow', async () => {
      await openWorkflow();
      await waitFor(() => {
        for (const name of ['Queue & Dispatch', 'Printing', 'Filament Matching', 'Slicer & Pipelines']) {
          expect(screen.getByRole('button', { name })).toBeInTheDocument();
        }
      });
    });

    it('shows each card on its own sub-tab only', async () => {
      const user = await openWorkflow();
      const tabs: [string, string[]][] = [
        ['Queue & Dispatch', ['card-plate', 'card-staggered', 'card-dispatch-order', 'card-concurrent-uploads', 'card-drying']],
        ['Printing', ['card-print-options', 'card-preheat', 'card-gcode', 'card-temp-fan-presets']],
        ['Filament Matching', ['card-loaded-filament', 'card-reread-spools', 'card-inventory-colours']],
        ['Slicer & Pipelines', ['card-slicer', 'card-pipelines']],
      ];
      const all = tabs.flatMap(([, ids]) => ids);
      for (const [name, ids] of tabs) {
        await user.click(screen.getByRole('button', { name }));
        await waitFor(() => {
          for (const id of all) {
            expect(document.getElementById(id) !== null).toBe(ids.includes(id));
          }
        });
      }
    });

    it('clicking Slicer & Pipelines shows the empty-state hint and updates the URL', async () => {
      const user = await openWorkflow();
      await user.click(screen.getByRole('button', { name: 'Slicer & Pipelines' }));

      await waitFor(() => {
        expect(screen.getByText(/No pipelines yet/i)).toBeInTheDocument();
        // Deep-link URL carries both ?tab=queue and ?sub=pipelines
        expect(window.location.search).toContain('tab=queue');
        expect(window.location.search).toContain('sub=pipelines');
      });
    });

    it('opens the sub-tab named in the URL', async () => {
      window.history.replaceState({}, '', '/settings?tab=queue&sub=filament');
      render(<SettingsPage />);
      await waitFor(() => expect(document.getElementById('card-loaded-filament')).not.toBeNull());
      expect(document.getElementById('card-plate')).toBeNull();
    });

    it('opens the sub-tab holding the card an old link names', async () => {
      window.history.replaceState({}, '', '/settings?tab=queue#card-gcode');
      render(<SettingsPage />);
      await waitFor(() => expect(document.getElementById('card-gcode')).not.toBeNull());
      expect(document.getElementById('card-plate')).toBeNull();
    });

    it('the settings search opens the sub-tab holding the card', async () => {
      render(<SettingsPage />);
      await waitFor(() => expect(screen.getByRole('button', { name: 'Workflow' })).toBeInTheDocument());
      await userEvent.type(screen.getByPlaceholderText(/Search settings/), 'g-code injection');
      await userEvent.click(await screen.findByText('G-code Injection', { selector: 'button *, button' }));

      await waitFor(() => expect(document.getElementById('card-gcode')).not.toBeNull());
      expect(window.location.search).toContain('sub=printing');
    });
  });

  describe('printer access sub-tab (#1727)', () => {
    const asAdmin = (isAdmin: boolean) => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({ id: 1, username: 'u', is_admin: isAdmin, groups: [], permissions: ['settings:read', 'users:read', 'groups:read'] })
        ),
        http.get('/api/v1/groups/', () => HttpResponse.json([])),
        http.get('/api/v1/users/', () => HttpResponse.json([]))
      );
    };

    it('opens straight on Printer access from a deep link', async () => {
      asAdmin(true);
      window.history.replaceState({}, '', '/settings?tab=users&sub=printer-access&view=printers');
      render(<SettingsPage />);

      expect(await screen.findByText(/Besides the groups listed here/)).toBeInTheDocument();
    });

    it('drops the sub-tab from the URL when leaving it', async () => {
      asAdmin(true);
      window.history.replaceState({}, '', '/settings?tab=users&sub=printer-access&group=4');
      render(<SettingsPage />);
      const user = userEvent.setup();
      await screen.findByText(/Pick a group to choose its printers/);

      await user.click(screen.getByRole('button', { name: 'General' }));
      await waitFor(() => expect(window.location.search).toBe(''));
    });

    it('lands non-admins on the Users sub-tab instead', async () => {
      asAdmin(false);
      window.history.replaceState({}, '', '/settings?tab=users&sub=printer-access');
      render(<SettingsPage />);

      // The sub-tab row is there, without Printer access
      expect(await screen.findByRole('button', { name: /Two-Factor|2FA/i })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Printer access' })).not.toBeInTheDocument();
      expect(screen.queryByText(/Pick a group to choose its printers/)).not.toBeInTheDocument();
    });
  });

  // --------------------------------------------------------------------
  // Ask for the outcome of prints Bambuddy did not start (#1898)
  // --------------------------------------------------------------------
  describe('outcome prompt for external prints (#1898)', () => {
    const externalLabel = 'Also ask for prints started outside Bambuddy';

    const openDefaultPrintOptions = async () => {
      render(<SettingsPage />);
      const user = userEvent.setup();
      await waitFor(() => expect(screen.getByRole('button', { name: 'Workflow' })).toBeInTheDocument());
      await user.click(screen.getByRole('button', { name: 'Workflow' }));
      await user.click(screen.getByRole('button', { name: 'Printing' }));
      return user;
    };

    it('offers the toggle alongside the per-job outcome default', async () => {
      await openDefaultPrintOptions();

      expect(await screen.findByText(externalLabel)).toBeInTheDocument();
      expect(screen.getByText('Ask for Outcome')).toBeInTheDocument();
    });

    it('shows it off when the backend has no value for it', async () => {
      // Default false: an install that never touches it keeps today's
      // behaviour, where only queued prints are asked about.
      await openDefaultPrintOptions();

      const label = await screen.findByText(externalLabel);
      const row = label.closest('div')!.parentElement!;
      expect(within(row).getByRole('checkbox')).not.toBeChecked();
    });

    it('sends the new value on save', async () => {
      let saved: Record<string, unknown> | null = null;
      server.use(
        http.put('/api/v1/settings/', async ({ request }) => {
          saved = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ ...mockSettings, ...saved });
        })
      );
      const user = await openDefaultPrintOptions();

      const label = await screen.findByText(externalLabel);
      // The page suppresses auto-save for 100ms after the settings load.
      await new Promise((resolve) => setTimeout(resolve, 200));
      const row = label.closest('div')!.parentElement!;
      await user.click(within(row).getByRole('checkbox'));

      // Wait for the value, not just any save: on a loaded runner the page can
      // save the external_url it detected before the click lands.
      await waitFor(() => {
        expect(saved?.confirm_outcome_external_prints).toBe(true);
      }, { timeout: 3000 });
    });

    it('reflects a value the backend already has', async () => {
      server.use(
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ ...mockSettings, confirm_outcome_external_prints: true })
        )
      );
      await openDefaultPrintOptions();

      const label = await screen.findByText(externalLabel);
      const row = label.closest('div')!.parentElement!;
      expect(within(row).getByRole('checkbox')).toBeChecked();
    });
  });

  // --------------------------------------------------------------------
  // The plate-clear default answers outcome prompts on its own (#1898), so
  // its help text has to name that consequence — the farm case was a user
  // who had it on and could not work out why Telegram said "already used".
  // --------------------------------------------------------------------
  describe('plate-clear outcome default help text (#1898)', () => {
    it('warns that a later Telegram or link answer only shows the result', async () => {
      render(<SettingsPage />);
      const user = userEvent.setup();
      await waitFor(() => expect(screen.getByRole('button', { name: 'Workflow' })).toBeInTheDocument());
      await user.click(screen.getByRole('button', { name: 'Workflow' }));

      const label = await screen.findByText('Count unanswered outcomes as good on plate release');
      const row = label.closest('div')!;
      expect(row).toHaveTextContent(
        /a Telegram or link answer after that only shows the recorded result/i,
      );
    });
  });
});

/**
 * Location sensor cards on Settings -> Sensors read the live readings
 * endpoint (reachable-aware) rather than the sensor row's last_state, so an
 * entity Home Assistant has stopped reporting shows "Unavailable" instead of
 * silently keeping its last colorized value on screen forever.
 */
describe('SettingsPage — location sensor reachability', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/');
  });

  const locationSensor = {
    id: 1,
    location_id: 7,
    name: 'Drybox 1 Temperature',
    entity_id: 'sensor.drybox_1_temperature',
    kind: 'numeric',
    device_class: 'temperature',
    unit: '°C',
    alert_state: null,
    alert_above: 30,
    alert_below: 20,
    notify_on_alert: false,
    show_on_card: true,
    sort_order: 0,
    last_state: '65.0',
    last_changed: null,
    last_checked: null,
    created_at: '',
    updated_at: '',
  };

  it('shows "Unavailable" for an unreachable sensor instead of its stale last value', async () => {
    server.use(
      http.get('/api/v1/location-ha-sensors/', () => HttpResponse.json([locationSensor])),
      http.get('/api/v1/location-ha-sensors/by-location/7/readings', () =>
        HttpResponse.json([
          {
            id: 1,
            name: 'Drybox 1 Temperature',
            entity_id: 'sensor.drybox_1_temperature',
            kind: 'numeric',
            device_class: 'temperature',
            unit: '°C',
            state: null,
            value: null,
            alerting: false,
            reachable: false,
            alert_state: null,
            alert_above: 30,
            alert_below: 20,
            last_changed: null,
          },
        ])
      ),
      http.get('/api/v1/inventory/locations', () =>
        HttpResponse.json([{ id: 7, name: 'Drybox 1', identifier: null, spool_count: 0, created_at: '', updated_at: '' }])
      )
    );

    const user = userEvent.setup();
    render(<SettingsPage />);

    await user.click(await screen.findByText('Sensors'));
    await screen.findByText('sensor.drybox_1_temperature');

    expect(await screen.findByText('Unavailable')).toBeInTheDocument();
    expect(screen.queryByText('65.00 °C')).not.toBeInTheDocument();
  });

  it('shows the live value, not last_state, when the sensor is reachable', async () => {
    server.use(
      http.get('/api/v1/location-ha-sensors/', () => HttpResponse.json([locationSensor])),
      http.get('/api/v1/location-ha-sensors/by-location/7/readings', () =>
        HttpResponse.json([
          {
            id: 1,
            name: 'Drybox 1 Temperature',
            entity_id: 'sensor.drybox_1_temperature',
            kind: 'numeric',
            device_class: 'temperature',
            unit: '°C',
            state: '24.5',
            value: 24.5,
            alerting: false,
            reachable: true,
            alert_state: null,
            alert_above: 30,
            alert_below: 20,
            last_changed: null,
          },
        ])
      ),
      http.get('/api/v1/inventory/locations', () =>
        HttpResponse.json([{ id: 7, name: 'Drybox 1', identifier: null, spool_count: 0, created_at: '', updated_at: '' }])
      )
    );

    const user = userEvent.setup();
    render(<SettingsPage />);

    await user.click(await screen.findByText('Sensors'));
    await screen.findByText('sensor.drybox_1_temperature');

    expect(await screen.findByText('24.50 °C')).toBeInTheDocument();
    expect(screen.queryByText('Unavailable')).not.toBeInTheDocument();
  });

  it('shows the entity id in the overview row, with the display name as its hover title', async () => {
    server.use(
      http.get('/api/v1/location-ha-sensors/', () => HttpResponse.json([locationSensor])),
      http.get('/api/v1/location-ha-sensors/by-location/7/readings', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/locations', () =>
        HttpResponse.json([{ id: 7, name: 'Drybox 1', identifier: null, spool_count: 0, created_at: '', updated_at: '' }])
      )
    );

    const user = userEvent.setup();
    render(<SettingsPage />);

    await user.click(await screen.findByText('Sensors'));

    const entityIdText = await screen.findByText('sensor.drybox_1_temperature');
    expect(entityIdText).toHaveAttribute('title', 'Drybox 1 Temperature');
    expect(screen.queryByText('Drybox 1 Temperature')).not.toBeInTheDocument();
  });

  it('refreshes the sensor list even when a bulk delete partially fails', async () => {
    let sensors = [
      { ...locationSensor, id: 1, name: 'Drybox 1 Temperature' },
      {
        ...locationSensor,
        id: 2,
        name: 'Drybox 1 Humidity',
        entity_id: 'sensor.drybox_1_humidity',
        device_class: 'humidity',
        unit: '%',
      },
    ];

    server.use(
      http.get('/api/v1/location-ha-sensors/', () => HttpResponse.json(sensors)),
      http.get('/api/v1/location-ha-sensors/by-location/7/readings', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/locations', () =>
        HttpResponse.json([{ id: 7, name: 'Drybox 1', identifier: null, spool_count: 0, created_at: '', updated_at: '' }])
      ),
      // The first delete succeeds and actually removes the row; the second
      // fails, simulating a partial failure partway through the sequential
      // delete loop.
      http.delete('/api/v1/location-ha-sensors/1', () => {
        sensors = sensors.filter((s) => s.id !== 1);
        return HttpResponse.json({ message: 'Sensor removed' });
      }),
      http.delete('/api/v1/location-ha-sensors/2', () => new HttpResponse(null, { status: 500 }))
    );

    const user = userEvent.setup();
    render(<SettingsPage />);

    await user.click(await screen.findByText('Sensors'));
    await screen.findByText('sensor.drybox_1_temperature');
    await screen.findByText('sensor.drybox_1_humidity');

    await user.click(screen.getByRole('button', { name: 'Delete' }));
    await user.click(await screen.findByRole('button', { name: 'Confirm' }));

    // The sensor that actually got deleted on the backend must not linger on
    // screen just because the batch as a whole reported an error.
    await waitFor(() => expect(screen.queryByText('sensor.drybox_1_temperature')).not.toBeInTheDocument());
    expect(screen.getByText('sensor.drybox_1_humidity')).toBeInTheDocument();
  });

  it('orders location cards by location, not by the order their sensors were created', async () => {
    // Sensor for location 8 ("Drybox 10") appears in the array before the
    // sensor for location 7 ("Drybox 2") — a naive Map-insertion-order
    // render would put "Drybox 10" first. Card order must follow the
    // (naturally sorted) locations list instead.
    const sensors = [
      {
        id: 1,
        location_id: 8,
        name: 'Drybox 10 Temperature',
        entity_id: 'sensor.drybox_10_temperature',
        device_class: 'temperature',
        unit: '°C',
      },
      {
        id: 2,
        location_id: 7,
        name: 'Drybox 2 Temperature',
        entity_id: 'sensor.drybox_2_temperature',
        device_class: 'temperature',
        unit: '°C',
      },
    ];

    server.use(
      http.get('/api/v1/location-ha-sensors/', () => HttpResponse.json(sensors)),
      http.get('/api/v1/location-ha-sensors/by-location/7/readings', () => HttpResponse.json([])),
      http.get('/api/v1/location-ha-sensors/by-location/8/readings', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/locations', () =>
        HttpResponse.json([
          { id: 7, name: 'Drybox 2', identifier: null, spool_count: 0, created_at: '', updated_at: '' },
          { id: 8, name: 'Drybox 10', identifier: null, spool_count: 0, created_at: '', updated_at: '' },
        ])
      )
    );

    const user = userEvent.setup();
    const { container } = render(<SettingsPage />);

    await user.click(await screen.findByText('Sensors'));
    await screen.findByText('sensor.drybox_10_temperature');

    const cardTitles = Array.from(container.querySelectorAll('.text-white.font-medium.truncate')).map(
      (el) => el.textContent
    );
    const drybox2Index = cardTitles.indexOf('Drybox 2');
    const drybox10Index = cardTitles.indexOf('Drybox 10');
    expect(drybox2Index).toBeGreaterThanOrEqual(0);
    expect(drybox10Index).toBeGreaterThanOrEqual(0);
    expect(drybox2Index).toBeLessThan(drybox10Index);
  });
});

/**
 * Sponsor banner on Settings -> General.
 *
 * Below the fleet threshold it makes the community/donation ask; at or above it
 * the same slot makes the commercial ask and points at business.html. A print
 * farm asked to chip in $5 is a wasted impression, and a hobbyist pitched a
 * support contract is an annoyed user — so both directions are pinned.
 */
describe('SettingsPage — sponsor banner audience', () => {
  beforeEach(() => {
    // BrowserRouter shares window.location across tests and the banner only
    // renders on the General tab — without this reset a prior test's ?tab=queue
    // leaks in and the banner never mounts.
    window.history.replaceState({}, '', '/');
  });

  const fleet = (count: number) =>
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json(
          Array.from({ length: count }, (_, i) => ({
            id: i + 1,
            name: `Printer ${i + 1}`,
            serial_number: `SN${i + 1}`,
            ip_address: '192.168.1.10',
            model: 'X1C',
            is_active: true,
          })),
        ),
      ),
    );

  it('shows the community ask for a small fleet', async () => {
    fleet(2);
    render(<SettingsPage />);

    const banner = await screen.findByRole('link', { name: /Independent & community-funded/i });
    expect(banner).toHaveAttribute('href', 'https://bambuddy.cool/sponsors.html?from=app-settings');
    expect(screen.queryByText(/Bambuddy for business/i)).not.toBeInTheDocument();
  });

  it('shows the commercial ask for a business-sized fleet', async () => {
    fleet(6);
    render(<SettingsPage />);

    const banner = await screen.findByRole('link', { name: /Bambuddy for business/i });
    expect(banner).toHaveAttribute('href', 'https://bambuddy.cool/business.html?from=app-settings');
    // The donation copy is replaced, not merely supplemented.
    expect(screen.queryByText(/Independent & community-funded/i)).not.toBeInTheDocument();
    // The ask names the fleet back to them.
    expect(screen.getByText(/6 printers/i)).toBeInTheDocument();
  });
});

describe('SettingsPage — settings changed outside the page (#2716)', () => {
  const restoreLabel = 'Restore plate for finish photo';
  // external_url is deliberately populated: when the server has none the page
  // detects one from the browser and saves it unprompted, which would show up
  // as a PUT in tests that assert none was made. That behaviour has its own
  // test at the end of this block.
  const baseSettings = { ...mockSettings, external_url: window.location.origin };

  let queryClient: QueryClient;
  let puts: Record<string, unknown>[];
  let served: Record<string, unknown>;

  function renderPage() {
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });
    return rtlRender(
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>
                <SettingsPage />
              </ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>
    );
  }

  /** Change the settings row server-side and let the page's query observe it. */
  async function changeOnServer(patch: Record<string, unknown>) {
    served = { ...served, ...patch };
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['settings'] });
    });
  }

  /** Wait out the 100ms initial-load suppression, then flip a checkbox. */
  async function toggleRestorePlate() {
    const label = await screen.findByText(restoreLabel);
    await new Promise((resolve) => setTimeout(resolve, 200));
    const row = label.closest('div')!.parentElement!;
    await userEvent.click(within(row).getByRole('checkbox'));
  }

  beforeEach(() => {
    window.history.replaceState({}, '', '/');
    localStorage.clear();
    setAuthToken(null);
    puts = [];
    served = { ...baseSettings };

    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(served)),
      http.put('/api/v1/settings/', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        puts.push(body);
        served = { ...served, ...body };
        return HttpResponse.json(served);
      })
    );
  });

  it('does not write its stale copy back over a server-side change', async () => {
    // The defect: the page diffed the live query cache against its own copy, so
    // a refetch that carried someone else's change read as a local edit and was
    // reverted ~500ms later with no user interaction at all.
    renderPage();
    await screen.findByText(restoreLabel);
    await new Promise((resolve) => setTimeout(resolve, 200));

    await changeOnServer({ currency: 'EUR' });

    // Well past the 500ms debounce.
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(puts).toEqual([]);
  });

  it('adopts the server value, so a later save carries it rather than the stale one', async () => {
    renderPage();
    await new Promise((resolve) => setTimeout(resolve, 200));
    await changeOnServer({ currency: 'EUR' });

    await toggleRestorePlate();

    await waitFor(() => expect(puts).toHaveLength(1), { timeout: 3000 });
    // The user's edit is saved...
    expect(puts[0].finish_photo_restore_plate).toBe(false);
    // ...and the field they never touched goes back as the server's value, not
    // the USD the page loaded with.
    expect(puts[0].currency).toBe('EUR');
  });

  it('never reverts a pending user edit that the server changed too', async () => {
    renderPage();
    await toggleRestorePlate();
    // Lands while the edit is still sitting in the 500ms debounce, i.e. before
    // the page has committed it. Adopting the server's value here would throw
    // the edit away silently.
    await changeOnServer({ finish_photo_restore_plate: true });

    await waitFor(() => expect(puts.length).toBeGreaterThan(0), { timeout: 3000 });
    await new Promise((resolve) => setTimeout(resolve, 1200));
    // Asserted over every request rather than a particular one: whichever order
    // the refetch and the debounce happen to land in, no write may carry the
    // server's value back over the user's.
    expect(puts.map((p) => p.finish_photo_restore_plate)).toEqual(puts.map(() => false));
  });

  it('saves once per edit — the baseline moves with the saved row', async () => {
    // Guards the failure mode the baseline introduces if it is not advanced on
    // save: every render would diff against the pre-save snapshot and re-send.
    renderPage();
    await toggleRestorePlate();

    await waitFor(() => expect(puts).toHaveLength(1), { timeout: 3000 });
    await new Promise((resolve) => setTimeout(resolve, 1500));
    expect(puts).toHaveLength(1);
  });

  it('still persists the external_url it detects from the browser', async () => {
    // The page seeds external_url from window.location.origin when the server
    // has none and relies on the auto-save to persist it. That only works
    // because the baseline is the raw server row: seed the baseline from the
    // adjusted copy instead and the detected URL matches it, so nothing ever
    // marks it as needing a save.
    served = { ...mockSettings };
    renderPage();
    await screen.findByText(restoreLabel);
    await new Promise((resolve) => setTimeout(resolve, 200));

    // A refetch carrying a field this page does not manage. It is enough to
    // re-run the diff, and the only thing that differs is the detected URL.
    await changeOnServer({ spoolman_url: 'http://spoolman.example' });

    await waitFor(() => expect(puts).toHaveLength(1), { timeout: 3000 });
    expect(puts[0].external_url).toBe(window.location.origin);
  });

  describe('as a non-admin with settings:update', () => {
    // Only an administrator may change the sign-in settings; the server refuses
    // a save that changes one, which would take the rest of the save with it.
    beforeEach(() => {
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/auth/me', () =>
          HttpResponse.json({
            id: 2, username: 'manager', role: 'user', is_active: true, is_admin: false,
            groups: [{ id: 5, name: 'Settings managers' }],
            permissions: ['settings:read', 'settings:update', 'users:read'],
            created_at: '2026-01-01T00:00:00Z',
          }),
        ),
      );
      setAuthToken('test-token');
    });

    it('does not fill in the external URL from the browser', async () => {
      served = { ...mockSettings, external_url: '' };
      renderPage();
      await screen.findByText(restoreLabel);
      await new Promise((resolve) => setTimeout(resolve, 200));

      await changeOnServer({ spoolman_url: 'http://spoolman.example' });
      await new Promise((resolve) => setTimeout(resolve, 1500));

      expect(puts.filter((body) => body.external_url === window.location.origin)).toEqual([]);
    });

    it('shows the external URL read-only', async () => {
      served = { ...mockSettings };
      window.history.replaceState({}, '', '/?tab=network');
      renderPage();

      const input = await screen.findByPlaceholderText('http://192.168.1.100:8000');
      await waitFor(() => expect(input).toBeDisabled());
      expect(screen.getAllByText('Only an administrator can change this.').length).toBeGreaterThan(0);
      window.history.replaceState({}, '', '/');
    });

    it('does not offer the connected apps', async () => {
      // An app's redirect address decides where an admin's sign-in is sent.
      served = { ...mockSettings };
      window.history.replaceState({}, '', '/?tab=apikeys');
      renderPage();

      await waitFor(() => expect(screen.getByRole('button', { name: /^API Keys/ })).toBeInTheDocument());
      await new Promise((resolve) => setTimeout(resolve, 300));
      expect(screen.queryByText('Connected Apps')).toBeNull();
      window.history.replaceState({}, '', '/');
    });

    it('does not offer the mail server and LDAP sub-tabs', async () => {
      served = { ...mockSettings };
      window.history.replaceState({}, '', '/?tab=users');
      renderPage();

      await waitFor(() => expect(screen.getByRole('button', { name: /^Two-Factor Auth/ })).toBeInTheDocument());
      expect(screen.queryByRole('button', { name: /^LDAP/ })).toBeNull();
      expect(screen.queryByRole('button', { name: /^Email Authentication/ })).toBeNull();
      window.history.replaceState({}, '', '/');
    });
  });
});
