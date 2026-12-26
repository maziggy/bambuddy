import type { Page } from '@playwright/test';

/** Realistic insets: Dynamic Island iPhone upright, sideways, and an iPad with a home indicator. */
export const PORTRAIT_INSETS = { top: 59, right: 0, bottom: 34, left: 0 };
export const LANDSCAPE_INSETS = { top: 0, right: 59, bottom: 21, left: 59 };
export const IPAD_INSETS = { top: 24, right: 0, bottom: 20, left: 0 };

type Insets = typeof PORTRAIT_INSETS;

const frame = `<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900">
  <rect width="1600" height="900" fill="#98aab8"/><rect x="500" y="300" width="600" height="400" fill="#5b6b78"/>
</svg>`;

const printer = (id: number, name: string, model: string) => ({
  id, name, model, model_code: null, serial_number: `ios-fixture-${id}`, ip_address: '192.0.2.1', firmware_version: null,
  location: null, nozzle_count: 1, supports_nozzle_flow_type: false, is_active: true, auto_archive: true,
  external_camera_url: null, external_camera_type: null, external_camera_enabled: true, external_camera_snapshot_url: null,
  camera_rotation: 0, plate_detection_enabled: false, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
});

const status = (id: number, name: string, printing: boolean) => ({
  id, name, connected: true, state: printing ? 'RUNNING' : 'IDLE', current_print: printing ? 'Bracket.3mf' : null,
  subtask_name: printing ? 'Bracket' : null, current_archive_id: null, current_plate_id: null, gcode_file: null,
  progress: printing ? 42 : null, remaining_time: printing ? 83 : null, layer_num: printing ? 84 : null, total_layers: printing ? 200 : null,
  temperatures: { nozzle: 217, nozzle_target: 220, bed: 60, bed_target: 60, chamber: 34 }, cover_url: null, hms_errors: [],
  ams: [], ams_exists: false, vt_tray: [], store_to_sdcard: false, timelapse: false, ipcam: true, wifi_signal: -52,
  wired_network: false, door_open: false, nozzles: [], nozzle_rack: [], print_options: null, stg_cur: -1, stg_cur_name: null,
  stg: [], airduct_mode: 0, speed_level: 2, chamber_light: true, active_extruder: 0, ams_mapping: [], ams_extruder_map: {},
  fila_switch: null, tray_now: 255, expected_tray: null, previous_tray: null, ams_status_main: 0, ams_status_sub: 0,
  mc_print_sub_stage: 0, last_ams_update: 0, printable_objects_count: 0, cooling_fan_speed: 50, big_fan1_speed: 0,
  big_fan2_speed: 0, heatbreak_fan_speed: 0, firmware_version: '01.08.00.00', developer_mode: true, ams_filament_backup: null,
  awaiting_plate_clear: false, supports_drying: false,
});

const queueItem = (id: number, name: string, itemStatus: 'pending' | 'printing') => ({
  id, printer_id: 1, printer_name: 'Workshop X1C', target_model: null, target_location: null, required_filament_types: null,
  created_by_id: 1,
  waiting_reason: null, archive_id: null, library_file_id: id, position: id, scheduled_time: null, require_previous_success: false,
  auto_off_after: false, manual_start: true, filament_short: false, skip_filament_check: false, ams_mapping: null,
  filament_overrides: null, plate_id: null, bed_levelling: true, flow_cali: false, vibration_cali: false, layer_inspect: false,
  timelapse: false, use_ams: false, nozzle_offset_cali: false, preheat_override: 'inherit', preheat_chamber_target_override: null,
  status: itemStatus, started_at: itemStatus === 'printing' ? '2026-12-24T08:00:00Z' : null, completed_at: null, error_message: null,
  created_at: '2026-12-24T07:00:00Z', library_file_name: name, print_time_seconds: 5400, filament_used_grams: 38, filament_type: 'PLA',
});

export interface IosFixtureOptions {
  dark?: boolean;
  insets?: Insets;
  authEnabled?: boolean;
  /** Signed-in user's permissions; implies authentication. */
  permissions?: string[];
  /** Render /login as if no session exists (auth enabled, /auth/me fails). */
  signedOut?: boolean;
  /** Count requests per path so tests can prove a refetch. */
  requests?: Map<string, number>;
}

