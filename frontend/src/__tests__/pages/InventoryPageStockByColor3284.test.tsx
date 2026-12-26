/**
 * Stock by colour on the Inventory page (#3284): what is left of each
 * material, subtype and colour, opened from the By Material card.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import InventoryPageRouter from '../../pages/InventoryPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const baseSettings = {
  auto_archive: true,
  save_thumbnails: true,
  capture_finish_photo: true,
  default_filament_cost: 25.0,
  currency: 'USD',
  energy_cost_per_kwh: 0.15,
  energy_tracking_mode: 'total',
  spoolman_enabled: false,
  spoolman_url: '',
  spoolman_sync_mode: 'auto',
  spoolman_disable_weight_sync: false,
  spoolman_report_partial_usage: true,
  check_updates: true,
  check_printer_firmware: true,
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

const baseSpool = {
    id: 1,
    material: 'PLA',
    subtype: null,
    brand: 'Polymaker',
    color_name: 'Red',
    rgba: 'FF0000FF',
    label_weight: 1000,
    core_weight: 250,
    weight_used: 300,
    weight_used_baseline: 0,
    slicer_filament: null,
    slicer_filament_name: null,
    nozzle_temp_min: null,
    nozzle_temp_max: null,
    note: null,
    added_full: null,
    last_used: null,
    encode_time: null,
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
  };

const spool = (over: Record<string, unknown>) => ({ ...baseSpool, ...over });

const mockSpools = [
  spool({ id: 1, material: 'PLA', subtype: 'Basic', brand: 'Bambu Lab', color_name: 'Black', rgba: '000000FF', weight_used: 200 }),
  spool({ id: 2, material: 'PLA', subtype: 'Basic', brand: 'Polymaker', color_name: 'black', rgba: '101010FF', weight_used: 0 }),
  spool({ id: 3, material: 'PLA', subtype: 'Matte', brand: 'Bambu Lab', color_name: 'Black', rgba: '000000FF', weight_used: 0 }),
  spool({ id: 6, material: 'PLA', subtype: 'Basic', brand: 'Bambu Lab', color_name: 'White', rgba: 'FFFFFFFF', weight_used: 600 }),
  spool({ id: 4, material: 'PETG', subtype: null, brand: 'eSun', color_name: 'Blue', rgba: '0000FFFF', weight_used: 0 }),
  spool({ id: 5, material: 'PLA', subtype: 'Basic', brand: 'Bambu Lab', color_name: 'Black', rgba: '000000FF', weight_used: 0, archived_at: '2026-04-01T00:00:00Z' }),
];

describe('InventoryPage — stock by colour (#3284)', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json(baseSettings)),
      http.get('/api/v1/inventory/spools', () => HttpResponse.json(mockSpools)),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([])),
      http.get('/api/v1/spoolman/settings', () => HttpResponse.json({ spoolman_enabled: 'false' })),
    );
  });

  it('sums each material, subtype and colour over the active spools', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);

    await user.click(await screen.findByRole('button', { name: 'By colour' }));

    const panel = screen.getByRole('region', { name: 'Stock by colour' });
    const rows = within(panel)
      .getAllByTestId('stock-by-color-row')
      .map((row) => Array.from(row.querySelectorAll('td')).map((td) => td.textContent?.trim()));
    expect(rows).toEqual([
      ['PLA Basic', 'Black', '2', '1.8 kg'],
      // Heaviest first within a material, not alphabetical
      ['PLA Matte', 'Black', '1', '1.0 kg'],
      ['PLA Basic', 'White', '1', '400 g'],
      ['PETG', 'Blue', '1', '1.0 kg'],
    ]);
  });

  it('lists the brands a row adds up', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);

    await user.click(await screen.findByRole('button', { name: 'By colour' }));

    expect(screen.getByTitle('Brands: Bambu Lab, Polymaker')).toBeInTheDocument();
  });

  it('closes again', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);

    await user.click(await screen.findByRole('button', { name: 'By colour' }));
    await user.click(within(screen.getByRole('region', { name: 'Stock by colour' })).getByRole('button', { name: 'Close' }));

    expect(screen.queryByRole('region', { name: 'Stock by colour' })).not.toBeInTheDocument();
  });
});
