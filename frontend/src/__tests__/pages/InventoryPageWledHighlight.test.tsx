/**
 * The Filament search drives the WLED spool highlight:
 *  - while searching, the spools the page currently shows (with their storage
 *    location and colour) are posted to /inventory/wled-search/highlight after
 *    a short debounce,
 *  - an empty result set (or clearing the search) posts an empty list,
 *  - leaving the page releases an active highlight immediately.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import InventoryPageRouter from '../../pages/InventoryPage';
import { server } from '../mocks/server';

const MOCK_SETTINGS = {
  auto_archive: false,
  save_thumbnails: false,
  capture_finish_photo: false,
  default_filament_cost: 25.0,
  currency: 'USD',
  energy_cost_per_kwh: 0.15,
  energy_tracking_mode: 'total',
  spoolman_enabled: false,
  spoolman_url: '',
  spoolman_sync_mode: 'auto',
  spoolman_disable_weight_sync: false,
  spoolman_report_partial_usage: true,
  check_updates: false,
  check_printer_firmware: false,
  include_beta_updates: false,
  language: 'en',
  notification_language: 'en',
  bed_cooled_threshold: 35,
  ams_humidity_good: 40,
  ams_humidity_fair: 60,
  ams_temp_good: 28,
  ams_temp_fair: 35,
  ams_history_retention_days: 30,
  per_printer_mapping_expanded: false,
  date_format: 'system',
  time_format: 'system',
  default_printer_id: null,
  dark_style: 'classic',
  dark_background: 'neutral',
  dark_accent: 'green',
  light_style: 'classic',
  light_background: 'neutral',
  light_accent: 'green',
  ftp_retry_enabled: true,
  ftp_retry_count: 3,
  ftp_retry_delay: 2,
  ftp_timeout: 30,
  mqtt_enabled: false,
  mqtt_broker: '',
  mqtt_port: 1883,
  mqtt_username: '',
  mqtt_password: '',
  mqtt_topic_prefix: 'bambuddy',
  mqtt_use_tls: false,
  external_url: '',
  ha_enabled: false,
  ha_url: '',
  ha_token: '',
  ha_url_from_env: false,
  ha_token_from_env: false,
  ha_env_managed: false,
  library_disk_warning_gb: 5.0,
  camera_view_mode: 'window',
  preferred_slicer: 'bambu_studio',
  prometheus_enabled: false,
  prometheus_token: '',
  low_stock_threshold: 20.0,
};

function spool(id: number, material: string, brand: string, locationId: number | null) {
  return {
    id,
    material,
    subtype: 'Basic',
    brand,
    color_name: material === 'PLA' ? 'Red' : 'Black',
    rgba: material === 'PLA' ? 'FF0000FF' : '000000FF',
    color_name_is_synthesized: false,
    label_weight: 1000,
    core_weight: 250,
    weight_used: 100,
    slicer_filament: null,
    slicer_filament_name: null,
    nozzle_temp_min: 190,
    nozzle_temp_max: 230,
    note: null,
    tag_uid: null,
    tray_uuid: null,
    data_origin: null,
    tag_type: null,
    archived_at: null,
    created_at: '2025-01-01T00:00:00Z',
    updated_at: '2025-01-01T00:00:00Z',
    k_profiles: [],
    cost_per_kg: null,
    last_scale_weight: null,
    last_weighed_at: null,
    storage_location: locationId ? `Location ${locationId}` : null,
    location_id: locationId,
    weight_locked: false,
    low_stock_threshold_pct: null,
    category: null,
    material_number: null,
    suppliers: [],
  };
}

const SPOOLS = [
  spool(1, 'PLA', 'Bambu Lab', 10),
  spool(2, 'PETG', 'Sunlu', 20),
  spool(3, 'PLA', 'Sunlu', 10),
];

describe('InventoryPage WLED highlight wiring', () => {
  const originalLocation = window.location.href;
  afterEach(() => {
    window.history.replaceState({}, '', originalLocation);
  });

  function setup() {
    const calls: number[][] = [];
    const payloads: Array<Array<{ id: number; location_id: number | null; rgba: string | null }>> = [];
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(MOCK_SETTINGS)),
      http.get('/api/v1/settings/spoolman', () => HttpResponse.json({
        spoolman_enabled: 'false', spoolman_url: '', spoolman_sync_mode: 'auto',
        spoolman_disable_weight_sync: 'false', spoolman_report_partial_usage: 'true',
      })),
      http.get('/api/v1/inventory/spools', () => HttpResponse.json(SPOOLS)),
      http.get('/api/v1/inventory/spools/:id/usage', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/locations', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/colors', () => HttpResponse.json([])),
      http.get('/api/v1/inventory/colors/map', () => HttpResponse.json({})),
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
      http.post('/api/v1/inventory/wled-search/highlight', async ({ request }) => {
        const body = await request.json() as {
          spools: Array<{ id: number; location_id: number | null; rgba: string | null }>;
        };
        calls.push(body.spools.map((spool) => spool.id));
        payloads.push(body.spools);
        return HttpResponse.json({
          active: body.spools.length > 0,
          matched_spools: body.spools.length,
          located_spools: 0,
          locations: [],
        });
      }),
    );
    return { calls, payloads };
  }

  it('posts the matching spools with their locations while searching, clears on empty results and releases on unmount', async () => {
    const { calls, payloads } = setup();
    const view = render(<InventoryPageRouter />);
    const search = await screen.findByPlaceholderText('Search spools...');

    await userEvent.type(search, 'PLA');
    await waitFor(() => expect(calls).toContainEqual([1, 3]));
    expect(payloads[payloads.length - 1]).toEqual([
      { id: 1, location_id: 10, rgba: 'FF0000FF' },
      { id: 3, location_id: 10, rgba: 'FF0000FF' },
    ]);
    expect(calls.every((ids) => ids.length === 0 || ids.includes(1) || ids.includes(3))).toBe(true);

    // Non-matching search: the page shows no spools, so the highlight is cleared.
    await userEvent.clear(search);
    await userEvent.type(search, 'nichtsda');
    await waitFor(() => expect(calls[calls.length - 1]).toEqual([]));

    // A different search highlights its own match after the debounce.
    await userEvent.clear(search);
    await userEvent.type(search, 'PETG');
    await waitFor(() => expect(calls[calls.length - 1]).toEqual([2]));

    // Leaving the page while a highlight is active releases it immediately.
    const countBeforeUnmount = calls.length;
    view.unmount();
    await waitFor(() => expect(calls.length).toBeGreaterThan(countBeforeUnmount));
    expect(calls[calls.length - 1]).toEqual([]);
  });

  it('does not post before the user searches', async () => {
    const { calls, payloads } = setup();
    render(<InventoryPageRouter />);
    await screen.findByPlaceholderText('Search spools...');
    await waitFor(() => expect(screen.getAllByText('Sunlu').length).toBeGreaterThan(0));
    // Give the empty-highlight debounce time to fire if it were sent.
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(calls).toEqual([]);
    expect(payloads).toEqual([]);
  });

  it('refreshes the same spools after 60 seconds while a search stays open', async () => {
    const { calls, payloads } = setup();
    const view = render(<InventoryPageRouter />);
    const search = await screen.findByPlaceholderText('Search spools...');
    await waitFor(() => expect(screen.getAllByText('Sunlu').length).toBeGreaterThan(0));

    vi.useFakeTimers();
    try {
      fireEvent.change(search, { target: { value: 'PLA' } });
      await vi.advanceTimersByTimeAsync(180);
      expect(calls).toContainEqual([1, 3]);
      const firstPayload = payloads[payloads.length - 1];
      const countBeforeRefresh = calls.length;

      await vi.advanceTimersByTimeAsync(60_000);
      await vi.advanceTimersByTimeAsync(0);

      expect(calls.length).toBe(countBeforeRefresh + 1);
      expect(calls[calls.length - 1]).toEqual([1, 3]);
      expect(payloads[payloads.length - 1]).toEqual(firstPayload);
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });
});