/** Deterministic API for a page that behaves like the installed iOS web app. */
export async function installIosFixture(page: Page, options: IosFixtureOptions = {}) {
  const { dark = false, insets = PORTRAIT_INSETS, requests } = options;
  const authEnabled = options.authEnabled ?? (Boolean(options.permissions) || Boolean(options.signedOut));
  await page.addInitScript(({ dark, insets }) => {
    Object.defineProperty(navigator, 'standalone', { configurable: true, value: true });
    localStorage.setItem('bambutrack_language', 'en');
    localStorage.setItem('i18nextLng', 'en');
    localStorage.setItem('theme-mode', dark ? 'dark' : 'light');
    // env() is 0 outside a device, so tests override the shared variables.
    const apply = () => {
      const root = document.documentElement;
      if (!root) return false;
      for (const [side, value] of Object.entries(insets)) root.style.setProperty(`--safe-${side}`, `${value}px`);
      return true;
    };
    if (!apply()) new MutationObserver((_, observer) => { if (apply()) observer.disconnect(); }).observe(document, { childList: true });
  }, { dark, insets });
  await page.route('**/sw-register.js', route => route.fulfill({ contentType: 'application/javascript', body: '' }));
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname.replace(/\/+$/, '').replace('/api/v1', '');
    requests?.set(path, (requests.get(path) ?? 0) + 1);
    if (/\/camera\/(?:stream|snapshot)$/.test(path) || path.includes('/thumbnail')) {
      return route.fulfill({ contentType: 'image/svg+xml', body: frame });
    }
    const cameraStatus = /^\/printers\/(\d+)\/camera\/status$/.exec(path);
    if (cameraStatus) {
      // A live, unstalled MJPEG stream so the viewer keeps the img attached.
      return route.fulfill({ json: { active: true, stalled: false } });
    }
    const cameraStreamInfo = /^\/printers\/(\d+)\/camera\/stream-info$/.exec(path);
    if (cameraStreamInfo) {
      return route.fulfill({
        json: {
          printer_id: Number(cameraStreamInfo[1]),
          source: 'built_in_rtsp',
          pipeline: 'go2rtc',
          go2rtc_stream: 'printer',
          port: 1984,
          camera_profile: null,
        },
      });
    }
    const user = { id: 1, username: 'operator', role: 'user', is_active: true, is_admin: false, groups: [], permissions: options.permissions ?? [] };
    const printerStatus = /^\/printers\/(\d+)\/status$/.exec(path);
    if (options.signedOut && path === '/auth/me') {
      return route.fulfill({ status: 401, json: { detail: 'Not authenticated' } });
    }
    const interlock = /^\/ha-sensors\/printers\/(\d+)\/interlock-override$/.exec(path);
    if (interlock) {
      return route.fulfill({
        json: { printer_id: Number(interlock[1]), overridden: false, username: null, reason: null, created_at: null, overrideable_sensors: [] },
      });
    }
    const filamentReqs = /^\/library\/files\/(\d+)\/filament-requirements$/.exec(path);
    if (filamentReqs) {
      return route.fulfill({
        json: { file_id: Number(filamentReqs[1]), filename: 'Bracket.3mf', filaments: [] },
      });
    }
    const libraryPlates = /^\/library\/files\/(\d+)\/plates$/.exec(path);
    if (libraryPlates) {
      return route.fulfill({
        json: {
          file_id: Number(libraryPlates[1]),
          filename: 'Bracket.3mf',
          is_multi_plate: false,
          plates: [{
            index: 1, name: 'Bracket', objects: ['Bracket'], object_count: 1,
            has_thumbnail: false, thumbnail_url: null, print_time_seconds: 5400,
            filament_used_grams: 38, filaments: [],
          }],
        },
      });
    }
    const data: unknown = printerStatus ? status(Number(printerStatus[1]), 'Workshop X1C', printerStatus[1] === '1') : ({
      '/auth/status': {
        auth_enabled: authEnabled,
        requires_setup: false,
        // A future session expiry makes AuthContext fetch /auth/me instead of
        // dropping straight to the login page.
        ...(authEnabled ? { session_expires_at: Math.floor(Date.now() / 1000) + 3600 } : {}),
      },
      '/auth/me': user,
      '/auth/encryption-status': {
        key_configured: true, key_source: 'generated', decryption_broken: false, migration_error_count: 0,
        legacy_plaintext_rows: { oidc_providers: 0, user_totp: 0 }, encrypted_rows: { oidc_providers: 0, user_totp: 0 },
      },
      '/auth/advanced-auth/status': { advanced_auth_enabled: false, smtp_configured: false },
      '/auth/ws-token': { token: 'fixture' },

      '/updates/version': { version: '1.2.8.7' },
      '/updates/check': { update_available: false },
      '/inventory/colors/map': { colors: {}, by_material: {}, bambu: [], preset_materials: {} },
      '/settings/ui-flags': { camera_view_mode: 'window', currency: 'EUR', check_updates: false },
      '/settings/ui-preferences': { show_developer_lan_warning: false, show_sponsor_prompts: false },
      '/settings': { currency: 'EUR' },
      '/support/debug-logging': { enabled: false },
      '/pending-uploads/count': { count: 0 },
      '/printers': [printer(1, 'Workshop X1C', 'X1C'), printer(2, 'Office P1S', 'P1S')],
      '/printers/1': printer(1, 'Workshop X1C', 'X1C'),
      '/printers/2': printer(2, 'Office P1S', 'P1S'),
      '/queue': [queueItem(1, 'Bracket.3mf', 'printing'), ...Array.from({ length: 8 }, (_, i) => queueItem(i + 2, `Part ${i + 1}.3mf`, 'pending'))],
      '/projects': [{ id: 11, name: 'Workshop shelf', color: '#00ae42', archive_count: 0, completed_count: 0, failed_count: 0, queue_count: 0 }],
    } as Record<string, unknown>)[path] ?? [];
    return route.fulfill({ json: data });
  });
}
