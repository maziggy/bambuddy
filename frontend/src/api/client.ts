import type { KProfileWriteResult } from '../utils/kprofileWrite';
import type { BambuCatalogColor } from '../utils/colors';
import type { ArchivePlatesResponse, LibraryFilePlatesResponse, MixedFilament } from '../types/plates';
import { batched, byField, byId } from './batch';

const API_BASE = '/api/v1';

export class ApiError extends Error {
  status: number;
  /** Stable error code from a structured backend detail (`{code, message}`).
   *  Frontend uses this to look up an i18n key instead of showing the raw
   *  English fallback. Null when the backend returned a plain-string detail. */
  code: string | null;
  /** Full structured detail object when the backend returned `{code, ...}`
   *  with additional fields (e.g. the deficit list for 409s on queue
   *  start, #1496). Null for plain-string or array-shaped details. */
  detail: Record<string, unknown> | null;
  constructor(
    message: string,
    status: number,
    code: string | null = null,
    detail: Record<string, unknown> | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

// Auth token storage
// By default tokens are stored in sessionStorage (tab-scoped, cleared on close).
// When the token originates from the ?token= URL param (kiosk bootstrap), it is
// additionally persisted in localStorage so the kiosk survives page reloads.
// 'persistent' also writes to localStorage so the token survives tab close
// (used by Remember Me and the ?token= kiosk bootstrap).
let authToken: string | null =
  sessionStorage.getItem('auth_token') ?? localStorage.getItem('auth_token');

export type TokenPersistence = 'session' | 'persistent';

export function setAuthToken(token: string | null, persistence: TokenPersistence = 'session') {
  authToken = token;
  try {
    if (token) {
      sessionStorage.setItem('auth_token', token);
    } else {
      sessionStorage.removeItem('auth_token');
    }
  } catch (err) {
    // Storage unavailable (quota exceeded, private mode): in-memory token still works for this tab.
    console.warn('setAuthToken: sessionStorage unavailable, token kept in-memory only', err);
  }
  try {
    if (!token) {
      localStorage.removeItem('auth_token');
    } else if (persistence === 'persistent') {
      localStorage.setItem('auth_token', token);
    }
  } catch (err) {
    console.warn('setAuthToken: localStorage operation failed', err);
  }
}

export function getAuthToken(): string | null {
  return authToken;
}

// Query-param tokens for <img>/<video> src URLs, which can't carry an
// Authorization header. There are two, and which one a URL takes is decided
// by what the URL points at, not by convenience:
//
//   streamToken — live camera only. Minting one costs camera:view.
//   mediaToken  — thumbnails, previews, timelapses, covers, icons. Minted by
//                 any signed-in user and carries their identity, so those
//                 routes can apply the same ownership rules as everywhere else.
//
// Before #3025 the stream token served both, which meant a user could not see
// a library thumbnail without also being granted the live feed of the room the
// printer sits in — and, because a stream token names nobody, those routes had
// no identity to scope by and served any row to any holder.
let streamToken: string | null = null;
let mediaToken: string | null = null;

export function setStreamToken(token: string | null) {
  streamToken = token;
}

export function getStreamToken(): string | null {
  return streamToken;
}

export function setMediaToken(token: string | null) {
  mediaToken = token;
}

export function getMediaToken(): string | null {
  return mediaToken;
}

/** Append the camera stream token to a URL if available (live camera only). */
export function withStreamToken(url: string): string {
  if (!streamToken) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(streamToken)}`;
}

/** Append the media token to a URL if available (for <img>/<video> src). */
export function withMediaToken(url: string): string {
  if (!mediaToken) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(mediaToken)}`;
}

function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  // RFC 5987: filename*=utf-8''percent-encoded-name
  const rfc5987Match = header.match(/filename\*=(?:UTF-8|utf-8)''(.+?)(?:;|$)/);
  if (rfc5987Match) {
    try { return decodeURIComponent(rfc5987Match[1]); } catch { /* fall through */ }
  }
  // Standard: filename="name" or filename=name
  const standardMatch = header.match(/filename="?([^";\n]+)"?/);
  return standardMatch?.[1] || null;
}

/** Extensions the desktop slicers open over the handoff (`DESKTOP_SLICEABLE_FILE_TYPES`). */
const SLICER_URL_EXTENSIONS = ['3mf', 'stl', 'step', 'stp'];

/**
 * The name at the end of a slicer download URL. The slicer picks its loader
 * from this name, not from the bytes, so it has to end in the file's real
 * extension: an STL named `x.stl.3mf` is read as a 3MF and fails (#3849).
 * A display name without one (#1413) gets the file's type, or `.3mf` when the
 * type is not known.
 */
function buildSlicerUrlFilename(filename: string, fileType?: string | null): string {
  const safe = filename.replace(/[/\\?#]/g, '_');
  const lower = safe.toLowerCase();
  const type = (fileType || '').toLowerCase();
  if (type) return lower.endsWith(`.${type}`) ? safe : `${safe}.${type}`;
  return SLICER_URL_EXTENSIONS.some((ext) => lower.endsWith(`.${ext}`)) ? safe : `${safe}.3mf`;
}

/** POST JSON and return the response body as a Blob (label PDFs and images). */
async function postForBlob(endpoint: string, data: unknown, signal?: AbortSignal): Promise<Blob> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
  const response = await fetch(`${API_BASE}${endpoint}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(data),
    signal,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : `HTTP ${response.status}`);
  }
  return response.blob();
}

async function request<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...options.headers as Record<string, string>,
  };

  // Add auth token if available
  if (authToken) {
    headers['Authorization'] = `Bearer ${authToken}`;
  }

  const response = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    cache: 'no-store', // Prevent browser caching of API responses
    credentials: 'include', // Required for HttpOnly cookies (e.g. 2fa_challenge)
    headers,
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = error.detail;
    let message: string;
    let code: string | null = null;
    if (typeof detail === 'string') {
      message = detail;
    } else if (Array.isArray(detail)) {
      // FastAPI 422 shape: each entry has `msg` like "Value error, <real msg>".
      // Strip the prefix and join. Fall back to raw JSON if every entry has an
      // empty msg (defensive — shouldn't happen with stock Pydantic, but the
      // previous fallback masked the real cause as a bare "HTTP 422" toast).
      const joined = detail
        .map((e: { msg?: string }) => (e.msg ?? '').replace(/^Value error,\s*/i, ''))
        .filter(Boolean)
        .join('; ');
      message = joined || JSON.stringify(detail) || `HTTP ${response.status}`;
    } else if (detail && typeof detail === 'object') {
      // Structured detail `{code, message, ...}` — frontend uses the code
      // to pick an i18n key, message is the English fallback, any extra
      // fields land on ApiError.detail (e.g. `deficit` for #1496).
      code = typeof detail.code === 'string' ? detail.code : null;
      message = typeof detail.message === 'string' ? detail.message : `HTTP ${response.status}`;
    } else {
      message = `HTTP ${response.status}`;
    }
    const structuredDetail = detail && typeof detail === 'object' && !Array.isArray(detail)
      ? (detail as Record<string, unknown>)
      : null;

    // Handle 401 Unauthorized - only clear token if it's actually invalid
    // Don't clear on "Authentication required" which might be a timing issue
    if (response.status === 401) {
      const invalidTokenMessages = [
        'Could not validate credentials',
        'Token has expired',
        'User not found or inactive',
        'Invalid API key',
        'API key has expired',
      ];
      if (invalidTokenMessages.some(m => message.includes(m))) {
        setAuthToken(null);
        // Notify AuthContext so the protected route guard re-evaluates and
        // redirects to /login on the same tab — without this, AuthContext.user
        // stays cached and the tab silently fails every request until a manual
        // refresh remounts AuthProvider (#1698, reported by @TCL987).
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth:expired'));
        }
      }
    }

    throw new ApiError(message, response.status, code, structuredDetail);
  }

  // Handle empty responses (204 No Content, etc.)
  const contentLength = response.headers.get('content-length');
  if (response.status === 204 || contentLength === '0') {
    return undefined as T;
  }

  return await response.json();
}

/** Upload a CSV to the spool import endpoint (#1576). Multipart, so it bypasses
 *  `request<T>()` (which sends JSON): the browser must set the form-data
 *  boundary itself. `dryRun` toggles preview-only vs. real import. */
async function uploadSpoolsCsv<T>(file: File, dryRun: boolean): Promise<T> {
  const form = new FormData();
  form.append('file', file);
  const headers: Record<string, string> = {};
  if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
  const response = await fetch(`${API_BASE}/inventory/spools/import${dryRun ? '?dry_run=true' : ''}`, {
    method: 'POST',
    headers,
    body: form,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    // detail may be a plain string or a structured {code, message} object
    // (e.g. the 413 too-large response). Surface the human message either way.
    const detail = error?.detail;
    const message = typeof detail === 'string' ? detail : detail?.message;
    throw new Error(message || `HTTP ${response.status}`);
  }
  return response.json();
}

// Camera diagnostic result (#1395 follow-up). Returned by
// POST /printers/{id}/camera/diagnose; the frontend modal renders one
// row per stage and looks up the summary code in i18n for the user-
// facing remediation hint.
export interface CameraDiagnoseStage {
  name: 'tcp_reachable' | 'first_frame' | 'live_stream_active';
  status: 'ok' | 'failed' | 'skipped';
  duration_ms: number;
  code: string | null;
}

export interface CameraDiagnoseResult {
  printer_id: number;
  protocol: 'rtsp' | 'chamber_image';
  port: number;
  // 'default' = historical X1/H2 tuning. Anything else = this model has
  // an override entry in backend/app/services/camera_profiles.py.
  profile: string;
  overall_status: 'ok' | 'failed';
  stages: CameraDiagnoseStage[];
  // i18n key under `camera.diagnose.summary.*`.
  summary_code: string;
}

// Connection diagnostic (GET /printers/{id}/diagnostic and
// POST /printers/diagnostic). Each check's `id` + `status` resolve a
// localized title/fix under `diagnostic.check.*`; `params` interpolate it.
export type DiagnosticStatus = 'pass' | 'fail' | 'warn' | 'skip';

export interface DiagnosticCheck {
  id:
    | 'port_mqtt'
    | 'port_ftps'
    | 'port_rtsps'
    | 'network_mode'
    | 'subnet'
    | 'mqtt_auth'
    | 'developer_mode';
  status: DiagnosticStatus;
  params: Record<string, string | number>;
}

export interface PrinterDiagnosticResult {
  printer_id: number | null;
  ip_address: string;
  overall: 'ok' | 'warnings' | 'problems';
  checks: DiagnosticCheck[];
}

// --- Log-health scan: self-service triage on the System page + bug reporter.
// The backend matches recent logs against a curated known-issue catalog;
// human-readable cause/fix text is rendered from i18n keys keyed by signature_id.
export type LogFindingSeverity = 'error' | 'warning';
export type LogFindingCategory = 'layer8' | 'environment' | 'bug';

export interface LogFinding {
  signature_id: string;
  severity: LogFindingSeverity;
  category: LogFindingCategory;
  wiki_anchor: string;
  count: number;
  first_seen: string;
  last_seen: string;
  sample: string;
}

export interface SystemHealthResult {
  findings: LogFinding[];
  scanned_entries: number;
  log_available: boolean;
  summary: {
    total: number;
    layer8: number;
    environment: number;
    bug: number;
  };
}

// Long-lived camera tokens (#1108). The `token` field is populated only on the
// create response — listing endpoints set it to null because the plaintext
// value is shown to the user exactly once.
//
// 'camera_stream' reaches the video endpoints only. 'camwall' additionally
// reaches the read-only Cam Wall feed, which names the printers (#2531), so it
// is a separate scope rather than a widening of tokens already in the wild.
export type LongLivedTokenScope = 'camera_stream' | 'camwall' | 'overlay';

export interface LongLivedCameraToken {
  id: number;
  user_id: number;
  name: string;
  scope: LongLivedTokenScope;
  lookup_prefix: string;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
  token: string | null;
}

// An external application that signs users in with their Bambuddy account.
// `client_secret` is present only in the create / rotate responses.
export interface ConnectedApp {
  id: number;
  name: string;
  client_id: string;
  redirect_uri: string;
  enabled: boolean;
  created_at: string;
  last_used_at: string | null;
  client_secret?: string;
}

export interface ConnectAuthorizeInfo {
  app_name: string;
  username: string;
  already_granted: boolean;
}

// One row of the token-authenticated Cam Wall feed (#2531). Deliberately
// smaller than PrinterStatus: no serial, no IP, no print filename — a kiosk URL
// is not a secret, so the payload behind it must not be either.
export interface CamWallPrinter {
  id: number;
  name: string;
  camera_rotation: number;
  connected: boolean;
  state: string | null;
  progress: number | null;
  remaining_time: number | null;
  layer_num: number | null;
  total_layers: number | null;
  hms_errors: HMSError[];
  // A queue job heating the printer (#3839): stage and soak only.
  queue_preheat?: Pick<QueuePreheat, 'stage' | 'soak_seconds' | 'soak_ends_at'> | null;
}

// Streaming-overlay feed (#2613). The subset of print state the /overlay page
// draws for one printer, served behind an `overlay`-scoped token so OBS embeds
// with no login session can read it. Unlike CamWallPrinter this names the file
// being printed (the overlay shows the part on screen).
export interface OverlayStatus {
  id: number;
  name: string;
  model: string | null;
  camera_rotation: number;
  connected: boolean;
  state: string | null;
  current_print: string | null;
  gcode_file: string | null;
  progress: number | null;
  remaining_time: number | null;
  layer_num: number | null;
  total_layers: number | null;
  stg_cur_name: string | null;
  // Nozzle / bed / chamber readings for the overlay's temperature fields
  // (#1422). Only the keys a viewer is shown; chamber is absent on models
  // without a real sensor.
  temperatures: Record<string, number>;
  time_format: 'system' | '12h' | '24h';
}

// Printer types

/** A filament loaded on some printer of a model (`GET /printers/available-filaments`). */
export interface AvailableFilament {
  type: string;
  color: string;
  tray_info_idx: string;
  tray_sub_brands: string;
  extruder_id: number | null;
  /** Colour name of the inventory spool assigned to the tray; null without one,
   *  and always with Spoolman (#4093). */
  color_name?: string | null;
}

// Built-in inventory entries offered as filament overrides (#3590).
/** One inventory entry (type + colour + variant). */
export interface InventoryFilament {
  type: string;
  /** "#RRGGBB" */
  color: string;
  /** Specific Bambu variant id, '' when the spool's preset resolves to none. */
  tray_info_idx: string;
  subtype: string;
  color_name: string;
  rgba: string | null;
  extra_colors: string | null;
  effect_type: string | null;
  spool_count: number;
  remaining_grams: number;
}

export interface InventoryFilamentsResponse {
  /** False in Spoolman mode, where there is no built-in inventory. */
  inventory_available: boolean;
  filaments: InventoryFilament[];
}

// Printer locations (groups) and their appearance (#2962). `id` is null for a
// location only printers carry, with no row of its own yet.
export interface PrinterLocation {
  id: number | null;
  name: string;
  icon: string | null;
  color: string | null;
  printer_count: number;
}

export interface PrinterLocationUpdate {
  name: string;
  new_name?: string;
  icon?: string | null;
  color?: string | null;
}

export interface WLEDPresets {
  idle: number | null;
  prepare: number | null;
  printing: number | null;
  paused: number | null;
  finished: number | null;
  error: number | null;
  queue_waiting: number | null;
  filament_problem: number | null;
  hms_error: number | null;
  offline: number | null;
}

export interface WLEDConfig {
  enabled: boolean;
  base_url: string | null;
  presets: WLEDPresets;
  finished_timeout_seconds: number | null;
}

export interface WLEDPreset {
  id: number;
  name: string;
}

export interface WLEDConnectionInfo {
  name: string | null;
  version: string | null;
}

export interface LocationWLEDConfig {
  url: string;
  segment: number;
  first_led: number;
  led_count: number;
}

export interface WLEDSpoolSearchConfig {
  enabled: boolean;
  brightness: number;
  color: string;
  spool_color: boolean;
}

export interface WLEDSpoolHighlightItem {
  id: number;
  location_id: number | null;
  rgba: string | null;
}

export interface WLEDSpoolHighlightResponse {
  active: boolean;
  matched_spools: number;
  located_spools: number;
  locations: Array<{ location_id: number; name: string; count: number }>;
}

export interface WLEDSpoolConnectionInfo {
  name: string | null;
  version: string | null;
  leds: number | null;
  max_segments: number | null;
}

export interface Printer {
  id: number;
  name: string;
  serial_number: string;
  ip_address: string;
  // Optional because the backend only returns access_code when the caller has
  // PRINTERS_UPDATE — Admin / Operator JWTs or auth-disabled mode. Viewers and
  // API keys receive a Printer without this field.
  access_code?: string;
  model: string | null;
  location: string | null;  // Group/location name
  nozzle_count: number;  // 1 or 2, auto-detected from MQTT
  // Model is sold with both Standard and High Flow nozzles, so a K-profile's
  // flow type is a real choice. Derived from the model, not the nozzle count —
  // only the A-series has a single variant.
  supports_nozzle_flow_type: boolean;
  is_active: boolean;
  maintenance_reason: string | null;  // why it is in maintenance mode, null when it is not (#3800)
  auto_archive: boolean;
  external_camera_url: string | null;
  external_camera_type: string | null;  // "mjpeg", "rtsp", "snapshot"
  external_camera_enabled: boolean;
  external_camera_snapshot_url: string | null;  // optional single-frame override (#1177)
  camera_rotation: number;  // 0, 90, 180, 270 degrees
  detection_camera?: LiveviewCamera | null;  // the camera failure detection reads; null = chamber (#3870)
  detection_camera_at_print_start?: boolean;  // keep that camera live during prints: at start, and after a minute unwatched (#3870)
  camera_light_auto: boolean;  // picked for the chamber light when camera_light_mode is 'selected' (#1655)
  plate_capacity: number | null;  // plates the plate changer holds; null = no counting (#3575)
  plate_changer_show_count: boolean;  // show the plate count on the printer card (#3575)
  plates_remaining: number | null;  // plates left before a refill / bin emptying is due (#3575)
  plate_detection_enabled: boolean;  // Check plate before print
  plate_detection_roi?: PlateDetectionROI;  // ROI for plate detection (the chamber camera's on a two-camera printer)
  plate_detection_roi_birdseye?: PlateDetectionROI | null;  // the BirdsEye camera's own area (#3870)
  wear_cost_per_hour: number | null;  // Wear cost per printing hour (#694)
  abrasive_wear_cost_per_hour: number | null;  // Wear cost per printing hour for abrasive filament, null = the normal rate (#3911)
  dispatch_priority: number | null;  // Place in the pick order of any-model jobs, lowest first (#2915)
  require_plate_clear: boolean | null;  // Own "Require plate-clear confirmation", null follows the app setting (#2860)
  wled_config: WLEDConfig | null;
  created_at: string;
  updated_at: string;
}

export interface HMSError {
  code: string;
  attr: number;  // Attribute value for constructing wiki URL
  module: number;
  // Bambu's alert level: 1 error (task stopped), 2 warning (task paused),
  // 3 notification, 0 invalid (#2728).
  severity: number;
  actions?: string[];  // List of user-facing action keys (e.g. "CHECK_FILAMENT")
  job_id?: string;  // Optional job ID for actions that require it (e.g. "CHECK_ASSISTANT")
  // Canonical hex identifier the firmware matches against — 8 chars for
  // print_error-sourced faults, 16 chars for hms[]-array-sourced faults. Send
  // this back as HmsActionBody.print_error so we don't truncate the 64-bit
  // identifier into the silent-rejection short code (#1830).
  full_code?: string;
  // The backend's catalogue sentence for this fault (#2926), from the table
  // generated out of Bambu Studio for this printer model (#2728). English only.
  // Null when Bambu publishes no text for the code. The frontend has no table of
  // its own: this field decides both the text and whether the fault counts.
  description?: string | null;
}

export interface HMSActionBody {
  print_error: string;  // HMS error code (e.g. "05000070")
  action: string;  // "HMS action to execute (e.g. 'resume_after_error')"
  job_id: string | null;  // Optional job ID for context (if applicable)
}

export interface AMSTray {
  id: number;
  tray_color: string | null;
  tray_type: string | null;
  tray_sub_brands: string | null;  // Full name like "PLA Basic", "PETG HF"
  tray_id_name: string | null;  // Bambu filament ID like "A00-Y2" (can decode to color)
  tray_info_idx: string | null;  // Filament preset ID like "GFA00" - maps to cloud setting_id
  remain: number;
  k: number | null;  // Pressure advance value (from tray or K-profile lookup)
  cali_idx: number | null;  // Calibration index for K-profile lookup
  tag_uid: string | null;  // RFID tag UID (any tag)
  tray_uuid: string | null;  // Bambu Lab spool UUID (32-char hex, only valid for Bambu Lab spools)
  nozzle_temp_min: number | null;  // Min nozzle temperature
  nozzle_temp_max: number | null;  // Max nozzle temperature
  drying_temp: number | null;      // RFID-recommended drying temp
  drying_time: number | null;      // RFID-recommended drying time (hours)
  state: number | null;            // AMS tray state: 9=empty, 10=spool present not loaded, 11=loaded
  exists?: boolean | null;         // Firmware tray_exist_bits: spool physically present (non-RFID → "?" not "Empty", #2527)
  in_hotend?: boolean | null;      // Rack AMS (AMS 3H/3P): this slot's filament is in its hotend; null elsewhere (#3737)
}

export interface AMSUnit {
  id: number;
  humidity: number | null;
  temp: number | null;
  is_ams_ht: boolean;  // True for AMS-HT (single spool), False for regular AMS (4 spools)
  tray: AMSTray[];
  serial_number: string;  // AMS unit serial number (from MQTT sn field)
  sw_ver: string;         // AMS firmware version (from get_version info.module ams/* entry)
  dry_time: number;       // Minutes remaining (0 = not drying, >0 = drying active)
  dry_countdown_stalled?: boolean; // Timer set but countdown not ticking (never started or paused)
  dry_status: number;     // 0=Off, 1=Checking, 2=Drying, 3=Cooling, 4=Stopping, 5=Error
  dry_sub_status: number; // 0=Off, 1=Heating, 2=Dehumidify
  dry_sf_reason: number[]; // Cannot-dry reasons (1=InsufficientPower, 8=NeedPluginPower)
  dry_target_temp: number | null; // Active-cycle target °C (Bambu does not echo)
  dry_filament: string | null;    // Active-cycle filament name we sent
  dry_duration_hours?: number | null; // Active-cycle length we sent; null when unknown (started at the printer, or before a restart)
  module_type: string;    // "ams", "ams_f1", "n3f", "n3s", "n10a" (H3C AMS 3H)
  ams_type?: number | null;  // Bambu Studio's AMS type (utils/trayIds AmsType), 6 = AMS 3H
  // The AMS 3H dryer: its two slots (tray ids 0-8) and that zone's humidity (%) and temperature.
  dryer_slots?: number[];
  dryer_humidity?: number | null;
  dryer_temp?: number | null;
}

// What an AMS dryer should dry at (#3892), from GET .../ams/{ams_id}/drying-plan.
// The same plan auto-drying uses; the popover only shows it.
export interface DryingPlanTray {
  slot: number;  // 0-based slot in the unit
  material: string | null;  // null for an empty slot
  filament_id: string | null;
  name: string | null;  // Bambu Studio's preset name, else the tray's own
  filament: string | null;
  source: 'studio' | 'tag' | 'material' | null;  // null: no settings, not counted
  temp: number | null;
  hours: number | null;
  fully_dryable: boolean | null;  // null when unknown
  heat_distortion_temp: number | null;
  opted_out: boolean;
  limiting: boolean;  // set the plan's temperature
  longest: boolean;  // set the plan's time
  // The printer reports the slot empty; the inventory spool assigned to it
  // (put in without feeding the filament) was planned instead.
  assigned_not_loaded: boolean;
  // A rack AMS slot the printer reports empty whose filament is fed to the
  // same hotend through its bypass inlet: planned from that external input.
  bypass: boolean;
}

export interface DryingPlan {
  printer_id: number;
  ams_id: number;
  dryer: string;  // "n3f", "n3s", "n10a", "n11a"
  printing: boolean;
  dryer_slots: number[] | null;  // null: the dryer heats the whole unit
  temp: number | null;
  hours: number | null;
  filament: string | null;
  inlet_safe_temp: number | null;
  pull_out_slots: number[];
  limiting_slots: number[];
  longest_slots: number[];
  trays: DryingPlanTray[];
}

export interface ScheduledDrying {
  id: number;
  printer_id: number;
  ams_id: number;
  temp: number;
  duration_hours: number;
  filament: string;
  rotate_tray: boolean;
  start_after: string | null;  // UTC ISO with Z suffix, like the queue routes
  status: string;
  waiting_reason: string | null;
  error_message: string | null;
  // Why a failed run failed (screen_only / unsupported / did_not_start); null on
  // rows that failed before codes existed, which show error_message instead.
  error_code?: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
}

export interface NozzleInfo {
  // Two vocabularies live in this field, by printer generation. Legacy
  // printers (X1/P1) report the nozzle MATERIAL -- "stainless_steel",
  // "hardened_steel". H2-series report a FLOW code -- "HH01" (high flow),
  // "HS01" (standard); measured on an H2D. utils/nozzleFlow reads only the
  // latter and treats anything else as "unknown", which is what makes the
  // material spelling harmless here.
  nozzle_type: string;
  nozzle_diameter: string;  // e.g., "0.4"
}

export interface NozzleRackSlot {
  id: number;
  nozzle_type: string;
  nozzle_diameter: string;
  wear: number | null;
  print_time_s?: number | null;  // H2C: seconds this nozzle has printed (#1908); null when not reported
  stat: number | null;  // Nozzle status (e.g. mounted/docked)
  max_temp: number;
  serial_number: string;
  filament_color: string;  // RGBA hex ("00000000" = no filament)
  filament_id: string;
  filament_type: string;  // Material type (e.g. "PLA", "PETG")
  addr_id?: number | null;  // H3C: home rack position 0-8 (the mounted hotend reports id 0)
  snow?: number | null;  // The slot whose filament it holds, (ams_id << 8) | slot (#3737)
}

export interface PrintOptions {
  // Core AI detectors
  spaghetti_detector: boolean;
  print_halt: boolean;
  halt_print_sensitivity: string;  // "low", "medium", "high" - spaghetti sensitivity
  first_layer_inspector: boolean;
  printing_monitor: boolean;
  buildplate_marker_detector: boolean;
  allow_skip_parts: boolean;
  // Additional AI detectors (decoded from cfg bitmask)
  nozzle_clumping_detector: boolean;
  nozzle_clumping_sensitivity: string;  // "low", "medium", "high"
  pileup_detector: boolean;
  pileup_sensitivity: string;  // "low", "medium", "high"
  airprint_detector: boolean;
  airprint_sensitivity: string;  // "low", "medium", "high"
  auto_recovery_step_loss: boolean;
  filament_tangle_detect: boolean;
}

export interface FilaSwitchState {
  installed: boolean;
  // Raw wire arrays, ordered **In-B first, then In-A** (BambuStudio's SwitchPos
  // enum). in[] values are snow-encoded (bits 8-15 = AMS id, bits 0-7 = slot,
  // -1 = empty); out[] values are the extruder each *outlet* terminates at, or
  // 0xE when unset. Neither array says which inlet is currently routed to which
  // outlet — that pairing is not reported. For per-AMS side information use
  // PrinterStatus.ams_switch_inlet instead.
  in_slots: number[];
  out_extruders: number[];
  stat: number;
  info: number;
  // Whether every AMS is bound to one of the switch's two inlets. Until it is,
  // the switch cannot route a load anywhere and the printer has to be set up
  // first ("Manual AMS Setup" on its screen).
  ready: boolean;
}

// Which AMS slot one hotend is currently fed from. ams_id/slot_id are null when
// the hotend holds nothing. Keyed by extruder id ('0' = right, '1' = left).
// tray_now cannot answer this — it is one value for the whole printer, so on a
// dual-nozzle machine it names only one of the two loaded hotends.
export interface ExtruderSlot {
  ams_id: number | null;
  slot_id: number | null;
  has_filament: boolean;
}

// Which FTS inlet an AMS is plumbed into: 'A' | 'B'.
export type FtsInlet = 'A' | 'B';

// A video device the server can see, for a USB camera (GET /printers/usb-cameras).
export interface UsbCamera {
  device: string;
  name: string;
  capabilities: string[];
  driver?: string;
  formats?: string[];
}

/** A queue job heating the printer before its upload (#3839). Times are ISO UTC. */
export interface QueuePreheat {
  queue_item_id: number;
  created_by_id?: number | null;
  job_name: string | null;
  stage: 'preheat' | 'soak';
  bed_target: number;
  /** 0 when the job wants no chamber temperature. */
  chamber_target: number;
  /** The chamber target is waited for (the printer has a sensor). */
  chamber_measured: boolean;
  started_at: string;
  wait_ends_at: string | null;
  soak_seconds: number;
  soak_ends_at: string | null;
  /** The wait ended at the limit before the targets were reached. */
  timed_out: boolean;
  bed_reached: number | null;
  chamber_reached: number | null;
}

export interface PreheatNote {
  kind: 'max_wait';
  waited_seconds: number;
  bed: number;
  bed_target: number;
  chamber: number | null;
  chamber_target: number;
}

export type AirPurifierMode = 'auto' | 'max' | 'standard' | 'silent' | 'off';

// An E1 Air Purifier attached to the printer (#4064).
export interface AirPurifierStatus {
  mode: AirPurifierMode | null;
  pm25: number | null;          // PM2.5 of the filtered exhaust, µg/m³
  fan_rpm: number | null;
  // The purifier's own filter counter: used and rated life, as it reports them
  filter_used: number | null;
  filter_life: number | null;
  filter_used_percent: number | null;
}

/** A camera that can feed a printer's live view (#3870). */
export type LiveviewCamera = 'chamber' | 'birdseye';

export interface PrinterStatus {
  id: number;
  name: string;
  connected: boolean;
  state: string | null;
  current_print: string | null;
  subtask_name: string | null;
  current_archive_id: number | null;
  current_plate_id: number | null;
  gcode_file: string | null;
  progress: number | null;
  remaining_time: number | null;
  layer_num: number | null;
  total_layers: number | null;
  temperatures: {
    bed?: number;
    bed_target?: number;
    bed_heating?: boolean;  // Actual heater state from MQTT
    nozzle?: number;
    nozzle_target?: number;
    nozzle_heating?: boolean;  // Actual heater state from MQTT
    nozzle_2?: number;  // Second nozzle for H2 series (dual nozzle)
    nozzle_2_target?: number;
    nozzle_2_heating?: boolean;  // Actual heater state from MQTT
    chamber?: number;
    chamber_target?: number;
    chamber_heating?: boolean;  // Actual heater state from MQTT
  } | null;
  cover_url: string | null;
  hms_errors: HMSError[];
  // Live updates send null when no AMS is attached; the REST status sends [].
  ams: AMSUnit[] | null;
  ams_exists: boolean;
  vt_tray: AMSTray[];  // Virtual tray / external spool(s)
  store_to_sdcard: boolean;  // Store sent files on SD card
  timelapse: boolean;  // Timelapse recording active
  ipcam: boolean;  // Live view enabled
  cameras?: LiveviewCamera[];  // live-view cameras the printer reports, chamber first; ['chamber'] for one, [] for no report yet (#3870)
  active_camera?: LiveviewCamera | null;  // the one feeding the live view now (#3870)
  wifi_signal: number | null;  // WiFi signal strength in dBm
  wired_network: boolean;  // Ethernet connection detected
  door_open: boolean;  // Enclosure door open (models with a door sensor: X1/X1C/X1E/X2D/P2S/H2*)
  // Indexed by EXTRUDER id: [0] is the right hotend, [1] the left. Measured
  // on an H2D with 0.4 left / 0.6 right. Read it through the helpers in
  // utils/amsHelpers rather than indexing it directly.
  nozzles: NozzleInfo[];
  nozzle_rack: NozzleRackSlot[];  // H2C 6-nozzle tool-changer rack
  print_options: PrintOptions | null;  // AI detection and print options
  // Calibration stage tracking
  stg_cur: number;  // Current stage number (-1 = not calibrating)
  stg_cur_name: string | null;  // Human-readable current stage name
  stg: number[];  // List of stage numbers in calibration sequence
  // Air conditioning mode (0=cooling, 1=heating)
  airduct_mode: number;
  // Print speed level (1=silent, 2=standard, 3=sport, 4=ludicrous)
  speed_level: number;
  // Chamber light on/off
  chamber_light: boolean;
  // Active extruder for dual nozzle (0=right, 1=left)
  active_extruder: number;
  // AMS mapping - which AMS is connected to which nozzle
  // Format: [ams_id_for_nozzle0, ams_id_for_nozzle1, ...] where -1 means no AMS
  ams_mapping: number[];
  // Per-AMS extruder mapping - extracted from each AMS unit's info field
  // Format: {ams_id: extruder_id} where extruder 0=right, 1=left
  // Note: JSON keys are always strings
  ams_extruder_map: Record<string, number>;
  // Filament Track Switch accessory — null when not installed. When present,
  // AMS slots aren't tied to a specific extruder; the FTS routes any slot to
  // either extruder, so per-extruder slot filtering must be skipped.
  fila_switch: FilaSwitchState | null;
  // Per-AMS FTS inlet binding, {ams_id: 'A' | 'B'}, as set on the printer's
  // "Manual AMS Setup" screen. Empty unless a switch is installed. An AMS with
  // an entry here reaches BOTH nozzles through the switch, which is why it has
  // no ams_extruder_map entry and must not be badged left or right.
  ams_switch_inlet: Record<string, FtsInlet>;
  // Which AMS slot each hotend is fed from, keyed by extruder id as a string.
  // Empty on printers that don't report it (everything but the H2/X2 series).
  extruder_slots: Record<string, ExtruderSlot>;
  // Currently loaded tray (global tray ID, 255 = no filament loaded, 254 = external spool)
  tray_now: number;
  // The trays this print has drawn from, in order: [global tray ID, layer of the
  // switch]. A tray outside the job's AMS mapping is a backup spool the printer
  // switched to (AMS Filament Backup). Reset at the start of each print.
  tray_change_log?: [number, number][];
  // Runout / filament-replacement guidance (#2587). Populated only while PAUSED.
  // Global tray IDs (ams_id*4+slot, 28-36 = H3C AMS 3H, 128-135 = AMS-HT, 254 = external; utils/trayIds), matching
  // the same numbering as tray_now so the AMS graphic can highlight them.
  //   expected_tray = the slot the firmware now expects filament in (null = idle,
  //                   not paused, or unresolvable → "check the printer").
  //   previous_tray = the slot that ran out (null = unknown).
  expected_tray: number | null;
  previous_tray: number | null;
  // AMS status for filament change tracking (0=idle, 1=filament_change, 2=rfid_identifying, 3=assist, 4=calibration)
  ams_status_main: number;
  // AMS sub-status for filament change step (when main=1): 4=retraction, 6=load verification, 7=purge
  ams_status_sub: number;
  // mc_print_sub_stage - filament change step indicator used by OrcaSlicer/BambuStudio
  mc_print_sub_stage: number;
  // Timestamp of last AMS data update (for RFID refresh detection)
  last_ams_update: number;
  // Number of printable objects in current print (for skip objects feature)
  printable_objects_count: number;
  // The next pause the slicer put into the running print (#2984). minutes is
  // null while the printer reports no time left yet.
  next_pause?: { layer: number; minutes: number | null } | null;
  // Fan speeds (0-100 percentage, null if not available for this model)
  cooling_fan_speed: number | null;  // Part cooling fan
  big_fan1_speed: number | null;     // Auxiliary fan
  big_fan2_speed: number | null;     // Chamber/exhaust fan
  heatbreak_fan_speed: number | null; // Hotend heatbreak fan
  // Left auxiliary part cooling fan (optional P2S/X2D accessory, M106 P10).
  // null = not installed / not reported by this model.
  left_aux_fan_speed: number | null;
  // Chamber exhaust fan present (P2S/X2D External Exhaust Fan kit, airduct part 3).
  exhaust_fan_present: boolean;
  // E1 Air Purifier attached to the printer; null/absent when there is none (#4064).
  air_purifier?: AirPurifierStatus | null;
  firmware_version: string | null;   // Firmware version from MQTT
  // Developer LAN mode: true = enabled, false = disabled, null = unknown
  developer_mode: boolean | null;
  // AMS Filament Backup ("auto-switch" to a backup spool when one runs out).
  // true = ON, false = OFF, null = unknown / unsupported (A1 family).
  ams_filament_backup: boolean | null;
  // Queue: printer is awaiting user ack that the build plate was cleared after a
  // finished/failed print. Persisted across restarts (#961).
  awaiting_plate_clear: boolean;
  // A queue job heating this printer before it is sent (#3839).
  queue_preheat?: QueuePreheat | null;
  // AMS drying support
  supports_drying: boolean;
  // The AMS can dry, but only from the printer's own screen (P1 series, #2533).
  drying_screen_only?: boolean;
  // Active chamber heater (responds to M141). True only for H2C/H2D/H2DPro/H2S/X2D.
  supports_chamber_heater?: boolean;
  // BIQU Panda Breath bound to this printer (#1466), null without one.
  panda_breath?: PandaBreathState | null;
}

export type PandaBreathMode = 'auto mode' | 'power on' | 'filament drying';

export interface PandaBreathState {
  device_id: string;
  online: boolean | null;
  chamber_temp: number | null;
  target_temp: number | null;
  work_on: boolean | null;
  mode: string | null;
  filament_drying_mode: string | null;
  drying_running: boolean | null;
  drying_remaining_min: number | null;
}

export interface PandaBreathCommand {
  work_on?: boolean;
  mode?: PandaBreathMode;
  target_temp?: number;
}

export interface PandaBreathStatus {
  enabled: boolean;
  connected: boolean;
  devices: (PandaBreathState & { bound: boolean; printer_id: number | null; printer_name: string | null })[];
}

export interface PrinterCreate {
  name: string;
  serial_number: string;
  ip_address: string;
  access_code: string;
  model?: string;
  location?: string | null;
  auto_archive?: boolean;
  // Maintenance Mode flag (#1476). Backend already gates MQTT, queue dispatch,
  // scheduler, metrics and the print picker on this; toggling via PATCH
  // /printers/{id} disconnects or reconnects MQTT accordingly.
  is_active?: boolean;
  external_camera_url?: string | null;
  external_camera_type?: string | null;
  external_camera_enabled?: boolean;
  external_camera_snapshot_url?: string | null;
  camera_rotation?: number;
  detection_camera?: LiveviewCamera | null;
  detection_camera_at_print_start?: boolean;
  camera_light_auto?: boolean;
  plate_capacity?: number | null;
  plates_remaining?: number | null;
  plate_changer_show_count?: boolean;
  plate_detection_enabled?: boolean;
  plate_detection_roi?: PlateDetectionROI;
  plate_detection_roi_birdseye?: PlateDetectionROI | null;  // #3870, null clears it
  wear_cost_per_hour?: number | null;
  abrasive_wear_cost_per_hour?: number | null;
  dispatch_priority?: number | null;
  require_plate_clear?: boolean | null;
  maintenance_reason?: string | null;  // #3800, cleared by the server when is_active is true
  wled_config?: WLEDConfig | null;
}

// Plate Detection
export interface PlateDetectionROI {
  x: number;  // X start % (0.0-1.0)
  y: number;  // Y start % (0.0-1.0)
  w: number;  // Width % (0.0-1.0)
  h: number;  // Height % (0.0-1.0)
}

export interface PlateDetectionResult {
  is_empty: boolean;
  confidence: number;
  difference_percent: number;
  message: string;
  has_debug_image: boolean;
  debug_image_url?: string;
  needs_calibration: boolean;
  light_warning?: boolean;
  reference_count?: number;
  max_references?: number;
  roi?: PlateDetectionROI;
  camera?: LiveviewCamera | null;  // whose references and area the check used; null for one camera (#3870)
}

export interface PlateDetectionStatus {
  available: boolean;
  calibrated: boolean;
  reference_count: number;
  max_references: number;
  message: string;
  camera?: LiveviewCamera | null;  // the camera the plate check uses; null for one camera (#3870)
}

export interface CalibrationResult {
  success: boolean;
  message: string;
  camera?: LiveviewCamera | null;  // the camera the reference was taken from (#3870)
}

export interface PlateReference {
  index: number;
  label: string;
  timestamp: string;
  has_image: boolean;
  thumbnail_url: string;
  camera?: LiveviewCamera | null;  // untagged = chamber (#3870)
}

// Archive types
export interface ArchiveDuplicate {
  id: number;
  print_name: string | null;
  created_at: string;
  match_type: 'exact' | 'similar';  // 'exact' = hash match, 'similar' = name match
}

export interface ArchivePrinterMediaFile {
  name: string;
  path: string;
  size: number;
  mtime: string | null;
  kind: 'timelapse' | 'ipcam';
}

export interface ArchivePrinterMedia {
  archive_id: number;
  printer_id: number | null;
  local_timelapse: { name: string; size: number } | null;
  remote_files: ArchivePrinterMediaFile[];
  warnings: Array<'printer_missing' | 'timelapse_unavailable' | 'ipcam_unavailable' | 'printer_files_forbidden'>;
}

/** A timelapse editor re-encode, run in the background. */
export interface TimelapseJob {
  status: 'running' | 'completed' | 'failed' | 'cancelled';
  /** Share done, 0 to 1; null before ffmpeg's first report. */
  progress: number | null;
  output_path: string | null;
  message: string | null;
  error: string | null;
}

/** How a post-print outcome verdict reached the archive (#1898). */
export type VerdictSource = 'dialog' | 'link' | 'plate_clear' | 'printer_card' | 'api' | 'reaction';

export interface Archive {
  id: number;
  // The file clears its own plate; reprints start with this setting (#3576)
  clears_plate: boolean;
  // Prints from the external spool only, never from an AMS (#4128)
  external_spool_only: boolean;
  printer_id: number | null;
  project_id: number | null;
  project_name: string | null;
  filename: string;
  file_path: string;
  file_size: number;
  content_hash: string | null;
  thumbnail_path: string | null;
  timelapse_path: string | null;
  source_3mf_path: string | null;
  f3d_path: string | null;
  duplicates: ArchiveDuplicate[] | null;
  duplicate_count: number;
  duplicate_sequence: number;  // 0 = original, 1+ = nth duplicate
  original_archive_id: number | null;  // ID of the first/original archive
  object_count: number | null;
  print_name: string | null;
  plate_id: number | null;  // Selected plate of a multi-plate 3MF (#2603)
  print_time_seconds: number | null;
  actual_time_seconds: number | null;  // Computed from started_at/completed_at
  time_accuracy: number | null;  // Percentage: 100 = perfect, >100 = faster than estimated
  time_estimate_seconds?: number | null;  // The latest print's plate estimate, what time_accuracy compares with
  filament_used_grams: number | null;
  filament_type: string | null;
  filament_color: string | null;
  layer_height: number | null;
  total_layers: number | null;
  nozzle_diameter: number | null;
  bed_temperature: number | null;
  bed_type: string | null;  // Build plate type from 3MF (e.g. "Cool Plate", "Textured PEI Plate")
  nozzle_temperature: number | null;
  sliced_for_model: string | null;  // Printer model this file was sliced for
  status: string;
  started_at: string | null;
  completed_at: string | null;
  extra_data: Record<string, unknown> | null;
  makerworld_url: string | null;
  designer: string | null;
  external_url: string | null;
  is_favorite: boolean;
  tags: string | null;
  notes: string | null;
  cost: number | null;
  photos: string[] | null;
  failure_reason: string | null;
  // Post-print outcome confirmation (#1898)
  user_verdict: 'good' | 'reject' | null;
  // How the verdict arrived; 'reaction' is written by the Telegram reaction
  // handler (#3046) and is labelled here so it reads correctly once that lands.
  user_verdict_source: VerdictSource | null;
  user_verdict_at: string | null;
  confirm_requested: boolean;
  // The run whose outcome this shows, when it shows one run of the archive
  // (a plate printed on its own) rather than its latest (#1898).
  run_id?: number | null;
  // The latest print of the archive (among those the caller may see), whose
  // figures the per-print fields show (archive redesign).
  latest_run_id?: number | null;
  // How many videos its prints have; timelapse_path is the latest print's only.
  timelapse_count?: number;
  quantity: number;
  energy_kwh: number | null;
  energy_cost: number | null;
  wear_cost: number | null;  // Printer wear (#694)
  created_at: string;
  // User tracking (Issue #206)
  created_by_id: number | null;
  created_by_username: string | null;
  // Per-archive run aggregates from PrintLogEntry (#1378)
  run_count: number;
  last_run_at: string | null;
  total_filament_actual_grams: number | null;
  successful_run_count: number;
  failed_run_count: number;
  // What all its runs cost, summed as Statistics does (#3609); null where no
  // run has the figure. The archive's own cost and energy stay the file's and
  // the first run's.
  total_cost?: number | null;
  total_energy_kwh?: number | null;
  total_energy_cost?: number | null;
  total_wear_cost?: number | null;
}

export interface ArchiveSlim {
  printer_id: number | null;
  print_name: string | null;
  print_time_seconds: number | null;
  actual_time_seconds: number | null;
  filament_used_grams: number | null;
  filament_type: string | null;
  filament_color: string | null;
  status: string;
  started_at: string | null;
  completed_at: string | null;
  cost: number | null;
  energy_kwh: number | null;
  energy_cost: number | null;
  wear_cost: number | null;  // Printer wear (#694)
  quantity: number;
  created_at: string;
}

export interface PrintLogEntry {
  id: number;
  archive_id: number | null;
  queue_item_id?: number | null;
  print_name: string | null;
  plate_id?: number | null;
  printer_name: string | null;
  printer_id: number | null;
  status: string;
  started_at: string | null;
  completed_at: string | null;
  duration_seconds: number | null;
  filament_type: string | null;
  filament_color: string | null;
  filament_used_grams: number | null;
  cost: number | null;
  energy_kwh: number | null;
  energy_cost: number | null;
  wear_cost: number | null;  // Printer wear (#694)
  failure_reason: string | null;
  user_verdict?: 'good' | 'reject' | null;
  user_verdict_source?: string | null;
  confirm_requested?: boolean | null;
  duration_unmeasured?: boolean | null;
  quantity?: number | null;
  // This print's own (archive redesign): note, finish photos, video.
  notes?: string | null;
  photos?: string[] | null;
  timelapse_path?: string | null;
  // The slicer's estimate for the plate it printed; in an archive's runs list.
  estimate_seconds?: number | null;
  estimate_grams?: number | null;
  thumbnail_path: string | null;
  created_by_id: number | null;
  created_by_username: string | null;
  created_at: string;
}

export interface PrintLogResponse {
  items: PrintLogEntry[];
  total: number;
  // The print log only: archives of its prints that were deleted.
  deleted_archive_ids?: number[];
}

export interface ArchiveStats {
  total_prints: number;
  successful_prints: number;
  failed_prints: number;
  cancelled_prints: number;
  total_print_time_hours: number;
  total_filament_grams: number;
  total_cost: number;
  prints_by_filament_type: Record<string, number>;
  prints_by_printer: Record<string, number>;
  // Name each printer id was last recorded under in the print log, so history
  // belonging to a deleted printer keeps its label.
  printer_names?: Record<string, string>;
  average_time_accuracy: number | null;
  time_accuracy_by_printer: Record<string, number> | null;
  total_energy_kwh: number;
  total_energy_cost: number;
  total_wear_cost: number;  // Printer wear (#694)
  // True when a date-filtered total-consumption query is running on incomplete
  // snapshot history (e.g. right after upgrade, before hourly snapshots have
  // a baseline). UI should explain why the number may undercount.
  energy_data_warming_up?: boolean;
}

export interface TagInfo {
  name: string;
  count: number;
}

export interface FailureAnalysis {
  period_days: number;
  total_prints: number;
  failed_prints: number;
  failure_rate: number;
  // Quality dimension (#1898): completed prints the user rejected. Optional
  // so a frontend build against an older backend degrades gracefully.
  rejected_prints?: number;
  yield_rate?: number;
  rejects_by_reason?: Record<string, number>;
  failures_by_reason: Record<string, number>;
  failures_by_filament: Record<string, number>;
  failures_by_printer: Record<string, number>;
  failures_by_hour: Record<number, number>;
  recent_failures: Array<{
    id: number;
    print_name: string;
    failure_reason: string | null;
    filament_type: string | null;
    printer_id: number | null;
    created_at: string | null;
  }>;
  trend: Array<{
    week_start: string;
    total_prints: number;
    failed_prints: number;
    failure_rate: number;
  }>;
}

/**
 * Send the browser's zone with calendar dates: the server reads a date as a
 * day in it, else in its own TZ, which shifted every day for a browser away
 * from the server (DB-C12). Only when a date is set.
 */
function addDayZone(params: URLSearchParams): void {
  if (!params.has('date_from') && !params.has('date_to')) return;
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (zone) params.set('tz', zone);
  } catch {
    // No Intl zone: the server's TZ applies.
  }
}

export interface BulkUploadResult {
  uploaded: number;
  failed: number;
  /** `index` is the file's position in the request. */
  results: Array<{ index: number; filename: string; id: number; status: string }>;
  errors: Array<{ index: number; filename: string; error: string }>;
}

// Archive Comparison types
export interface ComparisonArchiveInfo {
  id: number;
  print_name: string;
  status: string;
  created_at: string | null;
  printer_id: number | null;
  project_name: string | null;
}

export interface ComparisonField {
  field: string;
  label: string;
  unit: string | null;
  values: (string | number | null)[];
  raw_values: (string | number | null)[];
  has_difference: boolean;
}

export interface SuccessCorrelationInsight {
  field: string;
  label: string;
  insight: string;
  success_avg?: number;
  failed_avg?: number;
  success_values?: string[];
  failed_values?: string[];
}

export interface SuccessCorrelation {
  has_both_outcomes: boolean;
  message?: string;
  successful_count?: number;
  failed_count?: number;
  insights?: SuccessCorrelationInsight[];
}

export interface ArchiveComparison {
  archives: ComparisonArchiveInfo[];
  comparison: ComparisonField[];
  differences: ComparisonField[];
  success_correlation: SuccessCorrelation;
}

// Project types
export interface ProjectStats {
  total_archives: number;
  total_items: number;  // Sum of quantities (total items printed)
  completed_prints: number;  // Sum of quantities for completed prints (parts)
  failed_prints: number;
  queued_prints: number;
  in_progress_prints: number;
  total_print_time_hours: number;
  total_filament_grams: number;
  progress_percent: number | null;  // Plates progress (total_archives / target_count)
  parts_progress_percent: number | null;  // Parts progress (completed_prints / target_parts_count)
  estimated_cost: number;
  total_energy_kwh: number;
  total_energy_cost: number;
  total_wear_cost: number;  // Printer wear (#694)
  remaining_prints: number | null;  // Remaining plates
  remaining_parts: number | null;  // Remaining parts
  bom_total_items: number;
  bom_completed_items: number;
  bom_cost: number;
}

// A sub-project as listed on its parent's page. The figures cover the child's
// own subtree, so the listed rows add up to the parent's roll-up minus the
// parent's own prints (#1264).
export interface ProjectChildPreview {
  id: number;
  name: string;
  color: string | null;
  status: string;
  progress_percent: number | null;
  descendant_count: number;
  total_archives: number;
  completed_prints: number;
  total_print_time_hours: number;
  total_filament_grams: number;
  total_cost: number;  // Filament + energy + BOM, matching the parent's cost card
}

export interface Project {
  id: number;
  name: string;
  description: string | null;
  color: string | null;
  status: string;  // active, completed, archived
  target_count: number | null;  // Target number of plates/print jobs
  target_parts_count: number | null;  // Target number of parts/objects
  target_sets: number | null;  // Copies-per-file target (#1897)
  notes: string | null;
  attachments: ProjectAttachment[] | null;
  tags: string | null;
  due_date: string | null;
  priority: string;  // low, normal, high, urgent
  budget: number | null;
  is_template: boolean;
  template_source_id: number | null;
  parent_id: number | null;
  parent_name: string | null;
  children: ProjectChildPreview[];
  descendant_count: number;  // Sub-projects at any depth beneath this one (#1264)
  created_at: string;
  updated_at: string;
  stats?: ProjectStats;
  // This project's numbers combined with every sub-project's. Null when there
  // are none, since it would only repeat `stats` (#1264).
  rollup_stats?: ProjectStats | null;
  url: string | null;  // External link rendered next to project name on the card (#1155)
  cover_image_filename: string | null;  // Filename within project attachments dir (#1155)
}

export interface ProjectAttachment {
  filename: string;
  original_name: string;
  size: number;
  uploaded_at: string;
}

// Print status of one library file inside a project (#1897). The counters
// after completed_count are optional: an older backend sends only that one.
export interface ProjectFileProgress {
  file_id: number;
  completed_count: number; // completed runs, rejected ones excluded
  queued_count?: number; // pending queue items
  printing_count?: number; // queue items printing now
  failed_count?: number; // failed / aborted / cancelled / stopped runs
  rejected_count?: number; // completed runs the user rejected
}

export interface ArchivePreview {
  id: number;
  print_name: string | null;
  thumbnail_path: string | null;
  status: string;
  filament_type: string | null;
  filament_color: string | null;
}

export interface ProjectListItem {
  id: number;
  name: string;
  description: string | null;
  color: string | null;
  status: string;
  target_count: number | null;  // Target number of plates/print jobs
  target_parts_count: number | null;  // Target number of parts/objects
  target_sets: number | null;  // #1897 — the shared edit dialog seeds itself from this
  budget: number | null;
  tags: string | null;  // #2536 — the shared edit dialog seeds itself from this
  due_date: string | null;  // #2536
  priority: string;  // #2536
  created_at: string;
  archive_count: number;  // Number of print jobs (plates)
  total_items: number;  // Sum of quantities (total items printed, including failed)
  completed_count: number;  // Sum of quantities for completed prints only (parts)
  failed_count: number;  // Sum of quantities for failed prints
  queue_count: number;
  progress_percent: number | null;  // Plates progress
  parent_id: number | null;  // #1264 — set when this is a sub-project
  child_count: number;  // #1264 — direct sub-projects only
  archives: ArchivePreview[];
  url: string | null;  // #1155
  cover_image_filename: string | null;  // #1155
}

export interface ProjectCreate {
  name: string;
  description?: string;
  color?: string;
  target_count?: number;
  target_parts_count?: number;
  target_sets?: number;
  notes?: string;
  tags?: string;
  due_date?: string;
  priority?: string;
  budget?: number | null;
  parent_id?: number;
  url?: string | null;  // #1155
}

export interface ProjectUpdate {
  name?: string;
  description?: string;
  color?: string;
  status?: string;
  target_count?: number;
  target_parts_count?: number;
  target_sets?: number | null;  // #1897 — explicit null clears the copies-per-file target
  notes?: string;
  tags?: string | null;  // #2536 — explicit null clears the tags
  due_date?: string | null;  // #2536 — explicit null clears the due date
  priority?: string;
  budget?: number | null;
  parent_id?: number;
  url?: string | null;  // #1155 — explicit null clears the URL
}

// BOM Types - Tracks sourced/purchased parts (hardware, electronics, etc.)
export interface BOMItem {
  id: number;
  project_id: number;
  name: string;
  quantity_needed: number;
  quantity_acquired: number;
  unit_price: number | null;
  sourcing_url: string | null;
  archive_id: number | null;
  archive_name: string | null;
  stl_filename: string | null;
  remarks: string | null;
  sort_order: number;
  is_complete: boolean;
  created_at: string;
  updated_at: string;
}

export interface BOMItemCreate {
  name: string;
  quantity_needed?: number;
  unit_price?: number;
  sourcing_url?: string;
  archive_id?: number;
  stl_filename?: string;
  remarks?: string;
}

export interface BOMItemUpdate {
  name?: string;
  quantity_needed?: number;
  quantity_acquired?: number;
  unit_price?: number;
  sourcing_url?: string;
  archive_id?: number;
  stl_filename?: string;
  remarks?: string;
}

// Project Export/Import Types
export interface BOMItemExport {
  name: string;
  quantity_needed: number;
  quantity_acquired: number;
  unit_price: number | null;
  sourcing_url: string | null;
  stl_filename: string | null;
  remarks: string | null;
}

export interface LinkedFolderExport {
  name: string;
}

export interface ProjectExport {
  name: string;
  description: string | null;
  color: string | null;
  status: string;
  target_count: number | null;
  target_parts_count: number | null;
  target_sets: number | null;  // #1897
  notes: string | null;
  tags: string | null;
  due_date: string | null;
  priority: string;
  budget: number | null;
  bom_items: BOMItemExport[];
  linked_folders: LinkedFolderExport[];
}

export interface ProjectImport {
  name: string;
  description?: string;
  color?: string;
  status?: string;
  target_count?: number;
  target_parts_count?: number;
  target_sets?: number;  // #1897
  notes?: string;
  tags?: string;
  due_date?: string;
  priority?: string;
  budget?: number | null;
  bom_items?: BOMItemExport[];
  linked_folders?: LinkedFolderExport[];
}

// Timeline Types
export interface TimelineEvent {
  event_type: string;
  timestamp: string;
  title: string;
  description: string | null;
  metadata: Record<string, unknown> | null;
}

// API Key types
export interface APIKey {
  id: number;
  name: string;
  key_prefix: string;
  user_id: number | null;  // Owner; null on legacy keys created before per-user ownership (#1182)
  can_queue: boolean;
  can_control_printer: boolean;
  can_read_status: boolean;
  can_manage_library: boolean;
  can_manage_inventory: boolean;
  can_manage_maintenance: boolean;
  can_manage_archives: boolean;
  can_manage_projects: boolean;
  can_access_cloud: boolean;
  can_update_energy_cost: boolean;
  can_send_notifications: boolean;
  printer_ids: number[] | null;
  enabled: boolean;
  last_used: string | null;
  created_at: string;
  expires_at: string | null;
}

export interface APIKeyCreate {
  name: string;
  can_queue?: boolean;
  can_control_printer?: boolean;
  can_read_status?: boolean;
  can_manage_library?: boolean;
  can_manage_inventory?: boolean;
  can_manage_maintenance?: boolean;
  can_manage_archives?: boolean;
  can_manage_projects?: boolean;
  can_access_cloud?: boolean;
  can_update_energy_cost?: boolean;
  can_send_notifications?: boolean;
  printer_ids?: number[] | null;
  expires_at?: string | null;
}

export interface APIKeyCreateResponse extends APIKey {
  key: string;  // Full key, only shown on creation
}

/**
 * Tri-state calibration option (BambuStudio parity): "off" never runs it,
 * "on" forces it every print, "auto" lets the printer skip it if it was done
 * recently. Used by bed_levelling, flow_cali, and nozzle_offset_cali.
 */
export type CalibrationMode = 'off' | 'on' | 'auto';

// Settings types
export type ModelDispatchOrder = 'fewest_hours' | 'most_hours' | 'least_recently_used' | 'priority';

export interface AppSettings {
  auto_archive: boolean;
  save_thumbnails: boolean;
  capture_finish_photo: boolean;
  finish_photo_restore_plate: boolean;
  delete_timelapse_from_printer?: boolean;
  default_filament_cost: number;
  currency: string;
  energy_cost_per_kwh: number;
  energy_tracking_mode: 'print' | 'total';
  // Where the electricity price comes from (#1251). With 'homeassistant',
  // energy_cost_per_kwh holds the sensor's last reading and is read-only.
  energy_price_source: 'fixed' | 'homeassistant';
  energy_price_ha_entity: string;
  check_updates: boolean;
  check_printer_firmware: boolean;
  include_beta_updates: boolean;
  // Announcements from the Bambuddy maintainers (a signed file on GitHub).
  announcements_enabled?: boolean;
  announcements_all_users?: boolean;
  // #1589: false hides the local username/password form on the login page;
  // BAMBUDDY_LOCAL_LOGIN=true on the server flips the reported value back to
  // true so the env-var recovery path is visible to the SPA.
  local_login_enabled: boolean;
  language: string;
  notification_language: string;
  // AMS threshold settings
  ams_humidity_good: number;  // <= this is green
  ams_humidity_fair: number;  // <= this is orange, > is red
  ams_temp_good: number;      // <= this is green/blue
  ams_temp_fair: number;      // <= this is orange, > is red
  // Separate from the display band (#2905). null = unset, which the backend
  // resolves to ams_temp_fair so existing installs are unaffected.
  ams_temp_alarm: number | null;
  ams_history_retention_days: number;  // days to keep AMS sensor history
  printer_sensor_history_retention_days?: number;  // days to keep printer heater history
  // Queue auto-drying settings
  queue_drying_enabled: boolean;  // Auto-dry AMS between queued prints
  queue_drying_block: boolean;  // Block queue until drying completes
  ambient_drying_enabled: boolean;  // Auto-dry idle printers based on humidity regardless of queue
  ambient_drying_sustained_minutes: number;  // Minutes humidity must stay above threshold before ambient auto-dry starts (0 = instant)
  print_drying_enabled: boolean;  // Continue drying while a print is running on capable hardware
  drying_presets: string;  // JSON blob of drying presets per filament type
  ams_humidity_thresholds: string;  // JSON blob of per-filament humidity thresholds (#1605)
  gcode_snippets: string;  // JSON: per-model G-code injection snippets
  // Scheduled local backup
  local_backup_enabled: boolean;
  local_backup_schedule: string;
  local_backup_time: string;
  local_backup_retention: number;
  local_backup_path: string;
  // Print modal settings
  per_printer_mapping_expanded: boolean;  // Whether custom mapping is expanded by default in print modal
  // Date/time format settings
  date_format: 'system' | 'us' | 'eu' | 'iso';
  time_format: 'system' | '12h' | '24h';
  number_format?: 'system' | 'dot' | 'comma' | 'space';  // #4189
  // Filament tracking
  disable_filament_warnings: boolean;  // Disable filament warnings (print insufficiency and assignment mismatch)
  prefer_lowest_filament: boolean;  // When multiple spools match, prefer lowest remaining filament
  spoolman_enabled: boolean;  // True when the user has switched filament tracking to Spoolman; backend includes this in the /settings/ response even though earlier consumers read it from the dedicated /settings/spoolman endpoint as a string
  auto_add_unknown_rfid: boolean;  // When false, the backend skips auto-creating inventory spools for unknown RFID tags and instead broadcasts an unknown_tag event for the confirmation modal
  spoolman_url: string;
  // Default printer
  default_printer_id: number | null;
  pipeline_max_copies: number;
  // Dark mode theme settings
  dark_style: 'classic' | 'glow' | 'vibrant';
  dark_background: 'neutral' | 'warm' | 'cool' | 'oled' | 'slate' | 'forest';
  dark_accent: 'green' | 'teal' | 'blue' | 'orange' | 'purple' | 'red';
  // Light mode theme settings
  light_style: 'classic' | 'glow' | 'vibrant';
  light_background: 'neutral' | 'warm' | 'cool';
  light_accent: 'green' | 'teal' | 'blue' | 'orange' | 'purple' | 'red';
  // FTP retry settings
  ftp_retry_enabled: boolean;
  ftp_retry_count: number;
  ftp_retry_delay: number;
  ftp_timeout: number;
  // MQTT relay settings
  mqtt_enabled: boolean;
  mqtt_broker: string;
  mqtt_port: number;
  mqtt_username: string;
  mqtt_password: string;
  mqtt_topic_prefix: string;
  mqtt_use_tls: boolean;
  // Home Assistant MQTT discovery for the relay (#3724)
  mqtt_ha_discovery_enabled: boolean;
  mqtt_ha_discovery_prefix: string;
  // BIQU Panda Breath heaters on the same broker (#1466)
  panda_breath_enabled: boolean;
  // External URL for notifications
  external_url: string;
  // Directory holding docker-compose.yml, shown in the update instructions (#2664)
  docker_compose_dir: string;
  // Home Assistant integration
  ha_enabled: boolean;
  ha_url: string;
  ha_token: string;
  ha_url_from_env: boolean;
  ha_token_from_env: boolean;
  ha_env_managed: boolean;
  // File Manager / Library settings
  library_disk_warning_gb: number;
  // Camera view settings
  camera_view_mode: 'window' | 'embedded';
  // Chamber light while the camera is in use (#1655)
  camera_light_mode: 'off' | 'all' | 'selected';
  camera_light_delay: number;  // seconds a snapshot waits after the light came on
  // Preferred slicer (server-side API / sidecar)
  preferred_slicer: 'bambu_studio' | 'orcaslicer';
  // Desktop "Open in Slicer" override (#1329). Null inherits from
  // preferred_slicer so existing installs behave identically.
  open_in_slicer: 'bambu_studio' | 'orcaslicer' | null;
  // Where slicing runs, independent of which slicer binary the sidecar drives.
  // Only 'sidecar' is implemented today; see lib/sliceEngines.ts.
  slice_engine: 'sidecar' | 'browser';
  // Use the slicer-API sidecar for slicing (in-app modal) vs desktop URI scheme
  use_slicer_api: boolean;
  // Per-install sidecar URLs. Empty string falls back to the env defaults.
  orcaslicer_api_url: string;
  bambu_studio_api_url: string;
  // Minutes of silence from the sidecar before a slice is abandoned. Bounds
  // stalls, not total slicing time — a model that keeps reporting progress
  // runs to completion however long it takes.
  slicer_stall_timeout_minutes: number;
  // Prometheus metrics
  prometheus_enabled: boolean;
  prometheus_token: string;
  // MCP endpoint at /mcp for AI assistants (#3818)
  mcp_enabled: boolean;
  // Bed cooled threshold
  bed_cooled_threshold: number;
  // Minutes before a slicer pause to send the pause heads-up (#2984)
  pause_warning_minutes: number;
  // Inventory low stock threshold
  low_stock_threshold: number;
  // Session policy (#1706) — admin-set ceiling, hours, [1, 720]
  session_max_hours: number;
  // User email notifications toggle
  user_notifications_enabled: boolean;
  // Admin-only: fill {submitted_by_email} in print notifications
  notification_submitter_email_enabled: boolean;
  // Default print options
  default_bed_levelling: CalibrationMode;
  default_flow_cali: CalibrationMode;
  default_vibration_cali: boolean;
  default_layer_inspect: boolean;
  default_timelapse: boolean;
  default_nozzle_offset_cali: CalibrationMode;
  // Default for the per-job "ask for outcome afterwards" toggle (#1898)
  default_confirm_outcome: boolean;
  // Also ask for prints Bambuddy archived but did not dispatch (#1898)
  confirm_outcome_external_prints: boolean;
  // Count unanswered outcome prompts as "good" when the plate is released (#1898)
  confirm_default_good_on_plate_clear: boolean;
  // Staggered batch start defaults
  stagger_group_size: number;
  stagger_interval_minutes: number;
  // Finance budget reset window
  billing_enabled: boolean;
  printer_kill_switch_enabled: boolean;
  // Charging policy (#3581): what a print's wallet charge is made of
  billing_completed_energy: boolean;
  billing_completed_wear: boolean;
  billing_failed_filament: 'proportional' | 'full' | 'none';
  billing_failed_energy: boolean;
  billing_failed_wear: boolean;
  finance_budget_reset_day: number;
  finance_budget_reset_timezone: string;
  // Plate-clear confirmation
  require_plate_clear: boolean;
  // Switch on a printer waiting for plate confirmation for its own queue (#3345)
  queue_wake_awaiting_plate_clear: boolean;
  // Shortest job first scheduling
  queue_shortest_first: boolean;
  // Offer the built-in inventory's colours in the print dialog's filament override (#3590).
  filament_override_inventory: boolean;
  // Which printer an any-model job takes when several can run it (#2915).
  model_dispatch_order: ModelDispatchOrder;
  // How many printers the queue may upload to at once (#2555). 1 restores the
  // old strictly-serial behaviour, where every printer waited out every other
  // printer's transfer.
  queue_max_concurrent_uploads: number;
  // Skip jobs whose filament is not loaded instead of holding them (#3587);
  // after queue_max_wait_hours (null = no limit) a skipped job gets priority.
  queue_loaded_filament_first: boolean;
  queue_max_wait_hours: number | null;
  // Read the AMS spools loaded during a print before a queued job starts (#3131).
  queue_reread_unidentified_spools: boolean;
  // Preheat / heat-soak before queued prints (#1468). Master toggle is the
  // default for new queue items; per-item PrintQueueItem.preheat_override can
  // flip the decision per print. Chamber target derives from the loaded AMS
  // filament types via preheat_filament_targets (JSON map of type → °C, max
  // across loaded slots); the per-item override field bypasses derivation.
  preheat_enabled: boolean;
  preheat_filament_targets: string;
  preheat_max_wait_seconds: number;
  preheat_soak_seconds: number;
  queue_keep_bed_warm: boolean;
  queue_keep_warm_bed_temp: number;
  queue_keep_warm_max_minutes: number;
  // User-configurable presets for the printer-card popovers (JSON arrays of 3 ints).
  // Empty string = use built-in defaults.
  nozzle_temp_presets: string;
  bed_temp_presets: string;
  chamber_temp_presets: string;
  fan_speed_presets: string;
  // Default sidebar order (admin-set for all users)
  default_sidebar_order: string;
  // LDAP authentication
  ldap_enabled: boolean;
  ldap_server_url: string;
  ldap_bind_dn: string;
  ldap_bind_password: string;
  ldap_search_base: string;
  ldap_user_filter: string;
  ldap_security: string;
  ldap_group_mapping: string;
  ldap_auto_provision: boolean;
  ldap_default_group: string;
  obico_enabled: boolean;
  obico_ml_url: string;
  bambuddy_internal_url: string;
  obico_ml_token: string;
  obico_sensitivity: 'low' | 'medium' | 'high';
  obico_action: 'notify' | 'pause' | 'pause_and_off';
  obico_poll_interval: number;
  obico_enabled_printers: string;
  octoeverywhere_enabled: boolean;
  octoeverywhere_api_key: string;
  octoeverywhere_api_key_configured: boolean;
  octoeverywhere_confidence: OctoEverywhereConfidence;
  octoeverywhere_action: 'notify' | 'pause' | 'pause_and_off';
  octoeverywhere_enabled_printers: string;
  octoeverywhere_poll_interval: number;
  // Inventory forecasting global lead time
  forecast_global_lead_time_days: number;
  location_sensor_poll_interval: number;
  // JSON map of sensor category → {alertAbove, alertBelow, notifyOnAlert},
  // seeding new storage-location sensor bindings. Empty = built-in defaults.
  // Server-backed so two admins seed the same alert rules and a restore
  // brings them back; see utils/locationSensorDefaults.ts.
  location_sensor_alert_defaults: string;
  // Markdown on the Connect slicer page, above the user's virtual printers (#3602).
  virtual_printer_connect_instructions: string;
  // Direct label printing (#3612). Optional: older payloads lack them.
  label_printer_type?: LabelPrinterType;
  label_printer_host?: string;
  label_printer_model?: LabelPrinterModel;
  label_printer_tape?: LabelPrinterTape;
}

// Direct label printing (#3612). Mirror of backend label_printers.
export type LabelPrinterType = '' | 'brother_ql';
export const LABEL_PRINTER_MODELS = ['QL-600', 'QL-800', 'QL-810W', 'QL-820NWB'] as const;
export type LabelPrinterModel = (typeof LABEL_PRINTER_MODELS)[number];
export const LABEL_PRINTER_TAPES = ['12', '29', '38', '50', '54', '62', '29x90', '62x29'] as const;
export type LabelPrinterTape = (typeof LABEL_PRINTER_TAPES)[number];

// Brother DK continuous tape part numbers, shared by settings and label dialogs.
export const LABEL_PRINTER_TAPE_PARTS: Readonly<Partial<Record<string, string>>> = {
  '12': 'DK-22214',
  '29': 'DK-22210',
  '38': 'DK-22225',
  '50': 'DK-22223',
  '54': 'DK-22211',
  '62': 'DK-22205',
};

// Nominal fixed media dimensions; the backend determines the printable area.
export const LABEL_PRINTER_DIE_CUT: Readonly<Partial<Record<string, { width: number; length: number; part: string }>>> = {
  '29x90': { width: 29, length: 90, part: 'DK-11201' },
  '62x29': { width: 62, length: 29, part: 'DK-11209' },
};

export type AppSettingsUpdate = Partial<Omit<AppSettings, 'octoeverywhere_api_key_configured'>>;

// Settings as a page sees them: everything from GET /settings for a user who
// may read it, otherwise the subset /settings/ui-preferences and
// /settings/ui-flags serve, which reports G-code snippets only as set or not.
export type UiSettings = Partial<AppSettings> & {
  has_gcode_snippets?: boolean;
  // Derived by /settings/ui-flags: a label printer type and address are set (#3612).
  label_printer_configured?: boolean;
};

// MQTT relay status
export interface MQTTStatus {
  enabled: boolean;
  connected: boolean;
  broker: string;
  port: number;
  topic_prefix: string;
}

// Cloud types
export interface CloudAuthStatus {
  is_authenticated: boolean;
  email: string | null;
  region?: 'global' | 'china' | null;
  /** A token is stored but Bambu no longer accepts it — tell the user why the login form is back. */
  sign_in_expired?: boolean;
}

export interface CloudLoginResponse {
  success: boolean;
  needs_verification: boolean;
  message: string;
  verification_type?: 'email' | 'totp' | null;
  tfa_key?: string | null;
  /**
   * Machine-readable cause of a failure. 'captcha' means Bambu's anti-abuse
   * layer is challenging this network and no credential will be accepted until
   * it clears — the UI must explain that in place rather than toast `message`.
   */
  reason?: 'captcha' | string | null;
}

// Orca Cloud types — paste-flow PKCE handshake against auth.orcaslicer.com.
// See backend/app/services/orca_cloud.py for the deep dive on why this
// flow is paste-based rather than callback-based.
export interface OrcaDeviceStartResponse {
  user_code: string;
  verification_uri: string;
  verification_uri_complete: string;
  interval: number;
  expires_in: number;
}

export type OrcaDevicePollStatus =
  | 'authorization_pending'
  | 'slow_down'
  | 'access_denied'
  | 'expired_token'
  | 'complete';

export interface OrcaDevicePollResponse {
  status: OrcaDevicePollStatus;
  connected: boolean;
  email: string | null;
  user_id: string | null;
}

// 3D Filament Profiles (#2981): device-flow connection, filament lookup and
// the 3DFP filament a spool is linked to.
export interface ThreeDfpDeviceStartResponse {
  user_code: string;
  verification_uri: string;
  verification_uri_complete: string;
  interval: number;
  expires_in: number;
}

export type ThreeDfpDevicePollStatus = OrcaDevicePollStatus;

export interface ThreeDfpStatusResponse {
  connected: boolean;
  email: string | null;
}

export interface ThreeDfpAccount {
  email: string | null;
  plan: string | null;
  active_scopes: string[];
  quota: { limit: number | null; remaining: number | null; resets_at: string | null } | null;
  upgrade_url: string | null;
}

export interface ThreeDfpStore {
  region: string | null;
  price: number | null;
  currency: string | null;
  availability: string | null;
  updated_at: string | null;
  url: string;
}

export interface ThreeDfpFilament {
  id: number;
  brand_name: string | null;
  material: string | null;
  material_type: string | null;
  color: string | null;
  rgb: string | null;
  bambu_filament_id: string | null;
  discontinued: boolean;
  url: string | null;
  nominal_weight: number | null;
  spool_weight: number | null;
  temp_min: number | null;
  temp_max: number | null;
  stores: ThreeDfpStore[];
}

export type ThreeDfpInventory = 'inventory' | 'spoolman';

export interface OrcaAuthStatusResponse {
  connected: boolean;
  email: string | null;
  user_id: string | null;
}

// Orca profiles are shaped to match Bambu Cloud's SlicerSetting on the wire
// so the frontend can use the same visual components for both surfaces (cards,
// grouped sections, filter bar). Backend handles the source-specific
// transformation in routes/orca_cloud.py::_orca_to_setting.
export interface OrcaProfileMeta {
  setting_id: string;
  name: string;
  type: string;
  version: string | null;
  user_id: string | null;
  updated_time: string | null;
  is_custom: boolean;
}

export interface OrcaProfileListResponse {
  filament: OrcaProfileMeta[];
  printer: OrcaProfileMeta[];
  process: OrcaProfileMeta[];
}

export interface OrcaProfileDetail {
  setting_id: string;
  name: string;
  type: string;
  version: string | null;
  base_id: string | null;
  update_time: string | null;
  setting: Record<string, unknown>;
}

// MakerWorld integration. Full metadata/instance shapes come back as
// Record<string, unknown> — MakerWorld's API adds fields over time, so we
// pass them through verbatim rather than maintaining a brittle mirror.
export interface MakerworldStatus {
  has_cloud_token: boolean;
  can_download: boolean;
  /** A token is stored but Bambu rejected it — downloads will fail until the user signs in again. */
  sign_in_expired?: boolean;
}

export interface MakerworldResolvedModel {
  model_id: number;
  profile_id: number | null;
  design: Record<string, unknown>;
  instances: Array<Record<string, unknown>>;
  already_imported_library_ids: number[];
}

export interface MakerworldImportResponse {
  library_file_id: number;
  filename: string;
  folder_id: number | null;
  profile_id: number | null;
  was_existing: boolean;
}

export interface MakerworldRecentImport {
  library_file_id: number;
  filename: string;
  folder_id: number | null;
  thumbnail_path: string | null;
  source_url: string | null;
  created_at: string;
}

// Manyfold integration (#1471): a self-hosted model library, browsed and
// searched, with single files imported into the library.
export interface ManyfoldConfig {
  url: string;
  client_id: string;
  /** The secret itself is never returned. */
  has_client_secret: boolean;
  configured: boolean;
}

export interface ManyfoldConfigInput {
  url: string;
  client_id: string;
  /** Empty or left out keeps the stored secret. */
  client_secret?: string;
}

export interface ManyfoldStatus {
  configured: boolean;
  url: string;
}

export interface ManyfoldModelSummary {
  id: string;
  name: string;
}

export interface ManyfoldModelList {
  total: number;
  page: number;
  has_next: boolean;
  has_previous: boolean;
  models: ManyfoldModelSummary[];
}

export interface ManyfoldFile {
  id: string;
  name: string;
  mime: string;
  importable: boolean;
  /** Set while the file imported earlier is still in the library. */
  library_file: { id: number; filename: string; folder_id: number | null } | null;
}

export interface ManyfoldModel {
  id: string;
  name: string;
  caption: string | null;
  description: string | null;
  license: string | null;
  tags: string[];
  url: string;
  has_preview: boolean;
  files: ManyfoldFile[];
}

export interface ManyfoldImportResponse {
  library_file_id: number;
  filename: string;
  folder_id: number | null;
  was_existing: boolean;
}

export interface SlicerSetting {
  setting_id: string;
  name: string;
  type: string;
  version: string | null;
  user_id: string | null;
  updated_time: string | null;
  is_custom: boolean;
  // The id Bambu Studio puts in an AMS slot for the preset; not derivable
  // from setting_id for every preset (#3387). Absent from older backends.
  filament_id?: string | null;
}

export interface SpoolCatalogEntry {
  id: number;
  name: string;
  weight: number;
  is_default: boolean;
}

export interface StorageLocation {
  id: number;
  name: string;
  identifier: string | null;
  /** Spool slots the location holds; null = no limit set. */
  max_spools: number | null;
  /** The location this one sits in; null = top level (#4164). */
  parent_id: number | null;
  /** "Garage / Rack 1 / Shelf 2"; the name alone for a top-level location. */
  path: string;
  /** Optional WLED strip settings for the filament-search highlight. */
  wled_config?: LocationWLEDConfig | null;
  spool_count: number;
  created_at: string;
  updated_at: string;
}

export interface ColorCatalogEntry {
  id: number;
  manufacturer: string;
  color_name: string;
  hex_color: string;
  material: string | null;
  is_default: boolean;
  // #1154: optional multi-colour gradient stops + visual effect.
  extra_colors?: string | null;
  effect_type?: string | null;
}

export interface SlicerSettingsResponse {
  filament: SlicerSetting[];
  printer: SlicerSetting[];
  process: SlicerSetting[];
}

export interface SlicerSettingDetail {
  message?: string | null;
  code?: string | null;
  error?: string | null;
  public: boolean;
  version?: string | null;
  type: string;
  name: string;
  update_time?: string | null;
  nickname?: string | null;
  base_id?: string | null;
  setting: Record<string, unknown>;
  filament_id?: string | null;
  setting_id?: string | null;
}

export interface SlicerSettingCreate {
  type: string;  // 'filament', 'print', or 'printer'
  name: string;
  base_id: string;
  setting: Record<string, unknown>;
}

export interface SlicerSettingUpdate {
  name?: string;
  setting?: Record<string, unknown>;
}

export interface SlicerSettingDeleteResponse {
  success: boolean;
  message: string;
}

// Built-in filament fallback (static table from backend)
export interface BuiltinFilament {
  filament_id: string;
  name: string;
}

// Slice request/response — POST /library/files/{id}/slice and /archives/{id}/slice
//
// Two preset shapes are accepted per slot:
//   - Legacy bare integer ids (`*_preset_id`) — pre-cloud-tier clients.
//   - Source-aware refs (`*_preset: PresetRef`) — new SliceModal that picks
//     across cloud / local / standard tiers. Source-aware refs win when both
//     are present in the same payload.
export type PresetSource = 'orca_cloud' | 'cloud' | 'local' | 'standard';
export interface PresetRef {
  source: PresetSource;
  id: string;
}
/**
 * Why a preset's effective values are unavailable.
 *
 * `sidecar_outdated` is the one that matters in practice: an install pulls its
 * sidecar as `SIDECAR_TAG:-latest` regardless of which Bambuddy channel it is
 * on, so a user can perfectly well be running a current Bambuddy against a
 * sidecar that predates this endpoint. That has a one-line fix, and saying so
 * beats a generic "could not read the values".
 */
export type SlicerPresetValuesReason =
  | 'ok'
  | 'sidecar_outdated'
  | 'sidecar_unavailable'
  | 'not_configured'
  | 'preset_unresolved';

export interface SlicerPresetValues {
  /** False when the sidecar could not supply values; `values` is then empty. */
  resolved: boolean;
  /** Flattened key -> value map, in the string forms a process preset stores. */
  values: Record<string, string | string[]>;
  reason: SlicerPresetValuesReason;
}

export interface SliceRequest {
  // Bambu Studio mixed filaments (#3919): per-mix shares or gradient range and
  // the mix's new color, written into the copy sent to the slicer only.
  mixed_edits?: Array<{ slot_id: number; ratios?: number[]; gradient_range?: [number, number]; color: string }>;
  printer_preset_id?: number;
  process_preset_id?: number;
  filament_preset_id?: number;
  printer_preset?: PresetRef;
  process_preset?: PresetRef;
  filament_preset?: PresetRef;
  // Multi-color: one PresetRef per plate slot, in plate order. Always
  // preferred over the singular `filament_preset` when both are sent; the
  // backend validator promotes a singular into a one-element list when this
  // is omitted, so legacy single-color clients keep working unchanged.
  filament_presets?: PresetRef[];
  // Per-slot filament colour as `#RRGGBB` / `#RRGGBBAA`, same plate order as
  // `filament_presets` (#2977). Neither slicer stores a colour on a filament
  // *preset* -- it is a per-project property -- so without this every sliced
  // file records the CLI's built-in #00AE42 and the print dialog reports a
  // colour mismatch against whatever is loaded in the AMS. An empty string in
  // any position hands that slot back to the backend's fallback chain (the
  // preset's own default_filament_colour, then the source plate's colour).
  filament_colours?: string[];
  plate?: number;
  // With plate 0 on a multi-plate 3MF: one file per plate instead of one
  // multi-plate file (#2818).
  one_file_per_plate?: boolean;
  export_3mf?: boolean;
  // Build-plate override (#1337). When omitted, the slicer uses the process
  // preset's curr_bed_type as-is. A name from BambuStudio / OrcaSlicer's
  // enum: "Cool Plate", "Engineering Plate", "High Temp Plate" (Smooth PEI),
  // "Textured PEI Plate", "Supertack Plate", or OrcaSlicer's "Textured Cool
  // Plate" (refused when Bambu Studio slices); the backend refuses others (#3359).
  bed_type?: string | null;
  // "Slice as designed" (#2611). 3MF only: slice using the file's embedded
  // project_settings.config (the designer's own wall count, infill, etc.)
  // instead of the picked profile triplet. The preset refs above are still
  // required by the backend validator but go unused on this path.
  use_embedded_settings?: boolean;
  // Process settings the user edited in the slice modal's settings panel,
  // already serialised into the string forms a process preset stores ("1" for
  // a bool, "20%" for a percent, a list for the per-extruder vectors). Patched
  // onto the resolved process JSON after the designer's carried tweaks, so an
  // explicit choice here wins. Omitted when the panel is untouched.
  process_overrides?: Record<string, string | string[]>;
  // Filament settings per slot (#3878), same plate order as
  // `filament_presets`: one sparse `{setting: value}` map each of the values
  // the user typed, which win over the preset and over the file's values
  // carried by `design_filament_setting_keys`. The backend takes nozzle_temperature,
  // nozzle_temperature_initial_layer, filament_flow_ratio,
  // filament_retraction_length and filament_max_volumetric_speed, drops
  // anything else or out of range with a warning (as for process_overrides),
  // and writes them into that slot's filament profile after the preset. Omitted when nothing is set.
  filament_setting_overrides?: Record<string, string>[];
  // Per slot, the filament settings to carry from the source 3MF's own
  // filament in that slot (#3878): keys only, like `design_overrides`; the
  // backend reads the values from the file and honours only the keys the file
  // changed for that slot. Omitted when none is ticked.
  design_filament_setting_keys?: string[][];
  // Design settings carried from the source 3MF (#2622) — a list of keys the
  // file flags as changed from the system preset, not values.
  design_overrides?: string[];
  // Additional printer-space angles per original 3MF build item (STL index 0).
  // Omitted until edited; Auto-orient overrides rotation fields and
  // Auto-arrange overrides translation fields independently.
  object_rotations?: Array<{
    instance_index: number;
    x: number;
    y: number;
    z: number;
    translate_x_mm?: number;
    translate_y_mm?: number;
  }>;
  // Layout passes the slicer runs before slicing (#2548), both off by
  // default because they move or rotate the objects the user laid out.
  // Unlike the fields above these are CLI actions rather than profile
  // values, so they apply on the embedded-settings path too.
  auto_orient?: boolean;
  auto_arrange?: boolean;
  // 3MF only (#3865): copies of the plate on one bed. Above 1 the backend
  // repeats the plate's objects and slices with arrange on. One plate only.
  copies?: number;
  // One flow per slicer extruder (#3136); omitted, the backend reads it from
  // the printers, and slices for Standard when none says.
  nozzle_volume_type?: ('Standard' | 'High Flow' | 'E3D High Flow')[];
  // Dual-nozzle printers (#3814): the side each filament prints from, one per
  // filament_presets entry: 1 left, 2 right, 0 Bambuddy picks. Omitted, it
  // picks every one.
  filament_map?: NozzleSide[];
}

// A filament_map entry: 1 left nozzle, 2 right nozzle, 0 Bambuddy's pick (#3814).
export type NozzleSide = 0 | 1 | 2;

// GET /api/v1/slicer/presets — unified listing across cloud / local / standard.
export type SlicerCloudStatus = 'ok' | 'not_authenticated' | 'expired' | 'unreachable';
export interface UnifiedPreset {
  id: string;
  name: string;
  source: PresetSource;
  // Populated for the filament slot only — used by the SliceModal multi-color
  // pre-pick to score presets against each plate slot's required (type,
  // colour). Optional because the bundled / standard tier rarely carries a
  // colour (colour is a runtime spool attribute on Bambu) and older API
  // responses pre-date these fields entirely.
  filament_type?: string | null;
  filament_colour?: string | null;
  // Printer-preset names a process / filament preset declares itself
  // compatible with. Populated for the local tier (the slicer's own
  // `compatible_printers`); null for cloud / standard. The SliceModal filters
  // the process / filament dropdowns by the selected printer using this when
  // present (#1325).
  compatible_printers?: string[] | null;
  // Printer presets only: the preset it was saved from, for the local and
  // OrcaSlicer Cloud tiers (#3250).
  inherits?: string | null;
}
export interface UnifiedPresetsBySlot {
  printer: UnifiedPreset[];
  process: UnifiedPreset[];
  filament: UnifiedPreset[];
}
// What is loaded in each connected printer, for the SliceModal's
// "only connected printers" / "only loaded spools" filters (#3172).
export interface LoadedSpoolPreset {
  preset_id: string;
  preset_name: string;
  preset_source: string;
  tray_info_idx?: string | null;
}
export interface LoadedSpoolTray {
  ams_id: number;
  tray_id: number;
  tray_type: string | null;
  tray_sub_brands: string | null;
  tray_color: string | null;
  tray_info_idx: string | null;
  exists: boolean | null;
  state: number | null;
  saved_preset: LoadedSpoolPreset | null;
}
export interface LoadedSpoolUnit {
  id: number;
  is_ams_ht: boolean;
  trays: LoadedSpoolTray[];
}
export interface LoadedSpoolPrinter {
  id: number;
  name: string;
  model: string | null;
  ams: LoadedSpoolUnit[];
  // Holders with a spool in them; external_holders counts all of them (two
  // on a dual-nozzle printer, labelled left and right).
  external: LoadedSpoolTray[];
  external_holders: number;
  // Fitted nozzles by MQTT extruder id (0 = right/main, 1 = left), for the
  // Slice dialog's nozzle flow default (#3136). flow is null when the printer
  // reports a material (X1 / P1) or nothing. Absent from an older backend.
  nozzles?: { extruder_id: number; diameter: string | null; flow: string | null }[];
  // A nozzle rack's (H2C) nozzles, carriage and dock, all extruder 0: the
  // carriage prints with whichever a part needs, so its flow is the one they
  // share at the profile's size. Empty or absent elsewhere.
  rack?: { extruder_id: number; diameter: string | null; flow: string | null }[];
}
export interface LoadedSpoolsResponse {
  printers: LoadedSpoolPrinter[];
}
export interface UnifiedPresetsResponse {
  // Priority order: local > orca_cloud > cloud > standard. No cross-tier
  // dedup (apart from stock_aliases below) — every tier surfaces its full
  // list so the user can pick from any source. The order drives auto-pick + visual group rendering only.
  orca_cloud: UnifiedPresetsBySlot;
  cloud: UnifiedPresetsBySlot;
  local: UnifiedPresetsBySlot;
  standard: UnifiedPresetsBySlot;
  cloud_status: SlicerCloudStatus;
  orca_cloud_status: SlicerCloudStatus;
  // Standard presets that Bambu Cloud's stock list also has are left out of
  // the standard tier (#3386); each "standard:<id>" maps to its cloud twin.
  stock_aliases?: Record<string, PresetRef>;
}

// Slicer Pipelines (#1425) — named bundles of preset slots the SliceModal
// can apply in one click. PR A surfaces only the bundle; target_* and
// fanout_strategy round-trip from the backend but the UI doesn't yet expose
// them (they come alive in PR B / PR C).
export interface SlicerPipeline {
  id: number;
  name: string;
  description: string | null;
  printer_preset: PresetRef;
  process_preset: PresetRef;
  filament_presets: PresetRef[];
  bed_type: string | null;
  // The nozzle side per filament (#3814); null: Bambuddy picks them all.
  filament_map?: NozzleSide[] | null;
  target_kind: 'specific_printer' | 'printer_class';
  target_printer_id: number | null;
  target_model_class: string | null;
  fanout_strategy: 'max_parallel' | 'fill_one_first' | 'round_robin';
  created_by: number | null;
  created_at: string;
  updated_at: string;
}
export interface SlicerPipelineCreateRequest {
  name: string;
  description?: string | null;
  printer_preset: PresetRef;
  process_preset: PresetRef;
  filament_presets: PresetRef[];
  bed_type?: string | null;
  filament_map?: NozzleSide[] | null;
}
export type SlicerPipelineUpdateRequest = Partial<SlicerPipelineCreateRequest> & {
  target_kind?: 'specific_printer' | 'printer_class';
  // ``target_printer_id: 0`` means "clear the target" — the backend maps that
  // to null. Use null in TypeScript for the same intent.
  target_printer_id?: number | null;
  target_model_class?: string | null;
  fanout_strategy?: 'max_parallel' | 'fill_one_first' | 'round_robin';
};
export interface SlicerPipelinesListResponse {
  pipelines: SlicerPipeline[];
}

// Slicer Pipeline runs (#1425 PR B + PR C)
export type PipelineEligibilityKind =
  | 'printer_not_set'
  | 'printer_not_found'
  | 'printer_disabled'
  | 'printer_offline'
  | 'filament_type_mismatch'
  | 'filament_color_mismatch'
  | 'ams_slot_missing'
  | 'filament_unverified'
  | 'no_class_matches'
  | 'class_not_set';
export interface PipelineEligibilityIssue {
  kind: PipelineEligibilityKind;
  slot_index: number | null;
  expected: string | null;
  actual: string | null;
}
export interface PipelinePerPrinterReport {
  printer_id: number;
  printer_name: string;
  ok: boolean;
  issues: PipelineEligibilityIssue[];
}
export interface PipelineEligibilityReport {
  ok: boolean;
  target_kind: 'specific_printer' | 'printer_class';
  target_printer_id: number | null;
  target_printer_name: string | null;
  target_model_class: string | null;
  issues: PipelineEligibilityIssue[];
  printer_reports: PipelinePerPrinterReport[];
}
export interface PipelineJob {
  id: number;
  pipeline_run_id: number;
  copy_index: number;
  assigned_printer_id: number | null;
  assigned_printer_name: string | null;
  queue_entry_id: number | null;
  status:
    | 'pending'
    | 'awaiting_printer'
    | 'queued'
    | 'printing'
    | 'completed'
    | 'failed'
    | 'cancelled'
    | 'unknown';
  error_message: string | null;
  dispatched_at: string | null;
  completed_at: string | null;
}
export interface PipelineRun {
  id: number;
  pipeline_id: number | null;
  pipeline_name: string | null;
  source_library_file_id: number | null;
  source_archive_id: number | null;
  source_filename: string | null;
  parent_run_id: number | null;
  copies: number;
  copies_completed: number;
  copies_failed: number;
  copies_cancelled: number;
  copies_in_progress: number;
  status:
    | 'queued'
    | 'slicing'
    | 'dispatching'
    | 'in_progress'
    | 'completed'
    | 'failed'
    | 'partial_failure'
    | 'cancelled';
  slice_job_id: number | null;
  sliced_library_file_id: number | null;
  eligibility_overridden: boolean;
  error_message: string | null;
  created_by: number | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  jobs: PipelineJob[];
  target_kind: 'specific_printer' | 'printer_class' | null;
  target_printer_id: number | null;
  target_model_class: string | null;
  fanout_strategy: 'max_parallel' | 'fill_one_first' | 'round_robin' | null;
}
export interface PipelineRunListResponse {
  runs: PipelineRun[];
  total: number;
}

export interface SliceResponse {
  library_file_id: number;
  name: string;
  print_time_seconds: number;
  filament_used_g: number;
  filament_used_mm: number;
  used_embedded_settings: boolean;
  /** Why the result could not be written to the external folder the source
   * lives in, and so went to managed storage instead. Null on every normal
   * slice. Surfaced to the user — a file filed somewhere they aren't looking
   * with no signal is what made #2810 invisible from the UI. */
  external_write_fallback?: string | null;
  /** Every file the slice made, in plate order, when it made one per plate
   * (#2818); the fields above describe the first of them. */
  library_file_ids?: number[] | null;
}

export interface SliceArchiveResponse {
  archive_id: number;
  name: string;
  print_time_seconds: number;
  filament_used_g: number;
  filament_used_mm: number;
  used_embedded_settings: boolean;
  /** As library_file_ids: every archive made, one per plate. */
  archive_ids?: number[] | null;
}

// Background slice-job lifecycle. POST /slice returns 202 + this shape;
// the frontend polls /slice-jobs/{id} until status is terminal.
export type SliceJobStatus = 'pending' | 'running' | 'completed' | 'failed';

export interface SliceJobEnqueueResponse {
  job_id: number;
  status: SliceJobStatus;
  status_url: string;
}

export interface SliceJobProgress {
  /** Stage label emitted by the slicer ("Generating G-code", "Slicing finished"). */
  stage: string;
  total_percent: number;
  plate_percent: number;
  /** 1-indexed plate position; 0 means "all plates" / final completion. */
  plate_index: number;
  plate_count: number;
  updated_at: number;
  /** When the backend is in the cross-class slice-all loop (#1493), each
   *  per-plate sub-slice's progress is augmented with the loop position
   *  so the toast can show "Plate 2 of 5 — Generating G-code 47%". The
   *  fields are absent on a single-plate slice. */
  multi_plate_index?: number;
  multi_plate_count?: number;
}

export interface SliceJobState {
  job_id: number;
  status: SliceJobStatus;
  kind: 'library_file' | 'archive';
  source_id: number;
  source_name: string;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  /** Live progress fed by the sidecar's --pipe channel; null until the
   * slicer emits its first frame (early "Initializing" phase) or when
   * the sidecar doesn't support progress. */
  progress: SliceJobProgress | null;
  result?: SliceResponse | SliceArchiveResponse;
  error_status?: number;
  error_detail?: string;
}

// Local preset types (OrcaSlicer imports)
export interface LocalPreset {
  id: number;
  name: string;
  preset_type: string;
  source: string;
  filament_type: string | null;
  filament_vendor: string | null;
  nozzle_temp_min: number | null;
  nozzle_temp_max: number | null;
  pressure_advance: string | null;
  default_filament_colour: string | null;
  filament_cost: string | null;
  filament_density: string | null;
  compatible_printers: string | null;
  inherits: string | null;
  version: string | null;
  created_at: string;
  updated_at: string;
}

export interface LocalPresetDetail extends LocalPreset {
  setting: Record<string, unknown>;
}

export interface LocalPresetsResponse {
  filament: LocalPreset[];
  printer: LocalPreset[];
  process: LocalPreset[];
}

export interface ImportResponse {
  success: boolean;
  imported: number;
  skipped: number;
  errors: string[];
}

export interface FieldOption {
  value: string;
  label: string;
}

export interface FieldDefinition {
  key: string;
  label: string;
  type: 'text' | 'number' | 'boolean' | 'select';
  category: string;
  description?: string;
  options?: FieldOption[];
  unit?: string;
  min?: number;
  max?: number;
  step?: number;
}

export interface FieldDefinitionsResponse {
  version: string;
  description: string;
  fields: FieldDefinition[];
}

export interface CloudDevice {
  dev_id: string;
  name: string;
  dev_model_name: string | null;
  dev_product_name: string | null;
  online: boolean;
}

// Smart Plug types
export type SmartPlugTempSource = 'nozzle' | 'bed';

export interface SmartPlug {
  id: number;
  name: string;
  plug_type: 'tasmota' | 'homeassistant' | 'mqtt' | 'rest';
  ip_address: string | null;  // Required for Tasmota
  ha_entity_id: string | null;  // Required for Home Assistant (e.g., "switch.printer_plug", "script.turn_on_printer")
  // Home Assistant energy sensor entities (optional)
  ha_power_entity: string | null;
  ha_energy_today_entity: string | null;
  ha_energy_total_entity: string | null;
  // MQTT fields (required when plug_type="mqtt")
  // Legacy field - kept for backward compatibility
  mqtt_topic: string | null;  // Deprecated, use mqtt_power_topic
  mqtt_multiplier: number;  // Deprecated, use mqtt_power_multiplier
  // Power monitoring
  mqtt_power_topic: string | null;  // Topic for power data
  mqtt_power_path: string | null;  // e.g., "power_l1" or "data.power"
  mqtt_power_multiplier: number;  // Unit conversion for power
  // Energy monitoring
  mqtt_energy_topic: string | null;  // Topic for energy data
  mqtt_energy_path: string | null;  // e.g., "energy_l1"
  mqtt_energy_multiplier: number;  // Unit conversion for energy
  mqtt_energy_total_path: string | null;  // Lifetime counter on the energy topic (#3582)
  mqtt_energy_total_multiplier: number;
  // State monitoring
  mqtt_state_topic: string | null;  // Topic for state data
  mqtt_state_path: string | null;  // e.g., "state_l1" for ON/OFF
  mqtt_state_on_value: string | null;  // What value means "ON" (e.g., "ON", "true", "1")
  // REST/Webhook fields (required when plug_type="rest")
  rest_on_url: string | null;
  rest_on_body: string | null;
  rest_off_url: string | null;
  rest_off_body: string | null;
  rest_method: string | null;
  rest_headers: string | null;
  rest_status_url: string | null;
  rest_status_path: string | null;
  rest_status_on_value: string | null;
  rest_power_url: string | null;
  rest_power_path: string | null;
  rest_power_multiplier: number;
  rest_energy_url: string | null;
  rest_energy_path: string | null;
  rest_energy_multiplier: number;
  // Lifetime counter, separate from the daily one (#2539). A Shelly reports only
  // this; Today and Yesterday are derived from its hourly snapshots.
  rest_energy_total_path: string | null;
  rest_energy_total_multiplier: number;
  printer_id: number | null;
  // #2629: only a plug that really feeds the printer may mark it offline when
  // switched off. Accessory plugs follow the print cycle without powering it.
  controls_printer_power: boolean;
  enabled: boolean;
  auto_on: boolean;
  auto_off: boolean;
  auto_off_persistent: boolean;
  off_delay_mode: 'time' | 'temperature';
  off_delay_minutes: number;
  off_temp_threshold: number;
  // #3464: what temperature mode waits for, and the bed's own threshold.
  off_temp_source: SmartPlugTempSource;
  off_bed_temp_threshold: number;
  // #1349: auto-off after AMS drying completes.
  auto_off_after_drying: boolean;
  off_delay_after_drying_minutes: number;
  username: string | null;
  password: string | null;
  // Power alerts
  power_alert_enabled: boolean;
  power_alert_high: number | null;
  power_alert_low: number | null;
  power_alert_last_triggered: string | null;
  // Schedule
  schedule_enabled: boolean;
  schedule_on_time: string | null;
  schedule_off_time: string | null;
  // Visibility options
  show_in_switchbar: boolean;
  show_on_printer_card: boolean;  // For scripts: show on printer card
  // Status
  last_state: string | null;
  last_checked: string | null;
  auto_off_executed: boolean;  // True when auto-off was triggered after print
  created_at: string;
  updated_at: string;
}

export interface SmartPlugCreate {
  name: string;
  plug_type?: 'tasmota' | 'homeassistant' | 'mqtt' | 'rest';
  ip_address?: string | null;  // Required for Tasmota
  ha_entity_id?: string | null;  // Required for Home Assistant
  // Home Assistant energy sensor entities (optional)
  ha_power_entity?: string | null;
  ha_energy_today_entity?: string | null;
  ha_energy_total_entity?: string | null;
  // MQTT fields (required when plug_type="mqtt")
  // Legacy fields - kept for backward compatibility
  mqtt_topic?: string | null;
  mqtt_multiplier?: number;
  // Power monitoring
  mqtt_power_topic?: string | null;
  mqtt_power_path?: string | null;
  mqtt_power_multiplier?: number;
  // Energy monitoring
  mqtt_energy_topic?: string | null;
  mqtt_energy_path?: string | null;
  mqtt_energy_multiplier?: number;
  mqtt_energy_total_path?: string | null;
  mqtt_energy_total_multiplier?: number;
  // State monitoring
  mqtt_state_topic?: string | null;
  mqtt_state_path?: string | null;
  mqtt_state_on_value?: string | null;
  // REST fields
  rest_on_url?: string | null;
  rest_on_body?: string | null;
  rest_off_url?: string | null;
  rest_off_body?: string | null;
  rest_method?: string | null;
  rest_headers?: string | null;
  rest_status_url?: string | null;
  rest_status_path?: string | null;
  rest_status_on_value?: string | null;
  rest_power_url?: string | null;
  rest_power_path?: string | null;
  rest_power_multiplier?: number;
  rest_energy_url?: string | null;
  rest_energy_path?: string | null;
  rest_energy_multiplier?: number;
  rest_energy_total_path?: string | null;
  rest_energy_total_multiplier?: number;
  printer_id?: number | null;
  // #2629
  controls_printer_power?: boolean;
  enabled?: boolean;
  auto_on?: boolean;
  auto_off?: boolean;
  auto_off_persistent?: boolean;
  off_delay_mode?: 'time' | 'temperature';
  off_delay_minutes?: number;
  off_temp_threshold?: number;
  // #3464
  off_temp_source?: SmartPlugTempSource;
  off_bed_temp_threshold?: number;
  // #1349
  auto_off_after_drying?: boolean;
  off_delay_after_drying_minutes?: number;
  username?: string | null;
  password?: string | null;
  // Power alerts
  power_alert_enabled?: boolean;
  power_alert_high?: number | null;
  power_alert_low?: number | null;
  // Schedule
  schedule_enabled?: boolean;
  schedule_on_time?: string | null;
  schedule_off_time?: string | null;
  // Visibility options
  show_in_switchbar?: boolean;
  show_on_printer_card?: boolean;
}

export interface SmartPlugUpdate {
  name?: string;
  plug_type?: 'tasmota' | 'homeassistant' | 'mqtt' | 'rest';
  ip_address?: string | null;
  ha_entity_id?: string | null;
  // Home Assistant energy sensor entities (optional)
  ha_power_entity?: string | null;
  ha_energy_today_entity?: string | null;
  ha_energy_total_entity?: string | null;
  // MQTT fields (legacy)
  mqtt_topic?: string | null;
  mqtt_multiplier?: number;
  // MQTT power fields
  mqtt_power_topic?: string | null;
  mqtt_power_path?: string | null;
  mqtt_power_multiplier?: number;
  // MQTT energy fields
  mqtt_energy_topic?: string | null;
  mqtt_energy_path?: string | null;
  mqtt_energy_multiplier?: number;
  mqtt_energy_total_path?: string | null;
  mqtt_energy_total_multiplier?: number;
  // MQTT state fields
  mqtt_state_topic?: string | null;
  mqtt_state_path?: string | null;
  mqtt_state_on_value?: string | null;
  // REST fields
  rest_on_url?: string | null;
  rest_on_body?: string | null;
  rest_off_url?: string | null;
  rest_off_body?: string | null;
  rest_method?: string | null;
  rest_headers?: string | null;
  rest_status_url?: string | null;
  rest_status_path?: string | null;
  rest_status_on_value?: string | null;
  rest_power_url?: string | null;
  rest_power_path?: string | null;
  rest_power_multiplier?: number;
  rest_energy_url?: string | null;
  rest_energy_path?: string | null;
  rest_energy_multiplier?: number;
  rest_energy_total_path?: string | null;
  rest_energy_total_multiplier?: number;
  printer_id?: number | null;
  // #2629
  controls_printer_power?: boolean;
  enabled?: boolean;
  auto_on?: boolean;
  auto_off?: boolean;
  auto_off_persistent?: boolean;
  off_delay_mode?: 'time' | 'temperature';
  off_delay_minutes?: number;
  off_temp_threshold?: number;
  // #3464
  off_temp_source?: SmartPlugTempSource;
  off_bed_temp_threshold?: number;
  // #1349
  auto_off_after_drying?: boolean;
  off_delay_after_drying_minutes?: number;
  username?: string | null;
  password?: string | null;
  // Power alerts
  power_alert_enabled?: boolean;
  power_alert_high?: number | null;
  power_alert_low?: number | null;
  // Schedule
  schedule_enabled?: boolean;
  schedule_on_time?: string | null;
  schedule_off_time?: string | null;
  // Visibility options
  show_in_switchbar?: boolean;
  show_on_printer_card?: boolean;
}

// Home Assistant entity for smart plug selection
export interface HAEntity {
  entity_id: string;
  friendly_name: string;
  state: string | null;
  domain: string;  // "switch", "light", "input_boolean", "script"
}

// Home Assistant sensor entity for energy monitoring
export interface HASensorEntity {
  entity_id: string;
  friendly_name: string;
  state: string | null;
  unit_of_measurement: string | null;  // "W", "kW", "kWh", "Wh"
}

export interface HATestConnectionResult {
  success: boolean;
  message: string | null;
  error: string | null;
}

// A Home Assistant entity bound to a printer for display on its card (#1148, #448).
// Read-only: unlike a SmartPlug there is nothing here to switch.
export interface PrinterHASensor {
  id: number;
  printer_id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class: string | null;  // HA's own class: "door", "temperature", ...
  unit: string | null;  // numeric sensors only
  // What counts as needing attention. Binary sensors use alert_state, numeric
  // ones the thresholds; all null means the sensor is display-only.
  alert_state: 'on' | 'off' | null;
  alert_above: number | null;
  alert_below: number | null;
  block_print: boolean;  // hold the printer's queue while alerting
  notify_on_alert: boolean;
  show_on_printer_card: boolean;
  sort_order: number;
  last_state: string | null;
  last_changed: string | null;
  last_checked: string | null;
  created_at: string;
  updated_at: string;
}

export interface PrinterHASensorReading {
  id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class: string | null;
  unit: string | null;
  state: string | null;  // null when unreadable or not yet polled
  value: number | null;  // numeric sensors only
  alerting: boolean;
  block_print: boolean;
  reachable: boolean;
  last_changed: string | null;
}

export interface PrinterHASensorCreate {
  printer_id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class?: string | null;
  unit?: string | null;
  alert_state?: 'on' | 'off' | null;
  alert_above?: number | null;
  alert_below?: number | null;
  block_print?: boolean;
  notify_on_alert?: boolean;
  show_on_printer_card?: boolean;
  sort_order?: number;
}

export type PrinterHASensorUpdate = Partial<Omit<PrinterHASensorCreate, 'printer_id'>>;

export interface LocationHASensor {
  id: number;
  location_id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class: string | null;
  unit: string | null;
  alert_state: 'on' | 'off' | null;
  alert_above: number | null;
  alert_below: number | null;
  notify_on_alert: boolean;
  show_on_card: boolean;
  sort_order: number;
  last_state: string | null;
  last_changed: string | null;
  last_checked: string | null;
  created_at: string;
  updated_at: string;
}

export interface LocationHASensorReading {
  id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class: string | null;
  unit: string | null;
  state: string | null;
  value: number | null;
  alerting: boolean;
  reachable: boolean;
  alert_state: string | null;
  alert_above: number | null;
  alert_below: number | null;
  last_changed: string | null;
  show_on_card: boolean;
}

export interface LocationHASensorCreate {
  location_id: number;
  name: string;
  entity_id: string;
  kind: 'binary' | 'numeric';
  device_class?: string | null;
  unit?: string | null;
  alert_state?: 'on' | 'off' | null;
  alert_above?: number | null;
  alert_below?: number | null;
  notify_on_alert?: boolean;
  show_on_card?: boolean;
  sort_order?: number;
}

export type LocationHASensorUpdate = Partial<Omit<LocationHASensorCreate, 'location_id'>>;

// An entity offered by the binding picker.
export interface HADisplayEntity {
  entity_id: string;
  friendly_name: string;
  state: string | null;
  domain: string;  // "binary_sensor" | "sensor"
  device_class: string | null;
  unit_of_measurement: string | null;
}

export interface SmartPlugEnergy {
  power: number | null;  // Current watts
  voltage: number | null;  // Volts
  current: number | null;  // Amps
  today: number | null;  // kWh used today
  yesterday: number | null;  // kWh used yesterday
  total: number | null;  // Total kWh
  factor: number | null;  // Power factor (0-1)
  apparent_power: number | null;  // VA
  reactive_power: number | null;  // VAr
}

export interface SmartPlugStatus {
  state: string | null;
  reachable: boolean;
  device_name: string | null;
  energy: SmartPlugEnergy | null;
}

export interface SmartPlugTestResult {
  success: boolean;
  state: string | null;
  device_name: string | null;
}

// Tasmota Discovery types
export interface TasmotaScanStatus {
  running: boolean;
  scanned: number;
  total: number;
}

export interface DiscoveredTasmotaDevice {
  ip_address: string;
  name: string;
  module: number | null;
  state: string | null;
  discovered_at: string | null;
}

// Print Queue types
// "To do" list of everything the queue waits on (#3615).
export type QueueTodoKind =
  | 'plate_clear'
  | 'plate_changer_empty'
  | 'no_sd_card'
  | 'load_filament'
  | 'start_staged'
  | 'sensor_interlock'
  | 'power_on_failed'
  | 'last_print_failed'
  | 'restore_file';
export interface QueueTodoFilament {
  type: string;
  color: string;
  color_name: string;
  no_stock: boolean;
  // The nozzle a dual-nozzle file wants it on: 0 right, 1 left; null when it names none.
  nozzle?: number | null;
  // The rack hotend an H3C / P3C file was sliced for (#3883): its size and flow ("0.6", "High Flow");
  // empty when it names none.
  hotend_diameter?: string;
  hotend_volume_type?: string;
  /** Only an external spool counts, not an AMS slot (#4128). */
  external?: boolean;
  // Loaded, but its spool holds less than the job needs (#3137): not a filament to load.
  short?: boolean;
  // The tray of that spool; empty when it is not known or the entry lists several printers.
  short_trays?: { ams_id: number; tray_id: number; remaining_grams: number | null }[];
  // What the job prints of a short filament, in grams.
  required_grams?: number | null;
}
export interface QueueTodoEntry {
  kind: QueueTodoKind;
  jobs: { id: number; name: string; can_start: boolean }[];
  filaments: QueueTodoFilament[];
  // Model-group load_filament: printers where loading lets the job start.
  // last_print_failed: the printers whose failed last print holds the jobs.
  printers: { id: number; name: string }[];
  detail: string | null;
  // plate_changer_empty: the count a refill resets the plate changer to (#3575).
  plate_capacity?: number | null;
  // last_print_failed: the model whose printers Resume clears (#4021).
  model?: string | null;
}
export interface QueueTodoGroup {
  printer_id: number | null;
  printer_name: string;
  target_model: string | null;
  // The printer's model (a model group's target model), for naming its slots.
  printer_model?: string | null;
  entries: QueueTodoEntry[];
}
export interface QueueTodo { count: number; groups: QueueTodoGroup[] }

export interface PrintQueueItem {
  id: number;
  printer_id: number | null;  // null = unassigned
  target_model: string | null;  // Target printer model for model-based assignment
  extra_target_models?: string[];  // More models it may also run on, same G-code family (#2590)
  target_location: string | null;  // Target location filter for model-based assignment
  required_filament_types: string[] | null;  // Required filament types for model-based assignment
  waiting_reason: string | null;  // Why this job hasn't started yet (empty once it can)
  // Models whose printers a waiting "any model" job is held from by their failed
  // last print, for the Resume banner (#3965). Empty otherwise.
  gate_failed_models?: string[];
  // Cross-model alternatives (#671), in priority order. Empty for ordinary
  // items. Present until dispatch resolves one, after which library_file_id and
  // target_model name the candidate that actually ran.
  variants?: Array<{
    library_file_id: number;
    filename: string;
    target_model: string;
    position: number;
    // This alternative's slice clears its own plate (#3576)
    clears_plate: boolean;
    // Prints from the external spool only, never from an AMS (#4128)
    external_spool_only: boolean;
    // This alternative's own filament needs, checked for its model (#3815)
    required_filament_types?: string[] | null;
    filament_overrides?: PrintQueueItem['filament_overrides'];
    // The plate this alternative prints (#3846)
    plate_id?: number | null;
    // This alternative's own time, of its chosen plate (#3823)
    print_time_seconds?: number | null;
    // Its file is there to print (not deleted, not in the trash); one that is
    // not counts for neither the job's time nor its order (#3823)
    file_available?: boolean;
  }>;
  // Either archive_id OR library_file_id must be set (archive created at print start)
  archive_id: number | null;
  library_file_id: number | null;
  cost_center_id: number | null;
  // The center's name, readable by anyone who may see the item (#4026)
  cost_center_name?: string | null;
  estimated_cost: number | null;
  position: number;
  scheduled_time: string | null;
  require_previous_success: boolean;
  auto_off_after: boolean;
  manual_start: boolean;  // Requires manual trigger to start (staged)
  // Set by the dispatch scheduler when the assigned spool can't satisfy
  // any required slot's grams (#1496). Surfaced on the queue row as a
  // "filament short" badge; cleared on a successful ▶ click (live recheck).
  filament_short: boolean;
  // Persistent "Print Anyway" acknowledgement — once true the scheduler
  // skips the deficit check for this item (#1698-followup). Set by the
  // start route when skip_filament_check=true, or at queue creation if
  // PrintModal's deficit warning was acknowledged.
  skip_filament_check: boolean;
  // True when the source archive carries the slicer's own live-resolved
  // AMS-slot pick (extra_data.slicer_ams_mapping) — a reprint reuses that
  // exact physical spool instead of re-deriving one from type/color.
  archive_has_slicer_ams_mapping: boolean;
  // A virtual printer's job not printed yet: the slicer's AMS pick it keeps
  // for its archive, when made against this row's printer.
  slicer_ams_mapping?: number[] | null;
  ams_mapping: number[] | null;  // AMS slot mapping for multi-color prints
  filament_overrides: Array<{ slot_id: number; type: string; color: string; color_name?: string; tray_info_idx?: string; force_color_match?: boolean }> | null;  // Filament overrides for model-based assignment
  plate_id: number | null;  // Plate ID for multi-plate 3MF files
  // Print options
  bed_levelling: CalibrationMode;
  flow_cali: CalibrationMode;
  vibration_cali: boolean;
  layer_inspect: boolean;
  timelapse: boolean;
  use_ams: boolean;
  nozzle_offset_cali: CalibrationMode;
  // Ask for a post-print outcome verdict when this job completes (#1898)
  confirm_outcome: boolean;
  // The file clears its own plate: no plate confirmation after a successful print (#3576)
  clears_plate: boolean;
  // Prints from the external spool only, never from an AMS (#4128)
  external_spool_only: boolean;
  preheat_override: 'inherit' | 'on' | 'off';
  preheat_chamber_target_override: number | null;
  // The preheat's max wait ran out before its targets and the job went anyway (#3839).
  preheat_note?: PreheatNote | null;
  status: 'pending' | 'printing' | 'completed' | 'failed' | 'skipped' | 'cancelled';
  started_at: string | null;
  completed_at: string | null;
  error_message: string | null;
  created_at: string;
  archive_name?: string | null;
  archive_thumbnail?: string | null;
  // True when the linked archive has been soft-deleted; archive_name /
  // archive_thumbnail / downstream metadata are left null in that case so
  // the UI doesn't 404-storm the now-missing endpoints (#1348 follow-up).
  archive_deleted?: boolean;
  library_file_name?: string | null;
  library_file_thumbnail?: string | null;
  printer_name?: string | null;
  print_time_seconds?: number | null;  // Estimated print time from archive or library file
  filament_used_grams?: number | null;  // Estimated print weight from archive or library file
  filament_type?: string | null;  // e.g. "PLA", "PETG"
  filament_color?: string | null;  // Hex RGBA from the slicer
  bed_type?: string | null;  // Build plate type for this print (per-plate accurate, #1281)
  // User tracking (Issue #206)
  created_by_id?: number | null;
  created_by_username?: string | null;
  // Batch grouping
  batch_id?: number | null;
  batch_name?: string | null;
  // Shortest-job-first scheduling
  been_jumped?: boolean;
  // Auto-print G-code injection
  gcode_injection?: boolean;
  label?: string | null;  // The user's own label, such as an order number (#3847)
  cleanup_library_after_dispatch?: boolean;
  /** Which rack position each filament group prints from, on a nozzle-rack
   *  machine (#1784): `{ [group_id]: 1-based position }`. Re-checked against
   *  the live rack at dispatch; omit to have the dispatcher assign them. */
  nozzle_rack_choice?: Record<number, number> | null;
  /** Slots sent with a spool of another colour than the file asks for
   *  (#3279). Worked out when the job is sent; null when every slot got its
   *  colour or nothing could be compared. */
  color_substitutions?: ColorSubstitution[] | null;
}

/** One slot printed in another colour than the file asked for (#3279). */
export interface ColorSubstitution {
  slot_id: number;
  type: string;
  /** `#RRGGBB` the file asks for, after overrides. */
  wanted: string;
  /** `#RRGGBB` of the spool the slot was sent with. */
  got: string;
  tray: number;
}

export interface PrintBatchPlateTarget {
  plate_id: number | null;
  plate_name?: string | null;
  quantity_target: number;
  sort_order?: number;
}

export interface PrintBatchPlateProgress {
  plate_id: number | null;
  plate_name: string | null;
  quantity_target: number;
  dispatched: number;
  remaining: number;
  pending_count: number;
  printing_count: number;
  completed_count: number;
  failed_count: number;
  cancelled_count: number;
  skipped_count: number;
  /** Measured from finished runs; null until one has produced a cost. */
  actual_cost: number | null;
  estimated_remaining_cost: number | null;
  filament_used_grams: number | null;
  print_time_seconds: number;
  /** False when this plate owes runs but has no queue item left to clone
   *  their configuration from, so queueing it could only fail (#2960). */
  can_dispatch: boolean;
}

export interface PrintBatch {
  id: number;
  name: string;
  archive_id: number | null;
  library_file_id: number | null;
  quantity: number;
  status: string;
  created_at: string;
  completed_at: string | null;
  created_by_id: number | null;
  created_by_username: string | null;
  project_id: number | null;
  due_date: string | null;
  notes: string | null;
  /** Set when an integration (e.g. a shop connector) created the batch. */
  external_source: string | null;
  external_ref: string | null;
  pending_count: number;
  printing_count: number;
  completed_count: number;
  failed_count: number;
  cancelled_count: number;
  skipped_count: number;
  /** False for batches created before per-plate targets existed (#342):
   *  they report progress but owe nothing and cannot be dispatched from. */
  has_targets: boolean;
  target_count: number;
  remaining_count: number;
  /** Of remaining_count, how many runs can actually be queued (#2960). */
  dispatchable_count: number;
  actual_cost: number | null;
  estimated_remaining_cost: number | null;
  filament_used_grams: number | null;
  print_time_seconds: number;
  plates: PrintBatchPlateProgress[];
}

export interface PrintQueueItemCreate {
  printer_id?: number | null;  // null = unassigned
  target_model?: string | null;  // Target printer model (mutually exclusive with printer_id)
  extra_target_models?: string[] | null;  // More models it may also run on (#2590); [] clears
  target_location?: string | null;  // Target location filter (only used with target_model)
  filament_overrides?: Array<{ slot_id: number; type: string; color: string; color_name?: string; tray_info_idx?: string; force_color_match?: boolean }> | null;
  archive_id?: number | null;
  library_file_id?: number | null;
  scheduled_time?: string | null;
  require_previous_success?: boolean;
  auto_off_after?: boolean;
  manual_start?: boolean;  // Requires manual trigger to start (staged)
  insert_at_top?: boolean;  // Insert ahead of other pending items (one queue order across all printers, #3200)
  insert_position?: number | null;  // 1-indexed insertion position for priority queueing
  // PrintModal "Print Anyway" on the deficit warning — persisted so the
  // scheduler doesn't immediately re-flag this item (#1698-followup).
  skip_filament_check?: boolean;
  ams_mapping?: number[] | null;  // AMS slot mapping for multi-color prints
  plate_id?: number | null;  // Plate ID for multi-plate 3MF files
  // Print options
  bed_levelling?: CalibrationMode;
  flow_cali?: CalibrationMode;
  vibration_cali?: boolean;
  layer_inspect?: boolean;
  timelapse?: boolean;
  use_ams?: boolean;
  nozzle_offset_cali?: CalibrationMode;
  // Ask for a post-print outcome verdict when this job completes (#1898)
  confirm_outcome?: boolean;
  // Omitted on create: taken from the library file, else the archive (#3576)
  clears_plate?: boolean;
  // Prints from the external spool only (#4128); omitted like clears_plate
  external_spool_only?: boolean;
  preheat_override?: 'inherit' | 'on' | 'off';
  preheat_chamber_target_override?: number | null;
  // Auto-print G-code injection
  gcode_injection?: boolean;
  label?: string | null;  // The user's own label, such as an order number (#3847)
  // Batch: create multiple copies (creates a batch if > 1)
  quantity?: number;
  // Existing batch to add this item into (multi-plate auto-batch flow).
  batch_id?: number | null;
  // Project to associate the resulting archive with
  project_id?: number;
  cost_center_id?: number | null;
  estimated_cost?: number | null;
  // Delete transient uploaded library file after scheduler creates the archive
  cleanup_library_after_dispatch?: boolean;
  // Cross-model alternatives (#671): several sliced files, one job, whichever
  // printer frees up first. Mutually exclusive with printer_id (a named printer
  // defeats the point) and with archive_id/library_file_id (these ARE the files).
  // Order is priority — index 0 wins when several printers are idle at once.
  variants?: QueueVariantCreate[];
  /** Which rack position each filament group prints from, on a nozzle-rack
   *  machine (#1784): `{ [group_id]: 1-based position }`. Re-checked against
   *  the live rack at dispatch; omit to have the dispatcher assign them. */
  nozzle_rack_choice?: Record<number, number> | null;
}

/** One candidate file for a cross-model queue item (#671). */
export interface QueueVariantCreate {
  library_file_id: number;
  /** Read from the file's own sliced_for_model unless it declares none. */
  target_model?: string | null;
  plate_id?: number | null;
  ams_mapping?: number[] | null;
  nozzle_mapping?: number[] | null;
  filament_overrides?: Array<{ slot_id: number; type: string; color: string; color_name?: string; tray_info_idx?: string; force_color_match?: boolean }> | null;
  /** This alternative's slice clears its own plate (#3576); omit to take the file's flag. */
  clears_plate?: boolean;
  // Prints from the external spool only (#4128); omitted like clears_plate
  external_spool_only?: boolean;
}

export interface PrintBatchCreate {
  name: string;
  archive_id?: number | null;
  library_file_id?: number | null;
  /** When set, the listed pending items are assigned to the new batch
   *  (manual "Group as batch"). When omitted/empty, an empty batch is
   *  returned so the client can pass batch_id on subsequent addToQueue calls. */
  item_ids?: number[];
  /** Per-plate targets. Omitting them creates a plain grouping batch. */
  plates?: PrintBatchPlateTarget[];
  project_id?: number | null;
  due_date?: string | null;
  notes?: string | null;
}

export interface PrintBatchUpdate {
  name?: string;
  status?: 'active' | 'cancelled';
  /** Replaces the full target set — a plate omitted here is removed. */
  plates?: PrintBatchPlateTarget[];
  project_id?: number | null;
  due_date?: string | null;
  notes?: string | null;
}

export interface PrintBatchDispatchRequest {
  plate_id?: number | null;
  only_plate?: boolean;
  /** Cap on items created across all plates; omit to queue everything owed. */
  limit?: number;
}

export interface PrintQueueItemUpdate {
  printer_id?: number | null;  // null = unassign
  // A deliberate filament substitution in the mapping (#2799); see PrintModal.
  skip_filament_check?: boolean;
  target_model?: string | null;  // Target printer model (mutually exclusive with printer_id)
  extra_target_models?: string[] | null;  // More models it may also run on (#2590); [] clears
  target_location?: string | null;  // Target location filter (only used with target_model)
  filament_overrides?: Array<{ slot_id: number; type: string; color: string; color_name?: string; tray_info_idx?: string; force_color_match?: boolean }> | null;
  position?: number;
  scheduled_time?: string | null;
  require_previous_success?: boolean;
  auto_off_after?: boolean;
  manual_start?: boolean;
  ams_mapping?: number[];
  plate_id?: number | null;  // Plate ID for multi-plate 3MF files
  // Print options
  bed_levelling?: CalibrationMode;
  flow_cali?: CalibrationMode;
  vibration_cali?: boolean;
  layer_inspect?: boolean;
  timelapse?: boolean;
  use_ams?: boolean;
  nozzle_offset_cali?: CalibrationMode;
  // Ask for a post-print outcome verdict when this job completes (#1898)
  confirm_outcome?: boolean;
  // Omitted = unchanged (#3576)
  clears_plate?: boolean;
  // Prints from the external spool only (#4128); omitted like clears_plate
  external_spool_only?: boolean;
  preheat_override?: 'inherit' | 'on' | 'off';
  preheat_chamber_target_override?: number | null;
  // Auto-print G-code injection
  gcode_injection?: boolean;
  label?: string | null;  // The user's own label, such as an order number (#3847)
  cost_center_id?: number | null;
  estimated_cost?: number | null;
  /** Which rack position each filament group prints from, on a nozzle-rack
   *  machine (#1784): `{ [group_id]: 1-based position }`. Re-checked against
   *  the live rack at dispatch; omit to have the dispatcher assign them. */
  nozzle_rack_choice?: Record<number, number> | null;
}

export interface PrintQueueBulkUpdate {
  item_ids: number[];
  printer_id?: number | null;
  scheduled_time?: string | null;
  require_previous_success?: boolean;
  auto_off_after?: boolean;
  manual_start?: boolean;
  // Print options
  bed_levelling?: CalibrationMode;
  flow_cali?: CalibrationMode;
  vibration_cali?: boolean;
  layer_inspect?: boolean;
  timelapse?: boolean;
  use_ams?: boolean;
  nozzle_offset_cali?: CalibrationMode;
  // Ask for a post-print outcome verdict when this job completes (#1898)
  confirm_outcome?: boolean;
  // Omitted = unchanged (#3576)
  clears_plate?: boolean;
  // Prints from the external spool only (#4128); omitted like clears_plate
  external_spool_only?: boolean;
  preheat_override?: 'inherit' | 'on' | 'off';
  preheat_chamber_target_override?: number | null;
  // Auto-print G-code injection
  gcode_injection?: boolean;
  label?: string | null;  // The user's own label, such as an order number (#3847)
  cost_center_id?: number | null;
  estimated_cost?: number | null;
}

export interface PrintQueueBulkUpdateResponse {
  updated_count: number;
  skipped_count: number;
  message: string;
}

export interface PrintQueueDuplicateResponse {
  created_ids: number[];  // The copies, in the order asked for
  skipped_count: number;  // Jobs that got no copy
}

// MQTT Logging types
export interface MQTTLogEntry {
  timestamp: string;
  topic: string;
  direction: 'in' | 'out';
  payload: Record<string, unknown>;
}

export interface MQTTLogsResponse {
  logging_enabled: boolean;
  logs: MQTTLogEntry[];
}

// K-Profile types
export interface KProfile {
  slot_id: number;
  extruder_id: number;
  nozzle_id: string;
  nozzle_diameter: string;
  filament_id: string;
  name: string;
  k_value: string;
  n_coef: string;
  ams_id: number;
  tray_id: number;
  setting_id: string | null;
  // The one nozzle the profile was measured on, where the printer files it per
  // nozzle (a hotend rack): 16 + rack position, and that hotend's serial.
  nozzle_pos?: number | null;
  nozzle_sn?: string | null;
}

export interface KProfileCreate {
  slot_id?: number;  // Storage slot, 0 for new profiles
  extruder_id?: number;
  nozzle_id: string;
  nozzle_diameter: string;
  filament_id: string;
  name: string;
  k_value: string;
  n_coef?: string;
  ams_id?: number;
  tray_id?: number;
  setting_id?: string | null;
  nozzle_pos?: number | null;
  nozzle_sn?: string | null;
}

export interface KProfileDelete {
  slot_id: number;  // cali_idx - calibration index to delete
  extruder_id: number;
  nozzle_id: string;  // e.g., "HH00-0.4"
  nozzle_diameter: string;  // e.g., "0.4"
  filament_id: string;  // Bambu filament identifier
  setting_id?: string | null;  // Setting ID (for X1C series)
  nozzle_pos?: number | null;
  nozzle_sn?: string | null;
}

export interface KProfilesResponse {
  profiles: KProfile[];
  nozzle_diameter: string;
}

export interface KProfileNote {
  setting_id: string;
  note: string;
}

export interface KProfileNotesResponse {
  notes: Record<string, string>;  // setting_id -> note
}

// Slot Preset Mapping
export interface SlotPresetMapping {
  ams_id: number;
  tray_id: number;
  preset_id: string;
  preset_name: string;
  // Filament id the slot was configured with alongside this preset; null for
  // rows that predate it or whose writer did not know it (#3216).
  tray_info_idx?: string | null;
}

// Filament types
export interface Filament {
  id: number;
  name: string;
  type: string;  // PLA, PETG, ABS, etc.
  brand: string | null;
  color: string | null;
  color_hex: string | null;
  cost_per_kg: number;
  spool_weight_g: number;
  currency: string;
  density: number | null;
  print_temp_min: number | null;
  print_temp_max: number | null;
  bed_temp_min: number | null;
  bed_temp_max: number | null;
  created_at: string;
  updated_at: string;
}

// Notification Provider types
export type ProviderType = 'callmebot' | 'ntfy' | 'pushover' | 'telegram' | 'email' | 'discord' | 'webhook' | 'homeassistant' | 'bark' | 'gotify' | 'notify';
// How a Telegram provider collects the outcome verdict (#3046)
export type TelegramVerdictMode = 'buttons' | 'reactions' | 'both';

// Events that can carry a camera snapshot; a provider can skip it per event (#2877).
export type NotificationPhotoEvent =
  | 'print_start'
  | 'print_complete'
  | 'print_failed'
  | 'print_stopped'
  | 'print_progress'
  | 'first_layer_complete'
  | 'printer_error'
  | 'ai_failure_detection'
  | 'plate_not_empty'
  | 'print_confirm_request';

export interface NotificationProvider {
  id: number;
  name: string;
  provider_type: ProviderType;
  enabled: boolean;
  config: Record<string, unknown>;
  attach_photo: boolean;
  photo_skip_events: NotificationPhotoEvent[];
  // Print lifecycle events
  on_print_start: boolean;
  on_print_complete: boolean;
  on_print_failed: boolean;
  on_print_stopped: boolean;
  on_print_progress: boolean;
  on_print_missing_spool_assignment: boolean;
  on_billing_charge_failed: boolean;
  // Printer status events
  on_printer_offline: boolean;
  on_printer_error: boolean;
  on_ai_failure_detection: boolean;
  on_filament_low: boolean;
  on_maintenance_due: boolean;
  // AMS environmental alarms (regular AMS)
  on_ams_humidity_high: boolean;
  on_ams_temperature_high: boolean;
  on_ams_drying_complete: boolean;
  on_ams_drying_suspended: boolean;
  // AMS-HT environmental alarms
  on_ams_ht_humidity_high: boolean;
  on_ams_ht_temperature_high: boolean;
  // Build plate detection
  on_plate_not_empty: boolean;
  on_plate_clear_required: boolean;
  on_plate_changer_empty: boolean;
  // Post-print outcome confirmation (#1898)
  on_print_confirm_request: boolean;
  on_filament_out_of_stock: boolean;
  telegram_verdict_mode: TelegramVerdictMode;
  // Bed cooled
  on_bed_cooled: boolean;
  on_ha_sensor_alert: boolean;
  on_location_ha_sensor_alert: boolean;
  // First layer complete
  on_first_layer_complete: boolean;
  on_print_pause_upcoming: boolean;
  on_print_paused: boolean;
  on_app_message: boolean;
  // Inventory stock alerts
  on_stock_reorder_alert: boolean;
  on_stock_break_alert: boolean;
  // Print queue events
  on_queue_job_added: boolean;
  on_queue_job_assigned: boolean;
  on_queue_job_started: boolean;
  on_queue_job_waiting: boolean;
  on_queue_job_skipped: boolean;
  on_queue_job_failed: boolean;
  on_queue_completed: boolean;
  // Quiet hours
  quiet_hours_enabled: boolean;
  quiet_hours_start: string | null;
  quiet_hours_end: string | null;
  // Daily digest
  daily_digest_enabled: boolean;
  daily_digest_time: string | null;
  // Printer filter
  printer_id: number | null;
  // Status tracking
  last_success: string | null;
  last_error: string | null;
  last_error_at: string | null;
  // Timestamps
  created_at: string;
  updated_at: string;
}

export interface NotificationProviderCreate {
  name: string;
  provider_type: ProviderType;
  enabled?: boolean;
  config: Record<string, unknown>;
  attach_photo?: boolean;
  photo_skip_events?: NotificationPhotoEvent[];
  // Print lifecycle events
  on_print_start?: boolean;
  on_print_complete?: boolean;
  on_print_failed?: boolean;
  on_print_stopped?: boolean;
  on_print_progress?: boolean;
  on_print_missing_spool_assignment?: boolean;
  on_billing_charge_failed?: boolean;
  // Printer status events
  on_printer_offline?: boolean;
  on_printer_error?: boolean;
  on_ai_failure_detection?: boolean;
  on_filament_low?: boolean;
  on_maintenance_due?: boolean;
  // AMS environmental alarms (regular AMS)
  on_ams_humidity_high?: boolean;
  on_ams_temperature_high?: boolean;
  on_ams_drying_complete?: boolean;
  on_ams_drying_suspended?: boolean;
  // AMS-HT environmental alarms
  on_ams_ht_humidity_high?: boolean;
  on_ams_ht_temperature_high?: boolean;
  // Build plate detection
  on_plate_not_empty?: boolean;
  on_plate_clear_required?: boolean;
  on_plate_changer_empty?: boolean;
  // Post-print outcome confirmation (#1898)
  on_print_confirm_request?: boolean;
  on_filament_out_of_stock?: boolean;
  telegram_verdict_mode?: TelegramVerdictMode;
  // Bed cooled
  on_bed_cooled?: boolean;
  on_ha_sensor_alert?: boolean;
  on_location_ha_sensor_alert?: boolean;
  // First layer complete
  on_first_layer_complete?: boolean;
  on_print_pause_upcoming?: boolean;
  on_print_paused?: boolean;
  on_app_message?: boolean;
  // Inventory stock alerts
  on_stock_reorder_alert?: boolean;
  on_stock_break_alert?: boolean;
  // Print queue events
  on_queue_job_added?: boolean;
  on_queue_job_assigned?: boolean;
  on_queue_job_started?: boolean;
  on_queue_job_waiting?: boolean;
  on_queue_job_skipped?: boolean;
  on_queue_job_failed?: boolean;
  on_queue_completed?: boolean;
  // Quiet hours
  quiet_hours_enabled?: boolean;
  quiet_hours_start?: string | null;
  quiet_hours_end?: string | null;
  // Daily digest
  daily_digest_enabled?: boolean;
  daily_digest_time?: string | null;
  // Printer filter
  printer_id?: number | null;
}

export interface NotificationProviderUpdate {
  name?: string;
  provider_type?: ProviderType;
  enabled?: boolean;
  config?: Record<string, unknown>;
  attach_photo?: boolean;
  photo_skip_events?: NotificationPhotoEvent[];
  // Print lifecycle events
  on_print_start?: boolean;
  on_print_complete?: boolean;
  on_print_failed?: boolean;
  on_print_stopped?: boolean;
  on_print_progress?: boolean;
  on_print_missing_spool_assignment?: boolean;
  on_billing_charge_failed?: boolean;
  // Printer status events
  on_printer_offline?: boolean;
  on_printer_error?: boolean;
  on_ai_failure_detection?: boolean;
  on_filament_low?: boolean;
  on_maintenance_due?: boolean;
  // AMS environmental alarms (regular AMS)
  on_ams_humidity_high?: boolean;
  on_ams_temperature_high?: boolean;
  on_ams_drying_complete?: boolean;
  on_ams_drying_suspended?: boolean;
  // AMS-HT environmental alarms
  on_ams_ht_humidity_high?: boolean;
  on_ams_ht_temperature_high?: boolean;
  // Build plate detection
  on_plate_not_empty?: boolean;
  on_plate_clear_required?: boolean;
  on_plate_changer_empty?: boolean;
  // Post-print outcome confirmation (#1898)
  on_print_confirm_request?: boolean;
  on_filament_out_of_stock?: boolean;
  telegram_verdict_mode?: TelegramVerdictMode;
  // Bed cooled
  on_bed_cooled?: boolean;
  on_ha_sensor_alert?: boolean;
  on_location_ha_sensor_alert?: boolean;
  // First layer complete
  on_first_layer_complete?: boolean;
  on_print_pause_upcoming?: boolean;
  on_print_paused?: boolean;
  on_app_message?: boolean;
  // Inventory stock alerts
  on_stock_reorder_alert?: boolean;
  on_stock_break_alert?: boolean;
  // Print queue events
  on_queue_job_added?: boolean;
  on_queue_job_assigned?: boolean;
  on_queue_job_started?: boolean;
  on_queue_job_waiting?: boolean;
  on_queue_job_skipped?: boolean;
  on_queue_job_failed?: boolean;
  on_queue_completed?: boolean;
  // Quiet hours
  quiet_hours_enabled?: boolean;
  quiet_hours_start?: string | null;
  quiet_hours_end?: string | null;
  // Daily digest
  daily_digest_enabled?: boolean;
  daily_digest_time?: string | null;
  // Printer filter
  printer_id?: number | null;
}

// GitHub Backup types
export type ScheduleType = 'hourly' | 'daily' | 'weekly';
export type GitProviderType = 'github' | 'gitea' | 'forgejo' | 'gitlab';

/** How many cloud accounts a backup would collect presets from. Counts only —
 *  with auth enabled the accounts belong to individual users, so the backup
 *  administrator sees how many, never whose. */
export interface CloudAccountCounts {
  bambu: number;
  orca: number;
}

export interface GitHubBackupConfig {
  id: number;
  repository_url: string;
  has_token: boolean;
  branch: string;
  provider: GitProviderType;
  allow_insecure_http: boolean;
  schedule_enabled: boolean;
  schedule_type: ScheduleType;
  backup_kprofiles: boolean;
  backup_cloud_profiles: boolean;
  backup_settings: boolean;
  backup_spools: boolean;
  backup_archives: boolean;
  enabled: boolean;
  last_backup_at: string | null;
  last_backup_status: string | null;
  last_backup_message: string | null;
  last_backup_commit_sha: string | null;
  next_scheduled_run: string | null;
  created_at: string;
  updated_at: string;
}

export interface GitHubBackupConfigCreate {
  repository_url: string;
  access_token: string;
  branch?: string;
  provider?: GitProviderType;
  allow_insecure_http?: boolean;
  schedule_enabled?: boolean;
  schedule_type?: ScheduleType;
  backup_kprofiles?: boolean;
  backup_cloud_profiles?: boolean;
  backup_settings?: boolean;
  backup_spools?: boolean;
  backup_archives?: boolean;
  enabled?: boolean;
}

export interface GitHubBackupLog {
  id: number;
  config_id: number;
  started_at: string;
  completed_at: string | null;
  status: string;
  trigger: string;
  commit_sha: string | null;
  files_changed: number;
  error_message: string | null;
}

export interface GitHubBackupStatus {
  configured: boolean;
  enabled: boolean;
  is_running: boolean;
  restore_running: boolean;
  progress: string | null;
  last_backup_at: string | null;
  last_backup_status: string | null;
  next_scheduled_run: string | null;
}

// Restore from a Git backup (#2656). Cloud profiles are absent deliberately —
// the backup collector never writes them, so there is nothing to restore.
export type RestoreCategory = 'kprofiles' | 'settings' | 'spools' | 'archives';

export interface GitHubCommitInfo {
  sha: string;
  message: string;
  author: string;
  date: string;
}

export interface GitHubCommitListResponse {
  success: boolean;
  message: string;
  branch: string;
  commits: GitHubCommitInfo[];
}

/**
 * Values the server interpolates into a translated note or preview detail.
 * Kept to strings and numbers on purpose — anything richer would have to be
 * formatted server-side and could not be translated.
 */
export type GitHubRestoreParams = Record<string, string | number>;

export interface GitHubRestorePreviewCategory {
  category: RestoreCategory;
  available: boolean;
  item_count: number;
  /** English rendering. Used as i18next's defaultValue, never shown on its own. */
  detail: string | null;
  /** Key under backup.restoreFromGit.details, or null when there is no caveat. */
  detail_code: string | null;
  detail_params: GitHubRestoreParams;
}

export interface GitHubRestorePreview {
  success: boolean;
  message: string;
  ref: string;
  commit: GitHubCommitInfo | null;
  metadata_version: string | null;
  categories: GitHubRestorePreviewCategory[];
}

export interface GitHubRestoreRequest {
  ref?: string;
  categories: RestoreCategory[];
  overwrite_existing?: boolean;
}

/**
 * One tally note, as a translation code plus its parameters (#2656).
 *
 * Same contract as {@link LocalBackupPathCheck} one card down: the server picks
 * the code and supplies typed params, and the client renders
 * ``t(`backup.restoreFromGit.notes.${code}`, { ...params, defaultValue: message })``.
 * A code the client does not know yet falls back to the English `message`
 * rather than showing the raw key.
 */
export interface GitHubRestoreNote {
  code: string;
  params: GitHubRestoreParams;
  message: string;
}

export interface GitHubRestoreCategoryResult {
  restored: number;
  skipped: number;
  failed: number;
  notes: GitHubRestoreNote[];
}

export interface GitHubRestoreResponse {
  success: boolean;
  message: string;
  log_id: number | null;
  ref: string | null;
  results: Record<string, GitHubRestoreCategoryResult>;
}

export interface LocalBackupStatus {
  enabled: boolean;
  schedule: string;
  time: string;
  retention: number;
  path: string;
  default_path: string;
  is_running: boolean;
  last_backup_at: string | null;
  last_status: string | null;
  last_message: string | null;
  /** Files the last backup could not copy; last_status is 'warning' then. */
  last_missing_files: number;
  next_run: string | null;
  timezone: string;
}

export interface LocalBackupFile {
  filename: string;
  size: number;
  created_at: string;
}

/** Result of writing a probe file into the configured backup directory (#2544). */
export interface LocalBackupPathCheck {
  writable: boolean;
  path: string;
  /** 'ok' | 'sandboxed' | 'read_only' | 'permission_denied' | 'no_space' | 'not_a_directory' | 'missing' | 'error' */
  code: string;
  /** Raw OS error, shown as-is under the translated explanation. */
  detail: string | null;
  /** Copy-pasteable fix (systemd drop-in, compose snippet) — not translated. */
  remedy: string | null;
  message: string;
  /** 'container_ephemeral' — writable, but the backups die with the container. */
  warning: string | null;
}

export interface ObicoDetectionEvent {
  printer_id: number;
  task_name: string;
  timestamp: string;
  current_p: number;
  score: number;
  class: 'safe' | 'warning' | 'failure';
  detections: number;
}

export interface ObicoStatus {
  is_running: boolean;
  last_error: string | null;
  // error_code 'camera_not_live': paused while the other camera is live (#3870)
  per_printer: Record<string, { class: string; frame_count: number; score: number; error?: string | null; error_code?: string | null }>;
  thresholds: { low: number; high: number; pause?: number };
  history: ObicoDetectionEvent[];
  enabled: boolean;
  ml_url: string;
  sensitivity: 'low' | 'medium' | 'high';
  action: 'notify' | 'pause' | 'pause_and_off';
  poll_interval: number;
  external_url_configured: boolean;
}

// Lightweight subset served under printers:read for the printer-card badge (#1546)
export interface ObicoPrinterStatus {
  enabled: boolean;
  // null = all printers are monitored
  monitored_printers: number[] | null;
  // error_code 'camera_not_live': paused while the other camera is live (#3870)
  per_printer: Record<string, { class: string; frame_count: number; score: number; error?: string | null; error_code?: string | null }>;
  // null = no error, or the viewer lacks settings:read (error strings can embed config URLs)
  last_error: string | null;
}

export interface ObicoTestConnection {
  ok: boolean;
  status_code: number | null;
  body: string | null;
  error: string | null;
  // Whether the ML API accepted the token. null = not determined (the health
  // check failed first, or the token probe itself errored).
  auth_ok: boolean | null;
}

// How sure Gadget must be before suggesting a warning or pause (API levels 1-5).
export type OctoEverywhereConfidence = 'lowest' | 'low' | 'medium' | 'high' | 'highest';

export interface OctoEverywhereDetection {
  class: 'safe' | 'warning' | 'failure' | 'error' | 'unknown';
  print_quality: number | null;
  frame_count: number;
  error?: string | null;
  error_code: string | null;
}

export interface OctoEverywhereDetectionEvent {
  timestamp: string;
  printer_id: number;
  class: OctoEverywhereDetection['class'];
  print_quality: number | null;
}

export interface OctoEverywhereStatus {
  enabled: boolean;
  api_key_configured: boolean;
  confidence: OctoEverywhereConfidence;
  action: 'notify' | 'pause' | 'pause_and_off';
  poll_interval: number;
  is_running: boolean;
  last_error: string | null;
  last_error_code: string | null;
  per_printer: Record<string, OctoEverywhereDetection>;
  history: OctoEverywhereDetectionEvent[];
  notifications: { configured: boolean; uncovered_printers: number[] };
}

export interface OctoEverywherePrinterStatus {
  enabled: boolean;
  // null = all printers are monitored
  monitored_printers: number[] | null;
  per_printer: Record<string, OctoEverywhereDetection>;
  last_error: string | null;
  last_error_code: string | null;
}

export interface OctoEverywhereTestConnection {
  ok: boolean;
  status_code: number | null;
  error: string | null;
  error_code: string | null;
}

export interface GitHubTestConnectionResponse {
  success: boolean;
  message: string;
  repo_name: string | null;
  permissions: Record<string, boolean> | null;
  // true = confirmed private, false = confirmed public/internal,
  // null = could not determine. Backend rejects save unless true.
  is_private: boolean | null;
}

export interface GitHubBackupTriggerResponse {
  success: boolean;
  message: string;
  log_id: number | null;
  commit_sha: string | null;
  files_changed: number;
}

export interface NotificationTestRequest {
  provider_type: ProviderType;
  config: Record<string, unknown>;
  attach_photo?: boolean;
  /** The saved provider being edited: its stored secrets fill in the placeholders. */
  provider_id?: number;
}

export interface NotificationTestResponse {
  success: boolean;
  message: string;
}

// Provider-specific config types for reference
export interface CallMeBotConfig {
  phone: string;
  apikey: string;
}

export interface NtfyConfig {
  server?: string;
  topic: string;
  auth_token?: string | null;
}

export interface PushoverConfig {
  user_key: string;
  app_token: string;
  priority?: number;
}

export interface NotifyConfig {
  device_id: string;
  token: string;
  icon_url?: string;
  group_type?: string;
  live_activities?: boolean;
  lock_screen_widgets?: boolean;
  live_activity_privacy?: boolean;
  live_activity_stage?: boolean;
  live_activity_style?: 'bar' | 'segments' | 'none';
  live_activity_metrics?: ('progress' | 'eta' | 'layers' | 'nozzle' | 'bed' | 'chamber')[];
  live_activity_button_url?: string;
  live_activity_symbol?: string;
  live_activity_tint?: string;
  time_sensitive?: boolean;
}

export interface TelegramConfig {
  bot_token: string;
  chat_id: string;
}

export interface EmailConfig {
  smtp_server: string;
  smtp_port?: number;
  username: string;
  password: string;
  from_email: string;
  to_email: string;
  use_tls?: boolean;
}

// Notification Template types
export interface NotificationTemplate {
  id: number;
  event_type: string;
  name: string;
  title_template: string;
  body_template: string;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

export interface NotificationTemplateUpdate {
  title_template?: string;
  body_template?: string;
}

export interface EventVariablesResponse {
  event_type: string;
  event_name: string;
  variables: string[];
  supports_photo: boolean;
}

export interface TemplatePreviewRequest {
  event_type: string;
  title_template: string;
  body_template: string;
}

export interface TemplatePreviewResponse {
  title: string;
  body: string;
}

// Notification Log types
export interface NotificationLogEntry {
  id: number;
  provider_id: number;
  provider_name: string | null;
  provider_type: string | null;
  event_type: string;
  title: string;
  message: string;
  success: boolean;
  error_message: string | null;
  printer_id: number | null;
  printer_name: string | null;
  created_at: string;
}

export interface NotificationLogStats {
  total: number;
  success_count: number;
  failure_count: number;
  by_event_type: Record<string, number>;
  by_provider: Record<string, number>;
}

// Spoolman types
export interface SpoolmanStatus {
  enabled: boolean;
  connected: boolean;
  url: string | null;
  native_tags?: boolean;  // Spoolman 0.27+ links tags natively
}

export interface SpoolmanTagMigrationReport {
  dry_run: boolean;
  moved: number[];
  already: number;
  slot_ids: number;
  conflicts: Array<{ spool_id: number; tag: string; holder: number }>;  // holder -1: a filament holds the tag
}

export interface SkippedSpool {
  location: string;
  reason: string;
  filament_type: string | null;
  color: string | null;
}

export interface SpoolmanSyncResult {
  success: boolean;
  synced_count: number;
  skipped_count: number;
  skipped: SkippedSpool[];
  errors: string[];
}

export interface UnlinkedSpool {
  id: number;
  filament_name: string | null;
  filament_vendor: string | null;
  filament_material: string | null;
  filament_color_hex: string | null;
  remaining_weight: number | null;
  location: string | null;
}

export interface LinkedSpoolInfo {
  id: number;
  remaining_weight: number | null;
  filament_weight: number | null;
}

export interface LinkedSpoolsMap {
  linked: Record<string, LinkedSpoolInfo>; // tag (uppercase) -> spool info
}

export interface SpoolmanVendor {
  id: number;
  name: string;
}

export interface SpoolmanFilamentEntry {
  id: number;
  name: string;
  material: string | null;
  color_hex: string | null;
  color_name: string | null;
  weight: number | null;
  spool_weight: number | null;
  vendor: SpoolmanVendor | null;
}

// Inventory types
// Label printing (#809). Mirror of backend.app.services.label_renderer.TemplateName.
export type SpoolLabelTemplate =
  | 'ams_holder_74x33'
  | 'ams_holder_75x55'
  | 'box_40x30'
  | 'box_62x29'
  | 'dymo_11352'
  | 'dymo_99012'
  | 'avery_5160'
  | 'avery_l7160';

// Mirror of backend.app.services.label_renderer.LabelField, in print order (#2981).
export const SPOOL_LABEL_FIELDS = [
  'brand',
  'material',
  'hex',
  'name',
  'location',
  'material_number',
  'temps',
  'weight',
  'note',
  'added',
  'qr',
  'spool_id',
] as const;
export type SpoolLabelField = (typeof SPOOL_LABEL_FIELDS)[number];
// Mirror of DEFAULT_LABEL_FIELDS: what a label carried before fields were selectable.
export const DEFAULT_SPOOL_LABEL_FIELDS: SpoolLabelField[] = [
  'brand',
  'material',
  'hex',
  'name',
  'location',
  'qr',
  'spool_id',
];

// A sheet of identical labels in a grid, in millimetres (#3296). Mirror of
// backend.app.schemas.label_template.SheetLayoutSpec.
export type LabelPageSize = 'a4' | 'letter' | '4x6';
export interface LabelSheetLayout {
  page: LabelPageSize;
  label_w_mm: number;
  label_h_mm: number;
  cols: number;
  rows: number;
  top_mm: number;
  left_mm: number;
  col_gap_mm: number;
  row_gap_mm: number;
}

// A custom sheet saved under a name, shared by everyone on the install.
export interface SavedLabelTemplate {
  id: number;
  name: string;
  layout: LabelSheetLayout;
  created_at: string;
  updated_at: string;
}

// A built-in template, or "custom" with the sheet itself in ``layout``.
export type SpoolLabelRequestTemplate = SpoolLabelTemplate | 'custom' | 'roll';

// Continuous label-printer tape cut to a length (#3612). Mirror of
// backend RollSpec: length_mm is 20..200.
export const ROLL_MIN_LENGTH_MM = 20;
export const ROLL_MAX_LENGTH_MM = 200;
export const DEFAULT_ROLL_LENGTH_MM = 40;
// Caps the server puts on one print request: labels, and metres of tape as
// labels x length. Mirror of backend MAX_PRINT_LABELS_PER_REQUEST and
// MAX_PRINT_TAPE_MM.
export const MAX_PRINT_LABELS_PER_REQUEST = 100;
export const MAX_PRINT_TAPE_MM = 4000;
export interface LabelRollSpec {
  tape: string;
  length_mm: number;
}

export interface PrintSpoolLabelsRequest {
  spool_ids: number[];
  template: SpoolLabelRequestTemplate;
  layout?: LabelSheetLayout;
  roll?: LabelRollSpec;
  monochrome: boolean;
  starting_position: number;
  fields?: SpoolLabelField[];
  format?: 'pdf' | 'png';
  dpi?: 203 | 300 | 600;
}

// Direct print: the download body without output format, resolution and
// starting position (a roll has no sheet positions) (#3612).
export type DirectPrintLabelsRequest = Omit<PrintSpoolLabelsRequest, 'format' | 'dpi' | 'starting_position'>;

// A print request is accepted as a job (202) that the backend works off in
// the background; GET /labels/print-jobs/{id} reports how far it is.
export interface LabelPrintJobAccepted {
  job_id: string;
  total: number;
}

export type LabelPrintJobState = 'queued' | 'printing' | 'done' | 'failed';

export interface LabelPrintJob {
  job_id: string;
  state: LabelPrintJobState;
  printed: number;
  total: number;
  error: string | null;
}

export interface LabelPrinterTestRequest {
  type: LabelPrinterType;
  host: string;
  model: LabelPrinterModel;
  tape: LabelPrinterTape;
}

export interface LabelPrinterTestResult {
  status: { media_width_mm: number | null; media_type: string | null; errors: string[] } | null;
}

export interface PreviewSpoolLabelRequest {
  spool_id: number;
  template: SpoolLabelRequestTemplate;
  layout?: LabelSheetLayout;
  roll?: LabelRollSpec;
  monochrome: boolean;
  fields: SpoolLabelField[];
  // Of the PNG export this previews; omitted for a PDF.
  dpi?: 203 | 300 | 600;
  // A direct print is previewed: the server then uses the label printer's dpi.
  print?: boolean;
}

// Mirror of backend.app.services.project_label_renderer.ProjectLabelField, in
// print order (#3655).
export const PROJECT_LABEL_FIELDS = [
  'parent',
  'name',
  'note',
  'parts',
  'due_date',
  'printed',
  'color',
  'qr',
  'quantity',
  'project_id',
] as const;
export type ProjectLabelField = (typeof PROJECT_LABEL_FIELDS)[number];
// Mirror of DEFAULT_PROJECT_LABEL_FIELDS: what a bag label needs.
export const DEFAULT_PROJECT_LABEL_FIELDS: ProjectLabelField[] = [
  'name',
  'note',
  'due_date',
  'color',
  'qr',
  'quantity',
];

// One project label: the project, and what was typed for this bag.
export interface ProjectLabelItem {
  project_id: number;
  quantity?: number | null;
  note?: string | null;
}

interface ProjectLabelOptions {
  template: SpoolLabelRequestTemplate;
  layout?: LabelSheetLayout | null;
  roll?: LabelRollSpec;
  monochrome?: boolean;
  fields?: ProjectLabelField[] | null;
}

export interface PrintProjectLabelsRequest extends ProjectLabelOptions {
  items: ProjectLabelItem[];
  starting_position?: number;
  format?: 'pdf' | 'png';
  dpi?: 203 | 300 | 600;
}

export type PreviewProjectLabelRequest = ProjectLabelItem & ProjectLabelOptions;

// Direct print of project labels (#3612): the download body without output
// format, resolution and starting position, like DirectPrintLabelsRequest.
export type DirectPrintProjectLabelsRequest = Omit<PrintProjectLabelsRequest, 'format' | 'dpi' | 'starting_position'>;

export interface InventorySpool {
  id: number;
  material: string;
  subtype: string | null;
  color_name: string | null;
  // True when color_name was synthesised from subtype because Spoolman has no
  // stored value (Spoolman-backed inventory only). The edit form uses this to
  // leave the input blank, so the user doesn't round-trip the synth value
  // back to Spoolman as if it were a real user-set color_name (#1319).
  color_name_is_synthesized?: boolean;
  rgba: string | null;
  // Multi-colour gradient stops (#1154): comma-separated 6/8-char hex.
  extra_colors: string | null;
  // Visual effect overlay: sparkle | wood | marble | glow | matte.
  effect_type: string | null;
  brand: string | null;
  label_weight: number;
  core_weight: number;
  // Spoolman-backed inventory only: true when the spool has no tare of its
  // own and core_weight is the filament type's. Absent for local spools (#2908).
  core_weight_is_inherited?: boolean;
  core_weight_catalog_id: number | null;
  weight_used: number;
  // Anchor for the resettable "Total Consumed" display (#1390). The
  // counter shown on the Inventory page is `weight_used - weight_used_baseline`;
  // remaining is still `label_weight - weight_used`, so "Reset usage to 0"
  // zeroes the counter without disturbing remaining. Optional for back-compat
  // with rows from a pre-migration DB snapshot — default to 0.
  weight_used_baseline?: number;
  slicer_filament: string | null;
  slicer_filament_name: string | null;
  nozzle_temp_min: number | null;
  nozzle_temp_max: number | null;
  note: string | null;
  added_full: boolean | null;
  last_used: string | null;
  // Spoolman mode: when the spool was first printed with (#3407).
  first_used?: string | null;
  // Last drying (#2863): stamped when an AMS drying run of at least half its
  // length ends, or set by hand. Temperature and hours are null when unknown.
  last_dried_at?: string | null;
  last_dried_temp?: number | null;
  last_dried_hours?: number | null;
  encode_time: string | null;
  tag_uid: string | null;
  tray_uuid: string | null;
  data_origin: string | null;
  tag_type: string | null;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
  cost_per_kg: number | null;
  // Spoolman mode: what prints are charged per kg, the spool's own price or
  // else its filament's. Display only; the form edits cost_per_kg.
  effective_cost_per_kg?: number | null;
  last_scale_weight: number | null;
  last_weighed_at: string | null;
  // User-defined category + per-spool low-stock threshold override (#729).
  category: string | null;
  low_stock_threshold_pct: number | null;
  // Internal material / article number (#2870) — the purchasing identifier
  // shared by all spools of the same product.
  material_number: string | null;
  k_profiles?: SpoolKProfile[];
  storage_location?: string | null;
  location_id?: number | null;
  // Supplier assignments (#2988). Absent in Spoolman mode — Spoolman's
  // vendor is the manufacturer, not the seller, so there is no mapping.
  suppliers?: SpoolSupplierLink[];
}

// ── Suppliers (#2988) ──────────────────────────────────────────────────────

/** Where filament is bought — distinct from brand (who made it). */
export interface Supplier {
  id: number;
  name: string;
  website: string | null;
  customer_number: string | null;
  note: string | null;
  /** Spools referencing this supplier; a referenced supplier cannot be deleted. */
  spool_count: number;
  created_at: string;
  updated_at: string;
}

export interface SupplierInput {
  name: string;
  website?: string | null;
  customer_number?: string | null;
  note?: string | null;
}

/** One spool-to-supplier assignment as written by the spool dialog. */
export interface SpoolSupplierLinkInput {
  supplier_id: number;
  /** The supplier's own article number — NOT the internal material number. */
  supplier_article_number?: string | null;
  /** Quoted price for comparison — never the cost basis (spool.cost_per_kg). */
  quoted_price_per_kg?: number | null;
  /** Marks where this concrete spool was actually bought. */
  is_purchase_source?: boolean;
}

export interface SpoolSupplierLink {
  id: number;
  supplier_id: number;
  supplier_name: string;
  supplier_article_number: string | null;
  quoted_price_per_kg: number | null;
  is_purchase_source: boolean;
}

/** Per-supplier inventory aggregate (#2988), purchase-source spools only. */
export interface SupplierStats {
  supplier_id: number;
  supplier_name: string;
  spool_count: number;
  remaining_g: number;
  consumed_g: number;
  cost: number;
}

/** Per-material-number inventory aggregate (#2870). */
export interface MaterialNumberStats {
  material_number: string;
  spool_count: number;
  remaining_g: number;
  consumed_g: number;
  cost: number;
}

export interface SpoolmanBulkCreateResult {
  created: InventorySpool[];
  requested_count: number;
  failed_count: number;
}

// ── CSV import/export (#1576) ──────────────────────────────────────────────
/** One row's outcome from the import preview / real import. */
export interface CsvImportRow {
  row_number: number;
  status: 'valid' | 'error' | 'skipped';
  /** The id the spool is created with (#3520); null gets the next free one. */
  keeps_id?: number | null;
  reason: string | null;
  material: string | null;
  brand: string | null;
  color_name: string | null;
  rgba: string | null;
  /** rgba/extra_colors/effect_type were filled from the Color Catalog. */
  resolved_color: boolean;
  /** The catalog match came from a different material's variant (no exact
   *  material match). Shown as a warning in the preview. */
  cross_material_color: boolean;
  /** An active spool with the same material+brand+color already exists.
   *  Informational only — the import still creates the row. */
  duplicate_of_existing: boolean;
}

/** Dry-run preview: per-row classification, no rows written. */
export interface CsvImportPreview {
  columns: string[];
  total: number;
  valid_count: number;
  error_count: number;
  skipped_count: number;
  rows: CsvImportRow[];
  warnings: string[];
}

/** Summary returned after a real (non-dry-run) import. */
export interface CsvImportResult {
  created: number;
  skipped: number;
  errors: number;
  error_rows: CsvImportRow[];
}

export interface SpoolUsageRecord {
  id: number;
  // null: the spool was deleted, its usage kept
  spool_id: number | null;
  // Spoolman mode: the Spoolman spool charged (#3407); spool_id is null then.
  spoolman_spool_id?: number | null;
  printer_id: number | null;
  print_name: string | null;
  weight_used: number;
  percent_used: number;
  status: string;
  cost: number | null;
  created_at: string;
}

export interface SpoolKProfile {
  id: number;
  spool_id: number;
  printer_id: number;
  extruder: number;
  nozzle_diameter: string;
  nozzle_type: string | null;
  /** The rack hotend the profile is for (16 + rack position); null off a rack printer. */
  nozzle_pos?: number | null;
  k_value: number;
  name: string | null;
  cali_idx: number | null;
  setting_id: string | null;
  created_at: string;
}

export interface SpoolKProfileInput {
  printer_id: number;
  extruder?: number;
  nozzle_diameter?: string;
  nozzle_type?: string | null;
  nozzle_pos?: number | null;
  k_value: number;
  name?: string | null;
  cali_idx?: number | null;
  setting_id?: string | null;
}

/**
 * One per-printer-model override of a spool's slicer filament preset.
 *
 * A cloud or Orca preset is bound to a printer model ("@BBL X1C"), so the
 * spool's single `slicer_filament` is wrong as soon as the spool is used on a
 * second model. `nozzle_diameter` is "" for the model's own default and a bare
 * decimal ("0.2") for a per-hotend exception; the backend resolves
 * exact (model, diameter) -> (model, "") -> the spool's own preset.
 */
export interface SlotSpoolDefaults {
  slicer_filament: string | null;
  slicer_filament_name: string | null;
  cali_idx: number | null;
  k_value: number | null;
  profile_name: string | null;
  extruder: number | null;
  nozzle_diameter: string;
}

export interface SpoolFilamentPresetInput {
  printer_model: string;
  nozzle_diameter: string;
  slicer_filament: string | null;
  slicer_filament_name: string | null;
}

// The nozzle range a spool's slicer preset carries (#3769).
export interface PresetNozzleRange {
  nozzle_temp_min: number | null;
  nozzle_temp_max: number | null;
  source: 'local' | 'cloud' | 'system' | null;
}

export interface SpoolFilamentPreset extends SpoolFilamentPresetInput {
  id: number;
  spool_id: number;
  created_at: string;
}

/**
 * What a new spool of one product starts with (#1326): the slicer preset, the
 * per-model preset overrides and the K profiles. `color_name` "" is the
 * default for every colour of the product; one with a colour wins over it per
 * preset and per hotend. Shared by both inventory modes.
 */
export interface ProfileDefaultKey {
  brand: string;
  material: string;
  subtype: string;
  color_name: string;
}

export interface ProfileDefaultInput extends ProfileDefaultKey {
  slicer_filament: string | null;
  slicer_filament_name: string | null;
  presets: SpoolFilamentPresetInput[];
  k_profiles: SpoolKProfileInput[];
}

export interface ProfileDefault extends ProfileDefaultInput {
  id: number;
  updated_at: string;
}

/** Both levels of a product's default merged, as a create applies them. */
export interface ResolvedProfileDefault {
  slicer_filament: string | null;
  slicer_filament_name: string | null;
  presets: SpoolFilamentPresetInput[];
  k_profiles: SpoolKProfileInput[];
  default_ids: number[];
}

/** One inventory-bound AMS slot, as returned by `/printers/{id}/inventory-remain`. */
export interface SlotMaterial {
  ams_id: number;
  tray_id: number;
  global_tray_id: number;
  /** Opaque grouping key from the backend. Two slots back each other up under
   *  AMS Filament Backup only when both `material_key` and `extruder` match.
   *  Never parse it — the format belongs to the backend's identity rule. */
  material_key: string;
  remaining_g: number;
  /** 0 = right / single nozzle, 1 = left. */
  extruder: number;
  /** How the bound spool should be *named* — display only, never matched on.
   *  The printer has no brand field and reports no sub-brand for a
   *  third-party spool, so this is the only place a slot's real identity
   *  exists. Null when the binding resolves to a spool we cannot describe. */
  spool?: SlotSpoolIdentity | null;
  /** Per-kg rate a print off this spool is charged at; null when unpriced,
   *  which is charged at the default rate. Optional for an older backend. */
  cost_per_kg?: number | null;
}

/** Display identity of an inventory-bound slot. See `SlotMaterial.spool`. */
export interface SlotSpoolIdentity {
  brand: string | null;
  material: string | null;
  subtype: string | null;
  color_name: string | null;
  rgba: string | null;
  /** Comma-separated hex stops for a multi-colour spool, and the effect
   *  overlay — the two things a tray record cannot carry, so a slot swatch
   *  can be drawn the way the inventory row draws it (#3159).
   *
   *  Optional rather than required: the backend sends both keys on every
   *  binding, but a frontend running against an older one gets neither, and
   *  every reader here already falls back to a solid swatch. */
  extra_colors?: string | null;
  effect_type?: string | null;
}

export interface InventoryRemainResponse {
  /** Currently-loaded, inventory-bound slots only — drives the prefer-lowest sort. */
  inventory_remain_g: Record<string, number>;
  /** Every inventory binding on the printer, with identity + extruder side. */
  slot_materials: SlotMaterial[];
}

export interface SpoolAssignment {
  id: number;
  spool_id: number;
  printer_id: number;
  printer_name: string | null;
  ams_id: number;
  tray_id: number;
  fingerprint_color: string | null;
  fingerprint_type: string | null;
  spool?: InventorySpool | null;
  configured: boolean;
  pending_config?: boolean;  // Slot was empty at assign time; will configure on insert
  printer_offline?: boolean;  // Printer not connected; the slot is configured once it is back (#3771)
  created_at: string;
  ams_label?: string | null;  // User-defined friendly name for the AMS unit
  printer_model?: string | null;  // names a rack printer's external inputs "Ext-n" (utils/trayIds)
}

export interface FilamentSkuSettings {
  id: number;
  material: string;
  subtype: string | null;
  brand: string | null;
  color_name: string | null;
  lead_time_days: number;
  safety_margin_value: number;
  safety_margin_unit: 'days' | 'g';
  alerts_snoozed: boolean;
}

export interface ShoppingListItem {
  id: number;
  material: string;
  subtype: string | null;
  brand: string | null;
  color_name: string | null;
  quantity_spools: number;
  note: string | null;
  status: 'pending' | 'purchased' | 'received';
  purchased_at: string | null;
  added_at: string;
}

export interface ShoppingListItemCreate {
  material: string;
  subtype: string | null;
  brand: string | null;
  color_name: string | null;
  quantity_spools: number;
  note?: string | null;
}

// Update types
export interface VersionInfo {
  version: string;
  repo: string;
}

export interface UpdateCheckResult {
  update_available: boolean;
  current_version: string;
  latest_version: string | null;
  release_name?: string;
  release_notes?: string;
  release_url?: string;
  published_at?: string;
  error?: string;
  message?: string;
  is_docker?: boolean;
  is_ha_addon?: boolean;
  is_windows_installer?: boolean;
  update_method?: 'docker' | 'git' | 'ha_addon' | 'windows_installer';
  installer_download_url?: string | null;
  // Best-effort guess at the compose directory (#2664). Prefill only — the
  // value the user saved lives on AppSettings.docker_compose_dir, so clearing
  // that field falls back to this guess instead of resurrecting the old value.
  compose_dir_detected?: string | null;
}

export interface UpdateStatus {
  status: 'idle' | 'checking' | 'downloading' | 'installing' | 'complete' | 'error';
  progress: number;
  message: string;
  error: string | null;
}

// Maintenance types
// "hours" = print hours, "days" = calendar days, "prints" = number of prints,
// "grams" = grams of filament printed (#3086).
export type MaintenanceIntervalType = 'hours' | 'days' | 'prints' | 'grams';

export interface MaintenanceType {
  id: number;
  name: string;
  description: string | null;
  default_interval_hours: number;
  interval_type: MaintenanceIntervalType;  // "hours" = print hours, "days" = calendar days
  icon: string | null;
  wiki_url: string | null;  // Documentation link
  is_system: boolean;
  created_at: string;
}

export interface MaintenanceTypeCreate {
  name: string;
  description?: string | null;
  default_interval_hours?: number;
  interval_type?: MaintenanceIntervalType;
  icon?: string | null;
  wiki_url?: string | null;
}

export interface MaintenanceStatus {
  id: number;
  printer_id: number;
  printer_name: string;
  printer_model: string | null;
  maintenance_type_id: number;
  maintenance_type_name: string;
  maintenance_type_icon: string | null;
  maintenance_type_wiki_url: string | null;  // Custom wiki URL from type
  enabled: boolean;
  interval_hours: number;  // For hours type: print hours; for days type: number of days
  interval_type: MaintenanceIntervalType;
  current_hours: number;
  hours_since_maintenance: number;
  hours_until_due: number;
  days_since_maintenance: number | null;  // For days type
  days_until_due: number | null;  // For days type
  // For the counted types (#3086): prints, or grams of filament, since the
  // task was last done, and what is left of the interval.
  count_since_maintenance?: number | null;
  count_until_due?: number | null;
  is_due: boolean;
  is_warning: boolean;
  last_performed_at: string | null;
}

export interface PrinterMaintenanceOverview {
  printer_id: number;
  printer_name: string;
  printer_model: string | null;
  total_print_hours: number;
  maintenance_items: MaintenanceStatus[];
  due_count: number;
  warning_count: number;
}

// One reset in a printer's maintenance log. The names are as they were at the
// reset; the ids are null once the printer or custom task is deleted.
export interface MaintenanceLogEntry {
  id: number;
  printer_id: number | null;
  printer_name: string;
  maintenance_type_id: number | null;
  maintenance_type_name: string;
  hours_at_maintenance: number;
  notes: string | null;
  performed_by_id: number | null;
  performed_by_username: string | null;  // null when authentication was off
  performed_at: string;
}

export interface MaintenanceLogPage {
  items: MaintenanceLogEntry[];
  total: number;
}

// Must match MAINTENANCE_NOTES_MAX_LENGTH in backend/app/schemas/maintenance.py.
export const MAINTENANCE_NOTES_MAX_LENGTH = 10000;

// External Links (sidebar)
export interface ExternalLink {
  id: number;
  name: string;
  url: string;
  icon: string;
  open_in_new_tab: boolean;
  custom_icon: string | null;
  sort_order: number;
  created_at: string;
  updated_at: string;
  /** Count reported by the app the link points to, while it keeps reporting. */
  badge_count?: number | null;
}

export interface ExternalLinkCreate {
  name: string;
  url: string;
  icon: string;
  open_in_new_tab?: boolean;
}

export interface ExternalLinkUpdate {
  name?: string;
  url?: string;
  icon?: string;
  open_in_new_tab?: boolean;
}

// Finance types
export interface CostCenterSummary {
  id: number;
  name: string;
  is_private: boolean;
  owner_user_id: number | null;
  is_active: boolean;
  total_balance: number;
  total_budget: number | null;
  monthly_budget: number | null;
  budget_mode: 'none' | 'total' | 'monthly';
  budget_limit: number | null;
  budget_used: number | null;
  budget_available: number | null;
  can_print: boolean;
}

export interface CostCenterCreateRequest {
  name: string;
  total_budget?: number | null;
  monthly_budget?: number | null;
  is_active?: boolean;
}

export interface CostCenterBudgetUpdateRequest {
  total_budget?: number | null;
  monthly_budget?: number | null;
}

export interface CostCenterUpdateRequest {
  name?: string;
  is_active?: boolean;
}

export interface CostCenterMemberRequest {
  user_id: number;
  can_print?: boolean;
}

export interface CostCenterMemberResponse {
  id: number;
  cost_center_id: number;
  user_id: number;
  can_print: boolean;
  created_at: string;
}

export interface CostCenterDetail extends CostCenterSummary {
  members: CostCenterMemberResponse[];
}

export interface WalletBalance {
  user_id: number;
  balance: number;
  currency: string;
  updated_at: string | null;
}

export type WalletTransactionType = 'print_charge' | 'deposit' | 'withdraw' | 'manual_adjustment';

export interface WalletTransaction {
  id: number;
  user_id: number | null; // null once the user is deleted
  cost_center_id: number | null;
  transaction_type: WalletTransactionType;
  amount: number;
  balance_after: number | null;
  description: string | null;
  created_by_user_id: number | null;
  print_run_id: string | null;
  print_archive_id: number | null;
  print_queue_id: number | null;
  created_at: string;
}

export interface WalletTransactionListResponse {
  items: WalletTransaction[];
  total: number;
  limit: number;
  offset: number;
}

export interface WalletAdjustmentRequest {
  amount: number;
  description?: string;
  cost_center_id?: number | null;
}

export interface WalletAdjustmentResponse {
  transaction: WalletTransaction;
  balance: WalletBalance;
}

export interface TransactionEditRequest {
  user_id?: number | null;
  cost_center_id?: number | null;
  amount?: number | null;
  description?: string | null;
}

export interface ManualPrintRequest {
  user_id: number;
  cost_center_id: number;
  amount: number;
  description?: string | null;
  created_at?: string | null;
}

// Permission type - all available permissions
export type Permission =
  | 'printers:read' | 'printers:create' | 'printers:update' | 'printers:delete' | 'printers:control' | 'printers:files' | 'printers:ams_rfid' | 'printers:clear_plate'
  | 'archives:read' | 'archives:read_own' | 'archives:read_all' | 'archives:create'
  | 'archives:update_own' | 'archives:update_all' | 'archives:delete_own' | 'archives:delete_all'
  | 'archives:reprint_own' | 'archives:reprint_all' | 'archives:purge'
  | 'queue:read' | 'queue:read_own' | 'queue:read_all' | 'queue:create'
  | 'queue:update_own' | 'queue:update_all' | 'queue:delete_own' | 'queue:delete_all'
  | 'queue:reorder' | 'queue:start_unreviewed'
  | 'library:read' | 'library:read_own' | 'library:read_all' | 'library:upload'
  | 'library:update_own' | 'library:update_all' | 'library:delete_own' | 'library:delete_all'
  | 'library:purge'
  | 'projects:read' | 'projects:create' | 'projects:update' | 'projects:delete'
  | 'filaments:read' | 'filaments:create' | 'filaments:update' | 'filaments:delete'
  | 'inventory:read' | 'inventory:create' | 'inventory:update' | 'inventory:delete' | 'inventory:view_assignments'
  | 'inventory:forecast_read' | 'inventory:forecast_write'
  | 'smart_plugs:read' | 'smart_plugs:create' | 'smart_plugs:update' | 'smart_plugs:delete' | 'smart_plugs:control'
  | 'camera:view' | 'camera:view_own'
  | 'maintenance:read' | 'maintenance:create' | 'maintenance:update' | 'maintenance:delete'
  | 'kprofiles:read' | 'kprofiles:create' | 'kprofiles:update' | 'kprofiles:delete'
  | 'notifications:read' | 'notifications:create' | 'notifications:update' | 'notifications:delete' | 'notifications:user_email'
  | 'notification_templates:read' | 'notification_templates:update'
  | 'external_links:read' | 'external_links:create' | 'external_links:update' | 'external_links:delete'
  | 'discovery:scan'
  | 'firmware:read' | 'firmware:update'
  | 'ams_history:read'
  | 'cost_centers:read_own' | 'cost_centers:read_all' | 'cost_centers:modify' | 'cost_centers:create'
  | 'stats:read' | 'stats:filter_by_user'
  | 'system:read'
  | 'settings:read' | 'settings:update' | 'settings:backup' | 'settings:restore'
  | 'github:backup' | 'github:restore'
  | 'cloud:auth' | 'orca_cloud:auth' | 'threedfp:auth'
  | 'makerworld:view' | 'makerworld:import'
  | 'manyfold:view' | 'manyfold:import'
  | 'api_keys:read' | 'api_keys:create' | 'api_keys:update' | 'api_keys:delete'
  | 'users:read' | 'users:read_slim' | 'users:create' | 'users:update' | 'users:delete'
  | 'groups:read' | 'groups:create' | 'groups:update' | 'groups:delete'
  | 'pipelines:read' | 'pipelines:write' | 'pipelines:run'
  | 'websocket:connect';

// Permissions the backend only honours for admins (#3729): the user and group
// write routes also require admin status, since a non-admin holding them could
// otherwise make themselves admin. Granting them to another group does nothing.
export const ADMIN_ONLY_PERMISSIONS: ReadonlySet<Permission> = new Set<Permission>([
  'users:create', 'users:update', 'users:delete',
  'groups:create', 'groups:update', 'groups:delete',
]);

// Group types
export interface GroupBrief {
  id: number;
  name: string;
}

/** One filament rule of a group (#3522): a material type or a slicer filament id */
export interface FilamentRule {
  match: 'material' | 'filament_id';
  value: string;
}

export type FilamentRuleMode = 'allow' | 'block';

/** One restricted group's filament rules, from /auth/me (#3522) */
export interface FilamentPolicy {
  group: string;
  mode: FilamentRuleMode;
  rules: FilamentRule[];
}

export interface Group {
  id: number;
  name: string;
  description: string | null;
  permissions: Permission[];
  is_system: boolean;
  /** Members only see the printers in printer_ids plus every printer in locations (#1727) */
  restrict_printers: boolean;
  printer_ids: number[];
  /** Matched against Printer.location, so printers added there later are included */
  locations: string[];
  /** Members may only print with filaments these rules allow (#3522) */
  restrict_filaments: boolean;
  filament_rule_mode: FilamentRuleMode;
  filament_rules: FilamentRule[];
  user_count: number;
  created_at: string;
  updated_at: string;
}

export interface GroupDetail extends Group {
  users: Array<{ id: number; username: string; is_active: boolean }>;
}

export interface GroupCreate {
  name: string;
  description?: string;
  permissions: Permission[];
  restrict_printers?: boolean;
  printer_ids?: number[];
  locations?: string[];
  restrict_filaments?: boolean;
  filament_rule_mode?: FilamentRuleMode;
  filament_rules?: FilamentRule[];
}

export interface GroupUpdate {
  name?: string;
  description?: string;
  permissions?: Permission[];
  restrict_printers?: boolean;
  printer_ids?: number[];
  locations?: string[];
  restrict_filaments?: boolean;
  filament_rule_mode?: FilamentRuleMode;
  filament_rules?: FilamentRule[];
}

export interface PermissionInfo {
  value: Permission;
  label: string;
}

export interface PermissionCategory {
  name: string;
  permissions: PermissionInfo[];
}

export interface PermissionsListResponse {
  categories: PermissionCategory[];
  all_permissions: Permission[];
}

// User email notification preferences
export interface UserEmailPreferences {
  notify_print_start: boolean;
  notify_print_complete: boolean;
  notify_print_failed: boolean;
  notify_print_stopped: boolean;
}

// Auth types
export interface LoginRequest {
  username: string;
  password: string;
}

export interface LoginResponse {
  access_token?: string;
  token_type?: string;
  user?: UserResponse;
  /** Set when 2FA verification is required before a full token is issued. */
  requires_2fa?: boolean;
  pre_auth_token?: string;
  two_fa_methods?: string[];
}

export interface UserResponse {
  id: number;
  username: string;
  email?: string;
  role: string;  // Deprecated, kept for backward compatibility
  is_active: boolean;
  is_admin: boolean;  // Computed from role and group membership
  auth_source: string;  // "local" or "ldap"
  groups: GroupBrief[];
  permissions: Permission[];  // All permissions from groups
  /** null: may print with every filament (#3522) */
  filament_policies?: FilamentPolicy[] | null;
  created_at: string;
}

/**
 * Just enough to label an owner id (#1894). Backed by GET /users/slim, which
 * is readable with `users:read_slim` as well as the admin-level `users:read`
 * -- use it anywhere a screen only needs to turn a `created_by_id` into a
 * name, so operators are not forced into the full listing to get one.
 */
export interface UserSlim {
  id: number;
  username: string;
}

export interface UserCreate {
  username: string;
  password?: string;  // Optional when advanced auth is enabled
  email?: string;
  role: string;
  group_ids?: number[];
}

export interface UserUpdate {
  username?: string;
  password?: string;
  email?: string;
  role?: string;
  is_active?: boolean;
  group_ids?: number[];
}

export interface SetupRequest {
  auth_enabled: boolean;
  admin_username?: string;
  admin_password?: string;
}

export interface ForgotPasswordRequest {
  email: string;
}

export interface ForgotPasswordResponse {
  message: string;
}

export interface ResetPasswordRequest {
  user_id: number;
}

export interface ResetPasswordResponse {
  message: string;
}

export interface SMTPSettings {
  smtp_host: string;
  smtp_port: number;
  smtp_username?: string;
  smtp_password?: string;
  smtp_security: 'starttls' | 'ssl' | 'none';
  smtp_auth_enabled: boolean;
  smtp_from_email: string;
  smtp_from_name: string;
}

// 2FA / MFA interfaces
export interface TwoFAStatus {
  totp_enabled: boolean;
  email_otp_enabled: boolean;
  backup_codes_remaining: number;
}

export interface TOTPSetupResponse {
  secret: string;
  qr_code_b64: string;
  issuer: string;
}

export interface TOTPEnableResponse {
  message: string;
  backup_codes: string[];
}

export interface BackupCodesResponse {
  backup_codes: string[];
  message: string;
}

export interface TwoFAVerifyRequest {
  pre_auth_token: string;
  code: string;
  method: 'totp' | 'email' | 'backup';
}

/**
 * A URL that is known to be same-origin (a relative path starting with ``/``).
 *
 * Branded so that producers of same-origin URLs (e.g. ``api.oidcProviderIconUrl``)
 * can be distinguished from arbitrary strings at the type level.  The brand
 * is compile-time only; at runtime these are plain strings.
 *
 * Purpose: CSP-safe image sources for ``<img src=...>``. The strict
 * ``img-src 'self' data: blob:`` CSP rejects anything that isn't same-origin,
 * so callers that demand a ``SameOriginUrl`` get a compile-time guarantee
 * that no external URL slips through.
 */
export type SameOriginUrl = string & { readonly __brand: 'SameOriginUrl' };

// OIDC interfaces
/** What the unauthenticated GET /auth/oidc/providers returns (#3107): only
 *  what the login page renders. The full provider, group sync config
 *  included, needs the admin-only /auth/oidc/providers/all. */
export interface OIDCProviderPublic {
  id: number;
  name: string;
  has_icon: boolean;
  is_autologin: boolean;
}

export interface OIDCProvider {
  id: number;
  name: string;
  issuer_url: string;
  client_id: string;
  scopes: string;
  is_enabled: boolean;
  auto_create_users: boolean;
  auto_link_existing_accounts: boolean;
  email_claim: string;
  require_email_verified: boolean;
  // #3107 — group sync. Empty mapping = sync off (default).
  group_claim?: string;
  group_mapping?: Record<string, string>;
  icon_url?: string | null;
  default_group_id?: number | null;
  // True when the backend has cached icon bytes for this provider.
  // Login page / admin preview consume this via the proxy URL
  // /api/v1/auth/oidc/providers/{id}/icon (#1333) so the SPA never
  // hotlinks the external icon URL — that would require loosening
  // the strict img-src CSP.  Required, not optional: the backend always
  // includes this field in the response (Pydantic default-False is
  // populated unconditionally in the route handler).
  has_icon: boolean;
  // #1589: when true, the LoginPage redirects unauthenticated visitors
  // straight to this provider on mount. At most one provider may carry this.
  is_autologin: boolean;
  autologin_remember: boolean;  // #4082
  // #2593: defined by BAMBUDDY_OIDC_* and rewritten from the environment on
  // every boot. The API answers 409 to any write, so the settings UI must not
  // offer edit/delete controls that cannot succeed. Optional so a response
  // from an older backend still type-checks.
  is_env_managed?: boolean;
}

export interface OIDCProviderCreate {
  name: string;
  issuer_url: string;
  client_id: string;
  client_secret: string;
  scopes?: string;
  is_enabled?: boolean;
  auto_create_users?: boolean;
  auto_link_existing_accounts?: boolean;
  email_claim?: string;
  require_email_verified?: boolean;
  // #3107 — group sync. Omit both to leave them unchanged on update.
  group_claim?: string;
  group_mapping?: Record<string, string>;
  icon_url?: string | null;
  default_group_id?: number | null;
  is_autologin?: boolean;  // #1589
  autologin_remember?: boolean;  // #4082
}

export interface OIDCLink {
  id: number;
  provider_id: number;
  provider_name: string;
  provider_email?: string | null;
  created_at: string;
}

export interface TestSMTPRequest {
  test_recipient: string;
  // The form's settings, tested before they are saved. An empty password
  // keeps the saved one.
  smtp?: SMTPSettings;
}

export interface TestSMTPResponse {
  success: boolean;
  message: string;
}

export interface AdvancedAuthStatus {
  advanced_auth_enabled: boolean;
  smtp_configured: boolean;
  // #1589: false hides the username/password form on the LoginPage; the env
  // var BAMBUDDY_LOCAL_LOGIN=true on the server flips this back to true so
  // the recovery path remains visible.
  local_login_enabled: boolean;
  // #1589: when set, LoginPage redirects to this provider's authorize URL
  // on mount unless ?fallback=local is in the URL or the redirect times out.
  autologin_provider_id: number | null;
  // #4082: an autologin sign-in is kept like a ticked Remember Me.
  autologin_remember?: boolean;
}

export interface LDAPStatus {
  ldap_enabled: boolean;
  ldap_configured: boolean;
}

export interface EncryptionRowCounts {
  oidc_providers: number;
  user_totp: number;
}

export interface EncryptionStatus {
  key_configured: boolean;
  key_source: 'env' | 'file' | 'generated' | 'none';
  legacy_plaintext_rows: EncryptionRowCounts;
  encrypted_rows: EncryptionRowCounts;
  decryption_broken: boolean;
  // B2: count of rows skipped during the last legacy re-encryption migration.
  // Surfaced via a yellow secondary banner in SecurityStatusCard.
  migration_error_count: number;
}

export interface LDAPTestRequest {
  ldap_server_url?: string;
  ldap_bind_dn?: string;
  ldap_bind_password?: string;
  ldap_search_base?: string;
  ldap_user_filter?: string;
  ldap_security?: string;
}

export interface LDAPTestResponse {
  success: boolean;
  message: string;
}

export interface LDAPSearchResult {
  username: string;
  email: string | null;
  display_name: string | null;
  dn: string;
  already_provisioned: boolean;
}

export interface SetupResponse {
  auth_enabled: boolean;
  admin_created?: boolean;
}

export interface AuthStatus {
  auth_enabled: boolean;
  requires_setup: boolean;
}

// API functions
export interface QueueHistoryFilters {
  printerId?: number | null;
  status?: string;
  location?: string;
  /** Part of the job's own label (#3847). */
  label?: string;
}

export interface QueueHistoryParams extends QueueHistoryFilters {
  sortBy?: 'date' | 'name' | 'printer';
  // Flips the default order: newest first by date, A to Z by name or printer.
  reverse?: boolean;
  limit?: number;
  offset?: number;
}

export interface QueueHistoryPage {
  // The page in display order, then any other runs of the batches on it.
  items: PrintQueueItem[];
  total: number;
  locations: string[];
}

function queueHistorySearch(params: QueueHistoryParams): URLSearchParams {
  const search = new URLSearchParams();
  if (params.printerId) search.set('printer_id', String(params.printerId));
  if (params.status) search.set('status', params.status);
  if (params.location) search.set('location', params.location);
  if (params.label) search.set('label', params.label);
  if (params.sortBy) search.set('sort_by', params.sortBy);
  if (params.reverse) search.set('reverse', 'true');
  if (params.limit !== undefined) search.set('limit', String(params.limit));
  if (params.offset) search.set('offset', String(params.offset));
  return search;
}

// Per-printer reads that a page showing every printer makes once per printer,
// coalesced into one bulk request per few milliseconds (see ./batch). Each
// keeps its single-printer request for a lone id.
const idsParam = (ids: number[]) => `ids=${ids.join(',')}`;

const printerStatusBatch = batched(
  (id) => request<PrinterStatus>(`/printers/${id}/status`),
  async (ids) => byField(await request<PrinterStatus[]>(`/bulk/printer-statuses?${idsParam(ids)}`), (s) => s.id),
);

const slotPresetsBatch = batched(
  (id) => request<Record<number, SlotPresetMapping>>(`/printers/${id}/slot-presets`),
  async (ids) => byId(await request<Record<string, Record<number, SlotPresetMapping>>>(`/bulk/slot-presets?${idsParam(ids)}`)),
);

const amsLabelsBatch = batched(
  (id) => request<Record<number, string>>(`/printers/${id}/ams-labels`),
  async (ids) => byId(await request<Record<string, Record<number, string>>>(`/bulk/ams-labels?${idsParam(ids)}`)),
);

/** Name and link of one external spool input (#3874); either may be null. */
export interface ExternalSlotSetting {
  name: string | null;
  link: string | null;
}

/** A printer's external slot settings keyed by global tray id (254/255, 247-253 on a rack printer). */
export type ExternalSlotSettings = Record<number, ExternalSlotSetting>;

const externalSlotsBatch = batched(
  (id) => request<ExternalSlotSettings>(`/printers/${id}/external-slots`),
  async (ids) => byId(await request<Record<string, ExternalSlotSettings>>(`/bulk/external-slots?${idsParam(ids)}`)),
);

type PrinterCardPlugs = { plug: SmartPlug | null; scripts: SmartPlug[] };
const cardPlugs = async (ids: number[]) =>
  byId(await request<Record<string, PrinterCardPlugs>>(`/bulk/card-plugs?${idsParam(ids)}`));

const smartPlugBatch = batched(
  (id) => request<SmartPlug | null>(`/smart-plugs/by-printer/${id}`),
  async (ids) => new Map([...(await cardPlugs(ids))].map(([id, plugs]) => [id, plugs.plug])),
);

const scriptPlugsBatch = batched(
  (id) => request<SmartPlug[]>(`/smart-plugs/by-printer/${id}/scripts`),
  async (ids) => new Map([...(await cardPlugs(ids))].map(([id, plugs]) => [id, plugs.scripts])),
);

const haSensorReadingsBatch = batched(
  (id) => request<PrinterHASensorReading[]>(`/ha-sensors/by-printer/${id}/readings`),
  async (ids) => byId(await request<Record<string, PrinterHASensorReading[]>>(`/bulk/ha-sensor-readings?${idsParam(ids)}`)),
);

const firmwareUpdateBatch = batched(
  (id) => request<FirmwareUpdateInfo>(`/firmware/updates/${id}`),
  async (ids) =>
    byField(await request<FirmwareUpdateInfo[]>(`/bulk/firmware-updates?${idsParam(ids)}`), (u) => u.printer_id),
);

// One batcher per status asked for: the bulk route takes a single status list.
const printerQueueBatches = new Map<string, (id: number) => Promise<PrintQueueItem[]>>();
const printerQueueBatch = (status: string) => {
  let batch = printerQueueBatches.get(status);
  if (!batch) {
    batch = batched(
      (id) => request<PrintQueueItem[]>(`/queue/?printer_id=${id}&status=${encodeURIComponent(status)}`),
      async (ids) =>
        byId(
          await request<Record<string, PrintQueueItem[]>>(
            `/bulk/printer-queues?${idsParam(ids)}&status=${encodeURIComponent(status)}`,
          ),
        ),
    );
    printerQueueBatches.set(status, batch);
  }
  return batch;
};

const foldersByArchiveBatch = batched(
  (id) => request<LibraryFolder[]>(`/library/folders/by-archive/${id}`),
  async (ids) => byId(await request<Record<string, LibraryFolder[]>>(`/bulk/archive-folders?${idsParam(ids)}`)),
);

export const api = {
  // Overlay branding
  getOverlayLogo: async (token: string | null, signal?: AbortSignal): Promise<Blob | null> => {
    const endpoint = token ? `/overlay-branding/logo?token=${encodeURIComponent(token)}` : '/settings/overlay-logo';
    const response = await fetch(`${API_BASE}${endpoint}`, {
      signal, cache: 'no-store',
      headers: !token && authToken ? { Authorization: `Bearer ${authToken}` } : {},
    });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.blob();
  },
  uploadOverlayLogo: async (file: File): Promise<void> => {
    const body = new FormData();
    body.append('file', file);
    const response = await fetch(`${API_BASE}/settings/overlay-logo`, {
      method: 'POST', body,
      headers: authToken ? { Authorization: `Bearer ${authToken}` } : {},
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      const detail = error?.detail;
      const message = typeof detail === 'string' ? detail : detail?.message;
      throw new Error(typeof message === 'string' && message ? message : `HTTP ${response.status}`);
    }
  },
  deleteOverlayLogo: () => request<{ status: string }>('/settings/overlay-logo', { method: 'DELETE' }),

  // Authentication
  getAuthStatus: () => request<AuthStatus>('/auth/status'),
  setupAuth: (data: SetupRequest) =>
    request<SetupResponse>('/auth/setup', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  login: (data: LoginRequest) =>
    request<LoginResponse>('/auth/login', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  logout: () =>
    request<{ message: string }>('/auth/logout', {
      method: 'POST',
    }),
  getCurrentUser: () => request<UserResponse>('/auth/me'),
  disableAuth: () =>
    request<{ message: string; auth_enabled: boolean }>('/auth/disable', {
      method: 'POST',
    }),

  // Advanced Authentication
  testSMTP: (data: TestSMTPRequest) =>
    request<TestSMTPResponse>('/auth/smtp/test', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getSMTPSettings: () => request<SMTPSettings | null>('/auth/smtp'),
  saveSMTPSettings: (data: SMTPSettings) =>
    request<{ message: string }>('/auth/smtp', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  enableAdvancedAuth: () =>
    request<{ message: string; advanced_auth_enabled: boolean }>('/auth/advanced-auth/enable', {
      method: 'POST',
    }),
  disableAdvancedAuth: () =>
    request<{ message: string; advanced_auth_enabled: boolean }>('/auth/advanced-auth/disable', {
      method: 'POST',
    }),
  getAdvancedAuthStatus: () => request<AdvancedAuthStatus>('/auth/advanced-auth/status'),
  // LDAP Authentication
  getLDAPStatus: () => request<LDAPStatus>('/auth/ldap/status'),
  getEncryptionStatus: () => request<EncryptionStatus>('/auth/encryption-status'),
  // form: the settings being edited, tested before they are saved. An empty
  // bind password keeps the saved one.
  testLDAP: (form?: LDAPTestRequest) =>
    request<LDAPTestResponse>('/auth/ldap/test', {
      method: 'POST',
      ...(form ? { body: JSON.stringify(form) } : {}),
    }),
  searchLDAPDirectory: (q: string) =>
    request<LDAPSearchResult[]>(`/auth/ldap/search?q=${encodeURIComponent(q)}`),
  provisionLDAPUser: (username: string) =>
    request<UserResponse>('/auth/ldap/provision', {
      method: 'POST',
      body: JSON.stringify({ username }),
    }),
  forgotPassword: (data: ForgotPasswordRequest) =>
    request<ForgotPasswordResponse>('/auth/forgot-password', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  // H-6: Confirm password reset using the token from the emailed link
  forgotPasswordConfirm: (token: string, newPassword: string) =>
    request<ForgotPasswordResponse>('/auth/forgot-password/confirm', {
      method: 'POST',
      body: JSON.stringify({ token, new_password: newPassword }),
    }),
  resetUserPassword: (data: ResetPasswordRequest) =>
    request<ResetPasswordResponse>('/auth/reset-password', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // 2FA - status
  get2FAStatus: () => request<TwoFAStatus>('/auth/2fa/status'),

  // 2FA - TOTP
  setupTOTP: () => request<TOTPSetupResponse>('/auth/2fa/totp/setup', { method: 'POST' }),
  enableTOTP: (code: string) =>
    request<TOTPEnableResponse>('/auth/2fa/totp/enable', {
      method: 'POST',
      body: JSON.stringify({ code }),
    }),
  disableTOTP: (code: string) =>
    request<{ message: string }>('/auth/2fa/totp/disable', {
      method: 'POST',
      body: JSON.stringify({ code }),
    }),
  regenerateBackupCodes: (code: string) =>
    request<BackupCodesResponse>('/auth/2fa/totp/regenerate-backup-codes', {
      method: 'POST',
      body: JSON.stringify({ code }),
    }),

  // 2FA - Email OTP
  // Step 1: send a verification code to the user's email (proof of possession)
  enableEmailOTP: () =>
    request<{ message: string; setup_token: string }>('/auth/2fa/email/enable', { method: 'POST' }),
  // Step 2: confirm with the code received by email
  confirmEnableEmailOTP: (setup_token: string, code: string) =>
    request<{ message: string }>('/auth/2fa/email/enable/confirm', {
      method: 'POST',
      body: JSON.stringify({ setup_token, code }),
    }),
  // Disable requires account password for re-auth
  disableEmailOTP: (password: string) =>
    request<{ message: string }>('/auth/2fa/email/disable', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  sendEmailOTP: (preAuthToken: string) =>
    request<{ message: string; pre_auth_token?: string }>('/auth/2fa/email/send', {
      method: 'POST',
      body: JSON.stringify({ pre_auth_token: preAuthToken }),
    }),

  // 2FA - verify (completes login)
  verify2FA: (data: TwoFAVerifyRequest) =>
    request<LoginResponse>('/auth/2fa/verify', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // 2FA - admin
  // adminPassword: the calling admin's own password; null for an admin
  // without one (LDAP / OIDC accounts usually), whom the route does not ask.
  admin2FADisable: (userId: number, adminPassword: string | null) =>
    request<{ message: string; had_2fa: boolean }>(`/auth/2fa/admin/${userId}`, {
      method: 'DELETE',
      body: JSON.stringify({ admin_password: adminPassword }),
    }),

  // OIDC providers (public list)
  getOIDCProviders: () => request<OIDCProviderPublic[]>('/auth/oidc/providers'),

  // OIDC providers (admin)
  getOIDCProvidersAll: () => request<OIDCProvider[]>('/auth/oidc/providers/all'),
  createOIDCProvider: (data: OIDCProviderCreate) =>
    request<OIDCProvider>('/auth/oidc/providers', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateOIDCProvider: (id: number, data: Partial<OIDCProviderCreate>) =>
    request<OIDCProvider>(`/auth/oidc/providers/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteOIDCProvider: (id: number) =>
    request<{ message: string }>(`/auth/oidc/providers/${id}`, { method: 'DELETE' }),

  // OIDC provider icon proxy (#1333) — same-origin path so the strict
  // img-src CSP stays in force. Returns a SameOriginUrl-branded string
  // so a future caller can't accidentally substitute an attacker-
  // controlled URL where this is consumed.
  oidcProviderIconUrl: (id: number): SameOriginUrl =>
    `/api/v1/auth/oidc/providers/${id}/icon` as SameOriginUrl,
  deleteOIDCProviderIcon: (id: number) =>
    request<void>(`/auth/oidc/providers/${id}/icon`, { method: 'DELETE' }),
  refreshOIDCProviderIcon: (id: number) =>
    request<OIDCProvider>(`/auth/oidc/providers/${id}/icon/refresh`, { method: 'POST' }),

  // OIDC authorize URL
  getOIDCAuthorizeUrl: (providerId: number) =>
    request<{ auth_url: string }>(`/auth/oidc/authorize/${providerId}`),

  // OIDC exchange token for JWT
  exchangeOIDCToken: (oidcToken: string) =>
    request<LoginResponse>('/auth/oidc/exchange', {
      method: 'POST',
      body: JSON.stringify({ oidc_token: oidcToken }),
    }),

  // OIDC links for current user
  getOIDCLinks: () => request<OIDCLink[]>('/auth/oidc/links'),
  deleteOIDCLink: (providerId: number) =>
    request<{ message: string }>(`/auth/oidc/links/${providerId}`, { method: 'DELETE' }),

  // Users
  getUsers: () => request<UserResponse[]>('/users/'),
  getUsersSlim: () => request<UserSlim[]>('/users/slim'),
  createUser: (data: UserCreate) =>
    request<UserResponse>('/users/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateUser: (id: number, data: UserUpdate) =>
    request<UserResponse>(`/users/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteUser: (id: number, deleteItems: boolean = false) =>
    request<void>(`/users/${id}?delete_items=${deleteItems}`, {
      method: 'DELETE',
    }),
  getUserItemsCount: (id: number) =>
    request<{ archives: number; queue_items: number; library_files: number }>(`/users/${id}/items-count`),
  changePassword: (currentPassword: string, newPassword: string) =>
    request<{ message: string }>('/users/me/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }),

  // User Email Notifications
  getUserEmailPreferences: () =>
    request<UserEmailPreferences>('/user-notifications/preferences'),
  updateUserEmailPreferences: (data: UserEmailPreferences) =>
    request<UserEmailPreferences>('/user-notifications/preferences', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  // Groups
  getPermissions: () => request<PermissionsListResponse>('/groups/permissions'),
  getGroups: () => request<Group[]>('/groups/'),
  getGroup: (id: number) => request<GroupDetail>(`/groups/${id}`),
  createGroup: (data: GroupCreate) =>
    request<Group>('/groups/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateGroup: (id: number, data: GroupUpdate) =>
    request<Group>(`/groups/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteGroup: (id: number) =>
    request<void>(`/groups/${id}`, {
      method: 'DELETE',
    }),

  // Printers
  getPrinters: () => request<Printer[]>('/printers/'),
  getPrinter: (id: number) => request<Printer>(`/printers/${id}`),
  createPrinter: (data: PrinterCreate) =>
    request<Printer>('/printers/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updatePrinter: (id: number, data: Partial<PrinterCreate>) =>
    request<Printer>(`/printers/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  getWledPresets: (id: number, baseUrl: string) =>
    request<WLEDPreset[]>(`/printers/${id}/wled/presets`, {
      method: 'POST',
      body: JSON.stringify({ base_url: baseUrl }),
    }),
  testWledConnection: (id: number, baseUrl: string) =>
    request<WLEDConnectionInfo>(`/printers/${id}/wled/test-connection`, {
      method: 'POST',
      body: JSON.stringify({ base_url: baseUrl }),
    }),
  testWledPreset: (id: number, baseUrl: string, presetId: number) =>
    request<{ success: boolean }>(`/printers/${id}/wled/test-preset`, {
      method: 'POST',
      body: JSON.stringify({ base_url: baseUrl, preset_id: presetId }),
    }),
  getWledSpoolSearchConfig: () =>
    request<WLEDSpoolSearchConfig>('/inventory/wled-search/config'),
  updateWledSpoolSearchConfig: (data: WLEDSpoolSearchConfig) =>
    request<WLEDSpoolSearchConfig>('/inventory/wled-search/config', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  testWledSpoolConnection: (url: string) =>
    request<WLEDSpoolConnectionInfo>('/inventory/wled-search/test-connection', {
      method: 'POST',
      body: JSON.stringify({ url }),
    }),
  highlightWledSpools: (spools: WLEDSpoolHighlightItem[]) =>
    request<WLEDSpoolHighlightResponse>('/inventory/wled-search/highlight', {
      method: 'POST',
      body: JSON.stringify({ spools }),
    }),
  deletePrinter: (id: number, deleteArchives: boolean = true) =>
    request<{ status: string; archives_deleted: boolean }>(
      `/printers/${id}?delete_archives=${deleteArchives}`,
      { method: 'DELETE' }
    ),
  getDeveloperModeWarnings: () =>
    request<{ printer_id: number; name: string }[]>('/printers/developer-mode-warnings'),
  getAvailableFilaments: (model: string, location?: string, externalOnly = false) => {
    const params = new URLSearchParams({ model });
    if (location) params.set('location', location);
    if (externalOnly) params.set('external_only', 'true');
    return request<AvailableFilament[]>(`/printers/available-filaments?${params}`);
  },
  // Built-in inventory grouped by type + colour (+ variant) for the override picker (#3590).
  getInventoryFilaments: () => request<InventoryFilamentsResponse>('/printers/inventory-filaments'),
  getPrinterLocations: () => request<PrinterLocation[]>('/printer-locations/'),
  createPrinterLocation: (data: { name: string; icon?: string | null; color?: string | null }) =>
    request<PrinterLocation>('/printer-locations/', { method: 'POST', body: JSON.stringify(data) }),
  updatePrinterLocation: (data: PrinterLocationUpdate) =>
    request<PrinterLocation>('/printer-locations/', { method: 'PATCH', body: JSON.stringify(data) }),
  deletePrinterLocations: (names: string[]) =>
    request<{ deleted: number; printers_ungrouped: number }>('/printer-locations/delete', {
      method: 'POST',
      body: JSON.stringify({ names }),
    }),
  assignPrinterLocation: (printerIds: number[], location: string | null) =>
    request<{ moved: number }>('/printer-locations/assign', {
      method: 'POST',
      body: JSON.stringify({ printer_ids: printerIds, location }),
    }),
  getPrinterStatus: (id: number) => printerStatusBatch(id),
  refreshPrinterStatus: (id: number) =>
    request<{ status: string }>(`/printers/${id}/refresh-status`, {
      method: 'POST',
    }),
  connectPrinter: (id: number) =>
    request<{ connected: boolean }>(`/printers/${id}/connect`, {
      method: 'POST',
    }),
  getUsbCameras: () => request<{ cameras: UsbCamera[] }>('/printers/usb-cameras'),
  testExternalCamera: (printerId: number, url: string, cameraType: string) =>
    // `coalesced` is true when the frame came from a capture that was already
    // running (Obico polling, a snapshot) rather than a connection this test
    // opened — a single-reader camera is shared rather than opened twice, so
    // the result is real but says nothing about reaching the camera just now.
    // `live_view` is true when the tested camera is the one a viewer is
    // watching: the answer comes from the live frame, not a test of its own.
    // In the body: the URL may carry the camera login, and a query string
    // ends up in the server's access log.
    request<{ success: boolean; error?: string; resolution?: string; coalesced?: boolean; live_view?: boolean }>(
      `/printers/${printerId}/camera/external/test`,
      { method: 'POST', body: JSON.stringify({ url, camera_type: cameraType }) }
    ),

  // Print Control
  stopPrint: (printerId: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/print/stop`, {
      method: 'POST',
    }),
  pausePrint: (printerId: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/print/pause`, {
      method: 'POST',
    }),
  resumePrint: (printerId: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/print/resume`, {
      method: 'POST',
    }),
  clearPlate: (printerId: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/clear-plate`, {
      method: 'POST',
    }),
  refillPlates: (printerId: number) =>
    request<Printer>(`/printers/${printerId}/refill-plates`, {
      method: 'POST',
    }),

  // Get current print user (for reprint tracking - Issue #206)
  getCurrentPrintUser: (printerId: number) =>
    request<{ user_id?: number; username?: string }>(`/printers/${printerId}/current-print-user`),

  // Print Speed Control
  setPrintSpeed: (printerId: number, mode: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/print-speed?mode=${mode}`, {
      method: 'POST',
    }),

  setNozzleTemperature: (printerId: number, target: number, nozzle: number = 0) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/temperature/nozzle?target=${target}&nozzle=${nozzle}`,
      { method: 'POST' }
    ),

  setBedTemperature: (printerId: number, target: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/temperature/bed?target=${target}`, {
      method: 'POST',
    }),

  setChamberTemperature: (printerId: number, target: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/temperature/chamber?target=${target}`, {
      method: 'POST',
    }),

  sendPandaBreathCommand: (printerId: number, command: PandaBreathCommand) =>
    request<{ success: boolean }>(`/printers/${printerId}/panda-breath`, {
      method: 'POST',
      body: JSON.stringify(command),
    }),

  setFanSpeed: (printerId: number, fan: 'part' | 'aux' | 'aux2' | 'chamber', speed: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/fan-speed?fan=${fan}&speed=${speed}`, {
      method: 'POST',
    }),

  selectExtruder: (printerId: number, extruder: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/select-extruder?extruder=${extruder}`, {
      method: 'POST',
    }),

  setAirPurifierMode: (printerId: number, mode: AirPurifierMode) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/air-purifier?mode=${mode}`, {
      method: 'POST',
    }),

  setAirductMode: (printerId: number, mode: 'cooling' | 'heating') =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/airduct-mode?mode=${mode}`, {
      method: 'POST',
    }),

  // Bed (Z-axis) jog
  bedJog: (printerId: number, distance: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/bed-jog?distance=${distance}`,
      { method: 'POST' }
    ),
  xyJog: (printerId: number, x: number, y: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/xy-jog?x=${x}&y=${y}`,
      { method: 'POST' }
    ),
  extruderJog: (printerId: number, distance: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/extruder-jog?distance=${distance}`,
      { method: 'POST' }
    ),
  homeAxes: (printerId: number, axes: 'z' | 'xy' | 'all' = 'z') =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/home-axes?axes=${axes}`,
      { method: 'POST' }
    ),

  // Chamber Light Control
  setChamberLight: (printerId: number, on: boolean) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/chamber-light?on=${on}`, {
      method: 'POST',
    }),

  // Live-view camera (#3870): answers once the printer confirms the switch.
  setLiveviewCamera: (printerId: number, camera: LiveviewCamera) =>
    request<{ active_camera: LiveviewCamera }>(`/printers/${printerId}/camera/liveview?camera=${camera}`, {
      method: 'POST',
    }),

  // AMS Drying Control
  startDrying: (printerId: number, amsId: number, temp: number, duration: number, filament: string = '', rotateTray: boolean = false) =>
    request<{ status: string; ams_id: number; temp: number; duration: number }>(
      `/printers/${printerId}/drying/start?ams_id=${amsId}&temp=${temp}&duration=${duration}&filament=${encodeURIComponent(filament)}&rotate_tray=${rotateTray}`,
      { method: 'POST' }
    ),
  getDryingPlan: (printerId: number, amsId: number) =>
    request<DryingPlan>(`/printers/${printerId}/ams/${amsId}/drying-plan`),
  stopDrying: (printerId: number, amsId: number) =>
    request<{ status: string; ams_id: number }>(
      `/printers/${printerId}/drying/stop?ams_id=${amsId}`,
      { method: 'POST' }
    ),

  // Scheduled (delayed) drying runs (#2638)
  createScheduledDrying: (data: {
    printer_id: number;
    ams_id: number;
    temp: number;
    duration_hours: number;
    filament?: string;
    rotate_tray?: boolean;
    start_after: string | null;
  }) =>
    request<ScheduledDrying>('/scheduled-dryings', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  // Omit printerId for the whole fleet in one request; the printer cards share
  // that single query rather than each polling for its own id.
  listScheduledDryings: (printerId?: number) =>
    request<ScheduledDrying[]>(
      printerId === undefined ? '/scheduled-dryings' : `/scheduled-dryings?printer_id=${printerId}`
    ),
  cancelScheduledDrying: (id: number) =>
    request<{ status: string; id: number }>(`/scheduled-dryings/${id}`, { method: 'DELETE' }),

  // AMS Filament Backup (auto-switch to a backup spool when one runs out)
  setAmsFilamentBackup: (printerId: number, enabled: boolean) =>
    request<{ success: boolean; ams_filament_backup: boolean }>(
      `/printers/${printerId}/ams-backup?enabled=${enabled}`,
      { method: 'POST' }
    ),

  // Per-globalTrayId remaining grams for this printer's inventory-bound slots
  // (#1766). Drives the client-side "Prefer Lowest Remaining Filament" sort
  // when computing the AMS mapping; mirrors backend `_build_inventory_remain_overrides`
  // so internal and Spoolman modes both work uniformly.
  getInventoryRemain: (printerId: number) =>
    request<InventoryRemainResponse>(
      `/printers/${printerId}/inventory-remain`,
    ),

  // Skip Objects
  getPrintableObjects: (printerId: number) =>
    request<{
      objects: Array<{ id: number; name: string; x: number | null; y: number | null; skipped: boolean }>;
      total: number;
      skipped_count: number;
      is_printing: boolean;
      bbox_all: [number, number, number, number] | null;
    }>(`/printers/${printerId}/print/objects`),

  skipObjects: (printerId: number, objectIds: number[]) =>
    request<{ success: boolean; message: string; skipped_objects: number[] }>(
      `/printers/${printerId}/print/skip-objects`,
      {
        method: 'POST',
        body: JSON.stringify(objectIds),
      }
    ),

  // HMS Errors
  clearHMSErrors: (printerId: number) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/hms/clear`, { method: 'POST' }),
  executeHMSAction: (printerId: number, data: HMSActionBody) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/hms/execute-action`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // AMS Control
  refreshAmsSlot: (printerId: number, amsId: number, slotId: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/ams/${amsId}/slot/${slotId}/refresh`,
      { method: 'POST' }
    ),

  // Load filament from a tray. trayId: 0-15 for AMS (amsId*4+slotId), 28-36 for the H3C AMS 3H, 128-135 for an
  // AMS-HT (its unit id), 254 for external spool.
  // extruderId (0 = right, 1 = left) names the hotend to feed. Pass it only on a
  // printer with a Filament Track Switch — there the AMS is bound to a switch
  // inlet rather than a hotend, so the firmware cannot work the target out and
  // drops the command. Omit it everywhere else, as BambuStudio does.
  loadAmsTray: (printerId: number, trayId: number, extruderId?: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/ams/load?tray_id=${trayId}` +
        (extruderId !== undefined ? `&extruder_id=${extruderId}` : ''),
      { method: 'POST' }
    ),

  // Unload filament. trayId names the slot to unload, which is what tells a
  // dual-nozzle printer which of its two hotends to act on; omit it to unload
  // whatever the printer's single tray_now field names.
  unloadAms: (printerId: number, trayId?: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/ams/unload` + (trayId !== undefined ? `?tray_id=${trayId}` : ''),
      { method: 'POST' }
    ),

  // H3C: unload every loaded AMS 3H slot in one command, as the touchscreen's Unload All (#3531).
  unloadAllAms: (printerId: number) =>
    request<{ success: boolean; message: string; count: number }>(`/printers/${printerId}/ams/unload-all`, {
      method: 'POST',
    }),

  // MQTT Debug Logging
  enableMQTTLogging: (printerId: number) =>
    request<{ logging_enabled: boolean }>(`/printers/${printerId}/logging/enable`, {
      method: 'POST',
    }),
  disableMQTTLogging: (printerId: number) =>
    request<{ logging_enabled: boolean }>(`/printers/${printerId}/logging/disable`, {
      method: 'POST',
    }),
  getMQTTLogs: (printerId: number) =>
    request<MQTTLogsResponse>(`/printers/${printerId}/logging`),
  clearMQTTLogs: (printerId: number) =>
    request<{ status: string }>(`/printers/${printerId}/logging`, {
      method: 'DELETE',
    }),

  // Printer File Manager
  getPrinterFiles: (printerId: number, path = '/') =>
    request<{
      path: string;
      files: Array<{
        name: string;
        is_directory: boolean;
        size: number;
        path: string;
        mtime?: string;
      }>;
      warnings: Array<'printer_unavailable' | 'listing_timed_out'>;
    }>(`/printers/${printerId}/files?path=${encodeURIComponent(path)}`),
  getPrinterFileDownloadUrl: (printerId: number, path: string) =>
    `${API_BASE}/printers/${printerId}/files/download?path=${encodeURIComponent(path)}`,
  getPrinterFileGcodeUrl: (printerId: number, path: string) =>
    `${API_BASE}/printers/${printerId}/files/gcode?path=${encodeURIComponent(path)}`,
  getPrinterFilePlates: (printerId: number, path: string) =>
    request<{
      printer_id: number;
      path: string;
      filename: string;
      plates: Array<{
        index: number;
        name: string | null;
        objects: string[];
        has_thumbnail: boolean;
        thumbnail_url: string | null;
        print_time_seconds: number | null;
        filament_used_grams: number | null;
        filaments: Array<{
          slot_id: number;
          type: string;
          color: string;
          used_grams: number;
          used_meters: number;
        }>;
        mixed_filaments?: MixedFilament[];
      }>;
      is_multi_plate: boolean;
      // The bed the file was prepared for (#3813); null when it does not say.
      build_volume?: { x: number; y: number; z: number } | null;
    }>(`/printers/${printerId}/files/plates?path=${encodeURIComponent(path)}`),
  getPrinterFilePlateThumbnail: (printerId: number, plateIndex: number, path: string) =>
    withMediaToken(`${API_BASE}/printers/${printerId}/files/plate-thumbnail/${plateIndex}?path=${encodeURIComponent(path)}`),
  downloadPrinterFilesAsZip: async (
    printerId: number,
    paths: string[],
    sizes: Record<string, number>,
    filename = 'printer-files.zip',
    asZip = true,
    signal?: AbortSignal,
    onProgress?: (completed: number, total: number) => void,
  ): Promise<{ requested: number; successful: number; failed: number }> => {
    type JobStatus = {
      job_id: string;
      state: 'queued' | 'preparing' | 'ready' | 'failed' | 'cancelled';
      requested: number;
      successful: number;
      failed: number;
      token: string | null;
      message: string | null;
    };
    let jobId: string | null = null;
    try {
      if (signal?.aborted) throw new DOMException('Download cancelled', 'AbortError');
      let status = await request<JobStatus>(`/printers/${printerId}/files/download-job`, {
        method: 'POST',
        body: JSON.stringify({ paths, sizes, filename, as_zip: asZip }),
        signal,
      });
      jobId = status.job_id;
      let polls = 0;
      while (status.state === 'queued' || status.state === 'preparing') {
        onProgress?.(status.successful + status.failed, status.requested);
        // Small selections finish in the first seconds, so poll quickly there.
        // A large one runs for up to half an hour, where half-second polling is
        // thousands of requests that each re-check the caller's credentials.
        const delay = polls < 10 ? 500 : 2000;
        polls += 1;
        await new Promise<void>((resolve, reject) => {
          if (signal?.aborted) {
            reject(new DOMException('Download cancelled', 'AbortError'));
            return;
          }
          const onAbort = () => {
            window.clearTimeout(timer);
            reject(new DOMException('Download cancelled', 'AbortError'));
          };
          const timer = window.setTimeout(() => {
            signal?.removeEventListener('abort', onAbort);
            resolve();
          }, delay);
          signal?.addEventListener('abort', onAbort, { once: true });
        });
        status = await request<JobStatus>(`/printers/${printerId}/files/download-jobs/${jobId}`, { signal });
      }
      onProgress?.(status.successful + status.failed, status.requested);
      if (status.state !== 'ready' || !status.token) {
        throw new Error(status.message || (status.state === 'cancelled'
          ? 'Download cancelled'
          : 'Printer download preparation failed'));
      }
      const link = document.createElement('a');
      link.href = `${API_BASE}/printers/${printerId}/files/dl/${encodeURIComponent(status.token)}/${encodeURIComponent(filename)}`;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      return {
        requested: status.requested,
        successful: status.successful,
        failed: status.failed,
      };
    } catch (error) {
      if (jobId) {
        await request(`/printers/${printerId}/files/download-jobs/${jobId}`, { method: 'DELETE' }).catch(() => undefined);
      }
      throw error;
    }
  },
  deletePrinterFile: (printerId: number, path: string) =>
    request<{ status: string; path: string }>(`/printers/${printerId}/files?path=${encodeURIComponent(path)}`, {
      method: 'DELETE',
    }),
  getPrinterStorage: (printerId: number) =>
    request<{ used_bytes: number | null; free_bytes: number | null }>(`/printers/${printerId}/storage`),

  // Archives
  getArchives: (printerId?: number, projectId?: number, limit = 10000, offset = 0, dateFrom?: string, dateTo?: string) => {
    const params = new URLSearchParams();
    if (printerId) params.set('printer_id', String(printerId));
    if (projectId) params.set('project_id', String(projectId));
    params.set('limit', String(limit));
    params.set('offset', String(offset));
    if (dateFrom) params.set('date_from', dateFrom);
    if (dateTo) params.set('date_to', dateTo);
    addDayZone(params);
    return request<Archive[]>(`/archives/?${params}`);
  },
  // Latest archive of every printer in one request, for the printer cards.
  getLastArchivePerPrinter: () => request<Archive[]>('/archives/last-per-printer'),
  getArchivesSlim: (dateFrom?: string, dateTo?: string, createdById?: number) => {
    const params = new URLSearchParams();
    if (dateFrom) params.set('date_from', dateFrom);
    if (dateTo) params.set('date_to', dateTo);
    addDayZone(params);
    if (createdById !== undefined) params.set('created_by_id', String(createdById));
    const qs = params.toString();
    return request<ArchiveSlim[]>(`/archives/slim${qs ? `?${qs}` : ''}`);
  },
  getArchive: (id: number, runId?: number | null) =>
    request<Archive>(`/archives/${id}${runId != null ? `?run_id=${runId}` : ''}`),
  getArchiveRuns: (id: number) => request<PrintLogResponse>(`/archives/${id}/runs`),
  // The prints of the archives the caller sees that ended between two days
  // (archive redesign P4: the calendar), in id order.
  getArchivePrints: (params: { dateFrom: string; dateTo: string; printerId?: number; limit?: number; offset?: number }) => {
    const search = new URLSearchParams({ date_from: params.dateFrom, date_to: params.dateTo });
    if (params.printerId) search.set('printer_id', String(params.printerId));
    if (params.limit) search.set('limit', String(params.limit));
    if (params.offset) search.set('offset', String(params.offset));
    addDayZone(search);
    return request<PrintLogResponse>(`/archives/prints?${search}`);
  },
  /**
   * Pre-flight for the delete-confirm modal (#1734). Returns the number of
   * related queue items that will be removed along with the archive AND how
   * many are currently printing (server 409s on delete if > 0).
   */
  getArchiveDeleteImpact: (id: number) =>
    request<{ related_queue_items: number; currently_printing: number }>(
      `/archives/${id}/delete-impact`
    ),
  getNo3MFWarning: () =>
    request<{
      has_fallback: boolean;
      reason:
        | 'ftps_cooloff'
        | 'ftp_transfer_failed'
        | 'internal_storage'
        | 'no_external_storage'
        | 'internal_history'
        | null;
    }>(
      '/archives/no-3mf-warning',
    ),
  updateArchive: (id: number, data: {
    printer_id?: number | null;
    project_id?: number | null;
    print_name?: string;
    is_favorite?: boolean;
    tags?: string;
    notes?: string;
    cost?: number;
    failure_reason?: string | null;
    status?: string;
    quantity?: number;
    external_url?: string | null;
    filament_used_grams?: number | null;
    // Post-print outcome verdict (#1898); null clears it
    user_verdict?: 'good' | 'reject' | null;
    // Which surface answered. The backend only accepts the sources a client
    // can honestly claim and defaults to 'api' when none is given.
    user_verdict_source?: 'dialog' | 'printer_card';
    // The run the verdict / outcome is for; omitted means the latest run.
    run_id?: number;
  }) =>
    request<Archive>(`/archives/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  toggleFavorite: (id: number) =>
    request<Archive>(`/archives/${id}/favorite`, { method: 'POST' }),
  // Soft-deletes by default (#1343): files removed from disk, row hidden
  // from listings, but its filament / time / cost / energy contribution
  // stays in Quick Stats. Pass purgeStats=true to hard-delete and drop the
  // row from statistics too.
  deleteArchive: (id: number, purgeStats: boolean = false) =>
    request<void>(`/archives/${id}${purgeStats ? '?purge_stats=true' : ''}`, { method: 'DELETE' }),

  // ========== Archive auto-purge (#1008 follow-up) ==========
  previewArchivePurge: (olderThanDays: number, purgeStats: boolean = false) =>
    request<ArchivePurgePreview>(
      `/archives/purge/preview?older_than_days=${olderThanDays}&purge_stats=${purgeStats}`,
    ),
  // #1390: purgeStats=false (default) soft-deletes each old archive — Quick Stats
  // preserved, files removed from disk, row hidden via deleted_at. true matches
  // the single-archive delete's `?purge_stats=true` semantics (hard-deletes the
  // linked PrintLogEntry rows so the contribution drops from /stats too).
  executeArchivePurge: (olderThanDays: number, purgeStats: boolean = false) =>
    request<{ deleted: number; purge_stats: boolean }>('/archives/purge', {
      method: 'POST',
      body: JSON.stringify({ older_than_days: olderThanDays, purge_stats: purgeStats }),
    }),
  // Archives of one file merge into the oldest (archive redesign P2).
  previewArchiveMerge: () => request<ArchiveMergePreview>('/archives/merge-preview'),
  /** How many duplicate groups there are; cheap, for offering the merge. */
  getArchiveMergeCount: () => request<{ groups: number }>('/archives/merge-count'),
  mergeArchives: (survivorIds: number[]) =>
    request<ArchiveMergeResult>('/archives/merge', {
      method: 'POST',
      body: JSON.stringify({ survivor_ids: survivorIds }),
    }),
  getArchivePurgeSettings: () =>
    request<ArchivePurgeSettings>('/archives/purge/settings'),
  updateArchivePurgeSettings: (body: ArchivePurgeSettings) =>
    request<ArchivePurgeSettings>('/archives/purge/settings', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  getArchiveStats: (options?: { dateFrom?: string; dateTo?: string; createdById?: number }) => {
    const params = new URLSearchParams();
    if (options?.dateFrom) params.set('date_from', options.dateFrom);
    if (options?.dateTo) params.set('date_to', options.dateTo);
    addDayZone(params);
    if (options?.createdById !== undefined) params.set('created_by_id', String(options.createdById));
    const qs = params.toString();
    return request<ArchiveStats>(`/archives/stats${qs ? `?${qs}` : ''}`);
  },
  // Tag management
  getTags: () => request<TagInfo[]>('/archives/tags'),
  renameTag: (oldName: string, newName: string) =>
    request<{ affected: number }>(`/archives/tags/${encodeURIComponent(oldName)}`, {
      method: 'PUT',
      body: JSON.stringify({ new_name: newName }),
    }),
  deleteTag: (name: string) =>
    request<{ affected: number }>(`/archives/tags/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
  recalculateCosts: () =>
    request<{
      message: string;
      updated: number;
      preserved: number;
      usage_repriced: number;
      spoolman_unreachable: number;
    }>('/archives/recalculate-costs', { method: 'POST' }),
  getFailureAnalysis: (options?: { days?: number; dateFrom?: string; dateTo?: string; printerId?: number; projectId?: number; createdById?: number }) => {
    const params = new URLSearchParams();
    if (options?.days) params.set('days', String(options.days));
    if (options?.dateFrom) params.set('date_from', options.dateFrom);
    if (options?.dateTo) params.set('date_to', options.dateTo);
    addDayZone(params);
    if (options?.printerId) params.set('printer_id', String(options.printerId));
    if (options?.projectId) params.set('project_id', String(options.projectId));
    if (options?.createdById !== undefined) params.set('created_by_id', String(options.createdById));
    const qs = params.toString();
    return request<FailureAnalysis>(`/archives/analysis/failures${qs ? `?${qs}` : ''}`);
  },
  compareArchives: (archiveIds: number[]) =>
    request<ArchiveComparison>(`/archives/compare?archive_ids=${archiveIds.join(',')}`),
  exportArchives: async (options?: {
    format?: 'csv' | 'xlsx';
    fields?: string[];
    printerId?: number;
    projectId?: number;
    status?: string;
    dateFrom?: string;
    dateTo?: string;
    search?: string;
  }): Promise<{ blob: Blob; filename: string }> => {
    const params = new URLSearchParams();
    if (options?.format) params.set('format', options.format);
    if (options?.fields) params.set('fields', options.fields.join(','));
    if (options?.printerId) params.set('printer_id', String(options.printerId));
    if (options?.projectId) params.set('project_id', String(options.projectId));
    if (options?.status) params.set('status', options.status);
    if (options?.dateFrom) params.set('date_from', options.dateFrom);
    if (options?.dateTo) params.set('date_to', options.dateTo);
    addDayZone(params);
    if (options?.search) params.set('search', options.search);

    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/export?${params}`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }

    const contentDisposition = response.headers.get('Content-Disposition');
    let filename = options?.format === 'xlsx' ? 'archives_export.xlsx' : 'archives_export.csv';
    if (contentDisposition) {
      const match = contentDisposition.match(/filename="?([^"]+)"?/);
      if (match) filename = match[1];
    }

    const blob = await response.blob();
    return { blob, filename };
  },
  exportStats: async (options?: {
    format?: 'csv' | 'xlsx';
    days?: number;
    printerId?: number;
    projectId?: number;
    createdById?: number;
  }): Promise<{ blob: Blob; filename: string }> => {
    const params = new URLSearchParams();
    if (options?.format) params.set('format', options.format);
    if (options?.days) params.set('days', String(options.days));
    if (options?.printerId) params.set('printer_id', String(options.printerId));
    if (options?.projectId) params.set('project_id', String(options.projectId));
    if (options?.createdById !== undefined) params.set('created_by_id', String(options.createdById));

    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/stats/export?${params}`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }

    const contentDisposition = response.headers.get('Content-Disposition');
    let filename = options?.format === 'xlsx' ? 'stats_export.xlsx' : 'stats_export.csv';
    if (contentDisposition) {
      const match = contentDisposition.match(/filename="?([^"]+)"?/);
      if (match) filename = match[1];
    }

    const blob = await response.blob();
    return { blob, filename };
  },
  getArchiveThumbnail: (id: number) => withMediaToken(`${API_BASE}/archives/${id}/thumbnail?v=${Date.now()}`),
  getArchivePlateThumbnail: (id: number, plateIndex: number) =>
    withMediaToken(`${API_BASE}/archives/${id}/plate-thumbnail/${plateIndex}`),
  getArchiveDownload: (id: number) => `${API_BASE}/archives/${id}/download`,
  downloadArchive: async (id: number, filename?: string): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${id}/download`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const downloadFilename = parseContentDispositionFilename(disposition) || filename || `archive_${id}.3mf`;
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = downloadFilename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  getArchiveGcode: (id: number) => `${API_BASE}/archives/${id}/gcode`,
  getArchiveTimelapse: (id: number) => withMediaToken(`${API_BASE}/archives/${id}/timelapse?v=${Date.now()}`),
  getArchiveRunTimelapse: (id: number, runId: number) =>
    withMediaToken(`${API_BASE}/archives/${id}/runs/${runId}/timelapse?v=${Date.now()}`),
  downloadArchiveTimelapse: async (id: number, filename: string): Promise<void> => {
    const prepared = await request<{ token: string; filename: string }>(
      `/archives/${id}/media-download-token`,
      { method: 'POST' },
    );
    const link = document.createElement('a');
    link.href = `${API_BASE}/archives/${id}/media/dl/${encodeURIComponent(prepared.token)}/${encodeURIComponent(filename)}`;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
  },
  getArchivePrinterMedia: (id: number) =>
    request<ArchivePrinterMedia>(`/archives/${id}/printer-media`),
  scanArchiveTimelapse: (id: number) =>
    request<{
      status: string;
      message: string;
      filename?: string;
      available_files?: Array<{ name: string; path: string; size: number; mtime: string | null }>;
    }>(`/archives/${id}/timelapse/scan`, {
      method: 'POST',
    }),
  selectArchiveTimelapse: (id: number, filename: string) =>
    request<{ status: string; message: string; filename: string }>(
      `/archives/${id}/timelapse/select?filename=${encodeURIComponent(filename)}`,
      { method: 'POST' }
    ),
  deleteArchiveTimelapse: (id: number) =>
    request<{ status: string }>(`/archives/${id}/timelapse`, {
      method: 'DELETE',
    }),
  uploadArchiveTimelapse: async (archiveId: number, file: File): Promise<{ status: string; filename: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/timelapse/upload`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  // Timelapse Editor
  getTimelapseInfo: (archiveId: number) =>
    request<{
      duration: number;
      width: number;
      height: number;
      fps: number;
      codec: string;
      file_size: number;
      has_audio: boolean;
    }>(`/archives/${archiveId}/timelapse/info`),
  getTimelapseThumbnails: (archiveId: number, count: number = 10) =>
    request<{
      thumbnails: string[];
      timestamps: number[];
    }>(`/archives/${archiveId}/timelapse/thumbnails?count=${count}`),
  processTimelapse: async (
    archiveId: number,
    params: {
      trimStart?: number;
      trimEnd?: number;
      speed?: number;
      /** Music volume, 0 to 1. */
      audioVolume?: number;
      saveMode: 'replace' | 'new';
      outputFilename?: string;
    },
    audioFile?: File
  ): Promise<TimelapseJob> => {
    const formData = new FormData();
    formData.append('trim_start', String(params.trimStart ?? 0));
    if (params.trimEnd !== undefined) {
      formData.append('trim_end', String(params.trimEnd));
    }
    formData.append('speed', String(params.speed ?? 1));
    if (params.audioVolume !== undefined) {
      formData.append('audio_volume', String(params.audioVolume));
    }
    formData.append('save_mode', params.saveMode);
    if (params.outputFilename) {
      formData.append('output_filename', params.outputFilename);
    }
    if (audioFile) {
      formData.append('audio', audioFile);
    }
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/timelapse/process`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  // The archive's running or last re-encode; null when there has been none.
  getTimelapseJob: async (archiveId: number): Promise<TimelapseJob | null> => {
    try {
      return await request<TimelapseJob>(`/archives/${archiveId}/timelapse/job`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },
  cancelTimelapseJob: (archiveId: number) =>
    request<TimelapseJob>(`/archives/${archiveId}/timelapse/job`, { method: 'DELETE' }),
  // Photos
  getArchivePhotoUrl: (archiveId: number, filename: string) =>
    withMediaToken(`${API_BASE}/archives/${archiveId}/photos/${encodeURIComponent(filename)}`),
  uploadArchivePhoto: async (archiveId: number, file: File): Promise<{ status: string; filename: string; photos: string[] }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/photos`, {
      headers,
      method: 'POST',
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteArchivePhoto: (archiveId: number, filename: string) =>
    request<{ status: string; photos: string[] | null }>(`/archives/${archiveId}/photos/${encodeURIComponent(filename)}`, {
      method: 'DELETE',
    }),
  // Source 3MF (original slicer project file)
  getSource3mfDownloadUrl: (archiveId: number) =>
    `${API_BASE}/archives/${archiveId}/source`,
  downloadSource3mf: async (archiveId: number): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/source`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(disposition) || `source_${archiveId}.3mf`;
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  getSource3mfForSlicer: (archiveId: number, filename: string) => {
    // Sanitize: slicers url_decode() the entire URL, so / \ ? # in filenames break path routing
    const safe = filename.replace(/[/\\?#]/g, '_');
    return `${API_BASE}/archives/${archiveId}/source/${encodeURIComponent(safe.endsWith('.3mf') ? safe : safe + '.3mf')}`;
  },
  createSourceSlicerToken: (archiveId: number) =>
    request<{ token: string }>(`/archives/${archiveId}/source-slicer-token`, { method: 'POST' }),
  getSourceSlicerDownloadUrl: (archiveId: number, token: string, filename: string) => {
    const safe = filename.replace(/[/\\?#]/g, '_');
    return `${API_BASE}/archives/${archiveId}/source-dl/${token}/${encodeURIComponent(safe.endsWith('.3mf') ? safe : safe + '.3mf')}`;
  },
  attachPrintFile: async (archiveId: number, file: File): Promise<{ status: string; print_name: string | null; plate_id: number | null }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/print-file`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  uploadSource3mf: async (archiveId: number, file: File): Promise<{ status: string; filename: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/source`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteSource3mf: (archiveId: number) =>
    request<{ status: string }>(`/archives/${archiveId}/source`, {
      method: 'DELETE',
    }),
  // F3D (Fusion 360 design file)
  downloadF3d: async (archiveId: number): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/f3d`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(disposition) || `archive_${archiveId}.f3d`;
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  uploadF3d: async (archiveId: number, file: File): Promise<{ status: string; filename: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/archives/${archiveId}/f3d`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteF3d: (archiveId: number) =>
    request<{ status: string }>(`/archives/${archiveId}/f3d`, {
      method: 'DELETE',
    }),

  // QR Code
  getArchiveQRCodeUrl: (archiveId: number, size = 200) =>
    withMediaToken(`${API_BASE}/archives/${archiveId}/qrcode?size=${size}`),
  getArchiveCapabilities: (id: number) =>
    request<{
      has_model: boolean;
      has_gcode: boolean;
      has_source: boolean;
      build_volume: { x: number; y: number; z: number };
      filament_colors: string[];
    }>(`/archives/${id}/capabilities`),
  // Project Page
  getArchiveProjectPage: (id: number) =>
    request<{
      title: string | null;
      description: string | null;
      designer: string | null;
      designer_user_id: string | null;
      license: string | null;
      copyright: string | null;
      creation_date: string | null;
      modification_date: string | null;
      origin: string | null;
      profile_title: string | null;
      profile_description: string | null;
      profile_cover: string | null;
      profile_user_id: string | null;
      profile_user_name: string | null;
      design_model_id: string | null;
      design_profile_id: string | null;
      design_region: string | null;
      model_pictures: Array<{ name: string; path: string; url: string }>;
      profile_pictures: Array<{ name: string; path: string; url: string }>;
      thumbnails: Array<{ name: string; path: string; url: string }>;
    }>(`/archives/${id}/project-page`),
  updateArchiveProjectPage: (id: number, data: {
    title?: string;
    description?: string;
    designer?: string;
    license?: string;
    copyright?: string;
    profile_title?: string;
    profile_description?: string;
  }) =>
    request(`/archives/${id}/project-page`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  getArchiveForSlicer: (id: number, filename: string) => {
    const safe = filename.replace(/[/\\?#]/g, '_');
    return `${API_BASE}/archives/${id}/file/${encodeURIComponent(safe.endsWith('.3mf') ? safe : safe + '.3mf')}`;
  },
  createArchiveSlicerToken: (archiveId: number) =>
    request<{ token: string }>(`/archives/${archiveId}/slicer-token`, { method: 'POST' }),
  getArchiveSlicerDownloadUrl: (archiveId: number, token: string, filename: string) => {
    const safe = filename.replace(/[/\\?#]/g, '_');
    return `${API_BASE}/archives/${archiveId}/dl/${token}/${encodeURIComponent(safe.endsWith('.3mf') ? safe : safe + '.3mf')}`;
  },
  getArchivePlates: (archiveId: number) =>
    request<ArchivePlatesResponse>(`/archives/${archiveId}/plates`),
  getArchiveFilamentRequirements: (
    archiveId: number,
    plateId?: number,
    requestId?: string,
    /** Ask for one entry per project slot instead of only the slots this
     * plate consumes. The slice modal needs it: its filament list is
     * positional, so a source whose only used slot is 4 must still present
     * four rows or the user's pick is bound to slot 1 (#2712). Print-time
     * AMS matching must NOT set this — it wants the used-only list. */
    fullSlots?: boolean,
  ) => {
    const qs = new URLSearchParams();
    if (plateId !== undefined) qs.set('plate_id', String(plateId));
    if (requestId) qs.set('request_id', requestId);
    if (fullSlots) qs.set('full_slots', 'true');
    return request<{
      archive_id: number;
      filename: string;
      plate_id: number | null;
      filaments: Array<{
        slot_id: number;
        type: string;
        color: string;
        used_grams: number;
        used_meters: number;
        used_in_plate?: boolean;
        /** Slicer filament preset id, e.g. GFG03; '' when the 3MF names none. */
        tray_info_idx?: string;
      }>;
      /** The plate's mixed filaments, never part of `filaments` (#3901). */
      mixed_filaments?: MixedFilament[];
      /** The project has a variable layer height profile (#3919). */
      variable_layer_height?: boolean;
    }>(`/archives/${archiveId}/filament-requirements${qs.toString() ? `?${qs}` : ''}`);
  },
  uploadArchivesBulk: async (files: File[], printerId?: number): Promise<BulkUploadResult> => {
    const formData = new FormData();
    files.forEach((file) => formData.append('files', file));
    const url = printerId
      ? `${API_BASE}/archives/upload-bulk?printer_id=${printerId}`
      : `${API_BASE}/archives/upload-bulk`;
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(url, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },

  // Print Log
  getPrintLog: (params?: {
    search?: string;
    printerId?: number;
    username?: string;
    status?: string;
    dateFrom?: string;
    dateTo?: string;
    limit?: number;
    offset?: number;
    // Sorting is server-side because paging is: ordering only the rows the
    // client holds would sort one page, not the log (#2636).
    sortBy?: string;
    sortDir?: 'asc' | 'desc';
  }) => {
    const searchParams = new URLSearchParams();
    if (params?.search) searchParams.set('search', params.search);
    if (params?.printerId) searchParams.set('printer_id', String(params.printerId));
    if (params?.username) searchParams.set('created_by_username', params.username);
    if (params?.status) searchParams.set('status', params.status);
    if (params?.dateFrom) searchParams.set('date_from', params.dateFrom);
    if (params?.dateTo) searchParams.set('date_to', params.dateTo);
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset !== undefined) searchParams.set('offset', String(params.offset));
    if (params?.sortBy) searchParams.set('sort_by', params.sortBy);
    if (params?.sortDir) searchParams.set('sort_dir', params.sortDir);
    return request<PrintLogResponse>(`/print-log/?${searchParams}`);
  },
  getPrintLogThumbnail: (id: number) => withMediaToken(`${API_BASE}/print-log/${id}/thumbnail`),
  clearPrintLog: () =>
    request<{ deleted: number }>('/print-log/', { method: 'DELETE' }),
  deletePrintLogEntry: (id: number) =>
    request<{ status: string; id: number }>(`/print-log/${id}`, { method: 'DELETE' }),
  // Edit failure_reason / status on a single Print Log row (#1687 part 4).
  // Distinct from updateArchive: archives describe the model, log entries
  // describe a single print event. Orphan entries (no archive_id) have no
  // archive to reach through and this is the only path to classify them.
  updatePrintLogEntry: (
    id: number,
    body: { failure_reason?: string | null; status?: string; notes?: string | null },
  ) =>
    request<PrintLogEntry>(`/print-log/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),

  // Settings
  getSettings: () => request<AppSettings>('/settings/'),
  getDefaultSidebarOrder: () => request<{ default_sidebar_order: string }>('/settings/default-sidebar-order'),
  // Public subset of settings for UI rendering — no settings:read required.
  // Used by pages whose users may not have SETTINGS_READ (e.g. operators with
  // only printers:clear_plate). Keep in sync with _UI_PREFERENCE_FIELDS in
  // backend/app/api/routes/settings.py.
  getUiPreferences: () =>
    request<{
      require_plate_clear?: boolean;
      check_printer_firmware?: boolean;
      camera_view_mode?: 'window' | 'embedded';
      time_format?: 'system' | '12h' | '24h';
      date_format?: string;
      number_format?: 'system' | 'dot' | 'comma' | 'space';
      drying_presets?: string;
      ams_humidity_thresholds?: string;
      ams_humidity_good?: number;
      ams_humidity_fair?: number;
      ams_temp_good?: number;
      ams_temp_fair?: number;
      bed_cooled_threshold?: number;
      nozzle_temp_presets?: string;
      bed_temp_presets?: string;
      chamber_temp_presets?: string;
      fan_speed_presets?: string;
    }>('/settings/ui-preferences'),
  // Install configuration the app shell needs, for any signed-in user. Separate
  // from getUiPreferences: that endpoint is public because its fields are
  // defaults shipped with the app, while these describe how this deployment is
  // configured. Neither requires settings:read -- which is the point, since a
  // non-admin reading GET /settings gets a 403 and every gate that consults it
  // silently takes its fallback (#3023). Keep in sync with _UI_FLAG_FIELDS in
  // backend/app/api/routes/settings.py.
  getUiFlags: () => request<UiSettings>('/settings/ui-flags'),
  // The two above together: what a page needs from the settings when its user
  // may not read GET /settings. See useUiSettings.
  getUiSettings: async (): Promise<UiSettings> => {
    const [preferences, flags] = await Promise.all([api.getUiPreferences(), api.getUiFlags()]);
    return { ...(preferences as UiSettings), ...flags };
  },
  updateSettings: (data: AppSettingsUpdate) =>
    request<AppSettings>('/settings/', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  getMQTTStatus: () => request<MQTTStatus>('/settings/mqtt/status'),
  getPandaBreathStatus: () => request<PandaBreathStatus>('/settings/panda-breath/status'),
  exportBackup: async (): Promise<{ blob: Blob; filename: string; missingFiles: number }> => {
    // New simplified backup - complete database + all files
    const url = `${API_BASE}/settings/backup`;
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(url, { headers });

    // Check for errors
    if (!response.ok) {
      // {detail} from an HTTPException, {message} from the route's own 500.
      // A 409 carries {code, message}: whether a backup or a restore is running.
      const error = await response.json().catch(() => null);
      const detail = error?.detail;
      const structured = detail && typeof detail === 'object' ? (detail as { code?: string; message?: string }) : null;
      throw new ApiError(
        structured?.message || (typeof detail === 'string' ? detail : '') || error?.message || `Backup failed with status ${response.status}`,
        response.status,
        structured?.code ?? null,
      );
    }

    // Get filename from Content-Disposition header
    const contentDisposition = response.headers.get('Content-Disposition');
    let filename = 'bambuddy-backup.zip';
    if (contentDisposition) {
      const match = contentDisposition.match(/filename=([^;]+)/);
      if (match) filename = match[1].trim().replace(/^"(.*)"$/, '$1');
    }

    const blob = await response.blob();
    // Files that could not be copied; the ZIP is good but they aren't in it.
    const missingFiles = Number(response.headers.get('X-Backup-Missing-Files')) || 0;
    return { blob, filename, missingFiles };
  },
  importBackup: async (file: File) => {
    // New simplified restore - replaces database + all directories
    const formData = new FormData();
    formData.append('file', file);
    const url = `${API_BASE}/settings/restore`;
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(url, {
      method: 'POST',
      headers,
      body: formData,
    });
    const data = (await response.json().catch(() => null)) as {
      success?: boolean;
      message?: string;
      detail?: string | { code?: string; message?: string };
    } | null;
    // A refused restore is an HTTPException, so the body is {detail}, not
    // {success, message}. Returning it unmapped made `success` undefined and
    // `message` undefined too — the modal then raised an empty error toast,
    // which is the one case where the reason matters most (e.g. a backup this
    // version cannot import names the columns and both versions).
    if (!response.ok) {
      // A 409 while a backup or a restore runs is {code, message}; `code` lets
      // the caller say it in the user's language.
      const detail = data?.detail;
      if (detail && typeof detail === 'object') {
        return { success: false, message: detail.message ?? '', code: detail.code ?? null };
      }
      return { success: false, message: detail ?? data?.message ?? '', code: null };
    }
    return (data ?? { success: false, message: '' }) as {
      success: boolean;
      message: string;
      code?: string | null;
    };
  },
  checkFfmpeg: () =>
    request<{ installed: boolean; path: string | null }>('/settings/check-ffmpeg'),
  getNetworkInterfaces: () =>
    request<{ interfaces: NetworkInterface[] }>('/settings/network-interfaces'),

  // Cloud
  getCloudStatus: () => request<CloudAuthStatus>('/cloud/status'),
  cloudLogin: (email: string, password: string, region = 'global') =>
    request<CloudLoginResponse>('/cloud/login', {
      method: 'POST',
      body: JSON.stringify({ email, password, region }),
    }),
  cloudVerify: (email: string, code: string, tfaKey?: string, region: string = 'global') =>
    request<CloudLoginResponse>('/cloud/verify', {
      method: 'POST',
      body: JSON.stringify({ email, code, tfa_key: tfaKey, region }),
    }),
  cloudSetToken: (access_token: string, region: string = 'global') =>
    request<CloudAuthStatus>('/cloud/token', {
      method: 'POST',
      body: JSON.stringify({ access_token, region }),
    }),
  cloudLogout: () =>
    request<{ success: boolean }>('/cloud/logout', { method: 'POST' }),

  // Orca Cloud — RFC 8628 device pairing. deviceStart() returns a short
  // user_code + verification link; the user approves it in their Orca Cloud
  // settings while the frontend polls devicePoll() every `interval` seconds
  // until the status flips to 'complete' (or a terminal deny/expire).
  orcaCloudDeviceStart: () =>
    request<OrcaDeviceStartResponse>('/orca-cloud/device/start', {
      method: 'POST',
    }),
  orcaCloudDevicePoll: () =>
    request<OrcaDevicePollResponse>('/orca-cloud/device/poll', {
      method: 'POST',
    }),
  orcaCloudStatus: () =>
    request<OrcaAuthStatusResponse>('/orca-cloud/status'),
  orcaCloudLogout: () =>
    request<{ success: boolean }>('/orca-cloud/logout', { method: 'POST' }),
  orcaCloudListProfiles: () =>
    request<OrcaProfileListResponse>('/orca-cloud/profiles'),
  orcaCloudGetProfile: (id: string) =>
    request<OrcaProfileDetail>(`/orca-cloud/profiles/${id}`),
  threedfpDeviceStart: () =>
    request<ThreeDfpDeviceStartResponse>('/threedfp/device/start', { method: 'POST' }),
  threedfpDevicePoll: () =>
    request<{ status: ThreeDfpDevicePollStatus; connected: boolean }>('/threedfp/device/poll', { method: 'POST' }),
  threedfpStatus: () => request<ThreeDfpStatusResponse>('/threedfp/status'),
  threedfpAccount: () => request<ThreeDfpAccount>('/threedfp/account'),
  threedfpDisconnect: () => request<{ success: boolean }>('/threedfp/disconnect', { method: 'POST' }),
  threedfpLookup: (query: string) =>
    request<{ results: ThreeDfpFilament[] }>(`/threedfp/lookup?q=${encodeURIComponent(query)}`),
  threedfpGetFilament: (id: number) => request<ThreeDfpFilament>(`/threedfp/filaments/${id}`),
  getThreedfpSpoolLink: (inventory: ThreeDfpInventory, spoolId: number) =>
    request<{ filament_id: number | null }>(`/threedfp/spool-links/${inventory}/${spoolId}`),
  setThreedfpSpoolLink: (inventory: ThreeDfpInventory, spoolId: number, filamentId: number | null) =>
    request<{ filament_id: number | null }>(`/threedfp/spool-links/${inventory}/${spoolId}`, {
      method: 'PUT',
      body: JSON.stringify({ filament_id: filamentId }),
    }),
  getCloudSettings: (version = '02.04.00.70') =>
    request<SlicerSettingsResponse>(`/cloud/settings?version=${version}`),
  // Bambu's own presets to inherit from, from Bambu Studio's profiles: the
  // cloud list no longer has them (#3982).
  getCloudBasePresets: () =>
    request<SlicerSettingsResponse>('/cloud/base-presets'),
  getBuiltinFilaments: () =>
    request<BuiltinFilament[]>('/cloud/builtin-filaments'),
  getFilamentIdMap: () =>
    request<Record<string, string>>('/cloud/filament-id-map'),

  /** Material-disambiguated hex→name lookup. Same hex can map to different
   *  catalog names depending on material (e.g. #000000 is "Charcoal" in PLA
   *  Matte but "Black" in PLA Basic). The flat ``/inventory/colors/map``
   *  collapses these to the first hit; this endpoint preserves the material
   *  context. Returns ``{color_name: null}`` when the hex isn't in the
   *  catalog at all. #1718. */
  getColorByMaterial: (hex: string, material?: string) => {
    const params = new URLSearchParams({ hex });
    if (material) params.set('material', material);
    return request<{ color_name: string | null }>(
      `/inventory/colors/by-material?${params.toString()}`,
    );
  },

  // MakerWorld URL-paste import flow.
  getMakerworldStatus: () =>
    request<MakerworldStatus>('/makerworld/status'),
  resolveMakerworldUrl: (url: string) =>
    request<MakerworldResolvedModel>('/makerworld/resolve', {
      method: 'POST',
      body: JSON.stringify({ url }),
    }),
  getMakerworldRecentImports: (limit = 10) =>
    request<MakerworldRecentImport[]>(`/makerworld/recent-imports?limit=${limit}`),
  importMakerworldInstance: (
    model_id: number,
    instance_id: number | null,
    profile_id?: number | null,
    folder_id?: number | null,
  ) =>
    request<MakerworldImportResponse>('/makerworld/import', {
      method: 'POST',
      body: JSON.stringify({
        model_id,
        instance_id: instance_id ?? null,
        profile_id: profile_id ?? null,
        folder_id: folder_id ?? null,
      }),
    }),
  // Manyfold (#1471).
  getManyfoldConfig: () => request<ManyfoldConfig>('/manyfold/config'),
  updateManyfoldConfig: (data: ManyfoldConfigInput) =>
    request<ManyfoldConfig>('/manyfold/config', { method: 'PUT', body: JSON.stringify(data) }),
  deleteManyfoldConfig: () => request<void>('/manyfold/config', { method: 'DELETE' }),
  testManyfoldConfig: (data: ManyfoldConfigInput) =>
    request<{ model_count: number }>('/manyfold/config/test', { method: 'POST', body: JSON.stringify(data) }),
  getManyfoldStatus: () => request<ManyfoldStatus>('/manyfold/status'),
  listManyfoldModels: (query: string, page: number) => {
    const params = new URLSearchParams({ page: String(page) });
    if (query) params.set('q', query);
    return request<ManyfoldModelList>(`/manyfold/models?${params.toString()}`);
  },
  getManyfoldModel: (modelId: string) =>
    request<ManyfoldModel>(`/manyfold/models/${encodeURIComponent(modelId)}`),
  /** The model's preview, or null when it has none. Fetched rather than used
   *  as an <img src>: a failing protected <img> makes the app renew its media
   *  token, and models without a preview answer 404. */
  getManyfoldPreview: async (modelId: string): Promise<Blob | null> => {
    const headers: Record<string, string> = {};
    if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
    const response = await fetch(`${API_BASE}/manyfold/models/${encodeURIComponent(modelId)}/preview`, { headers });
    if (!response.ok) return null;
    return response.blob();
  },
  importManyfoldFile: (modelId: string, fileId: string, folderId: number | null) =>
    request<ManyfoldImportResponse>('/manyfold/import', {
      method: 'POST',
      body: JSON.stringify({ model_id: modelId, file_id: fileId, folder_id: folderId }),
    }),
  getCloudSettingDetail: (settingId: string) =>
    request<SlicerSettingDetail>(`/cloud/settings/${settingId}`),
  createCloudSetting: (data: SlicerSettingCreate) =>
    request<SlicerSettingDetail>('/cloud/settings', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateCloudSetting: (settingId: string, data: SlicerSettingUpdate) =>
    request<SlicerSettingDetail>(`/cloud/settings/${settingId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteCloudSetting: (settingId: string) =>
    request<SlicerSettingDeleteResponse>(`/cloud/settings/${settingId}`, {
      method: 'DELETE',
    }),
  getCloudFields: (presetType: 'filament' | 'print' | 'process' | 'printer') =>
    request<FieldDefinitionsResponse>(`/cloud/fields/${presetType}`),
  getFilamentInfo: (settingIds: string[]) =>
    request<Record<string, { name: string; k: number | null }>>('/cloud/filament-info', {
      method: 'POST',
      body: JSON.stringify(settingIds),
    }),

  // Smart Plugs
  getSmartPlugs: () => request<SmartPlug[]>('/smart-plugs/'),
  getSmartPlugByPrinter: (printerId: number) => smartPlugBatch(printerId),
  getScriptPlugsByPrinter: (printerId: number) => scriptPlugsBatch(printerId),
  createSmartPlug: (data: SmartPlugCreate) =>
    request<SmartPlug>('/smart-plugs/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateSmartPlug: (id: number, data: SmartPlugUpdate) =>
    request<SmartPlug>(`/smart-plugs/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteSmartPlug: (id: number) =>
    request<void>(`/smart-plugs/${id}`, { method: 'DELETE' }),
  controlSmartPlug: (id: number, action: 'on' | 'off' | 'toggle') =>
    request<{ success: boolean; action: string }>(`/smart-plugs/${id}/control`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  getSmartPlugStatus: (id: number) =>
    request<SmartPlugStatus>(`/smart-plugs/${id}/status`),
  // plug_id: the saved plug being edited, whose stored password fills in the placeholder.
  testSmartPlugConnection: (ip_address: string, username?: string | null, password?: string | null, plug_id?: number) =>
    request<SmartPlugTestResult>('/smart-plugs/test-connection', {
      method: 'POST',
      body: JSON.stringify({ ip_address, username, password, plug_id }),
    }),

  // Tasmota Discovery (auto-detects network)
  startTasmotaScan: () =>
    request<TasmotaScanStatus>('/smart-plugs/discover/scan', { method: 'POST' }),
  getTasmotaScanStatus: () =>
    request<TasmotaScanStatus>('/smart-plugs/discover/status'),
  stopTasmotaScan: () =>
    request<TasmotaScanStatus>('/smart-plugs/discover/stop', { method: 'POST' }),
  getDiscoveredTasmotaDevices: () =>
    request<DiscoveredTasmotaDevice[]>('/smart-plugs/discover/devices'),

  // Home Assistant Integration
  testHAConnection: (url: string, token: string) =>
    request<HATestConnectionResult>('/smart-plugs/ha/test-connection', {
      method: 'POST',
      body: JSON.stringify({ url, token }),
    }),
  getHAEntities: (search?: string) => {
    const params = search ? `?search=${encodeURIComponent(search)}` : '';
    return request<HAEntity[]>(`/smart-plugs/ha/entities${params}`);
  },
  getHASensorEntities: () =>
    request<HASensorEntity[]>('/smart-plugs/ha/sensors'),

  // Home Assistant sensors bound to a printer (#1148, #448)
  getHASensors: (printerId?: number) =>
    request<PrinterHASensor[]>(`/ha-sensors/${printerId ? `?printer_id=${printerId}` : ''}`),
  getHASensorReadings: (printerId: number) => haSensorReadingsBatch(printerId),
  getBindableHAEntities: (search?: string) => {
    const params = search ? `?search=${encodeURIComponent(search)}` : '';
    return request<HADisplayEntity[]>(`/ha-sensors/entities${params}`);
  },
  createHASensor: (data: PrinterHASensorCreate) =>
    request<PrinterHASensor>('/ha-sensors/', { method: 'POST', body: JSON.stringify(data) }),
  updateHASensor: (id: number, data: PrinterHASensorUpdate) =>
    request<PrinterHASensor>(`/ha-sensors/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteHASensor: (id: number) =>
    request<{ message: string }>(`/ha-sensors/${id}`, { method: 'DELETE' }),

  getLocationHASensors: (locationId?: number) =>
    request<LocationHASensor[]>(`/location-ha-sensors/${locationId ? `?location_id=${locationId}` : ''}`),
  getLocationHASensorReadings: (locationId: number, showOnCard = true) =>
    request<LocationHASensorReading[]>(
      `/location-ha-sensors/by-location/${locationId}/readings?show_on_card=${showOnCard}`
    ),
  getBindableLocationHAEntities: (search?: string) => {
    const params = search ? `?search=${encodeURIComponent(search)}` : '';
    return request<HADisplayEntity[]>(`/location-ha-sensors/entities${params}`);
  },
  createLocationHASensor: (data: LocationHASensorCreate) =>
    request<LocationHASensor>('/location-ha-sensors/', { method: 'POST', body: JSON.stringify(data) }),
  updateLocationHASensor: (id: number, data: LocationHASensorUpdate) =>
    request<LocationHASensor>(`/location-ha-sensors/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteLocationHASensor: (id: number) =>
    request<{ message: string }>(`/location-ha-sensors/${id}`, { method: 'DELETE' }),

  // REST smart plug
  // plug_id: the saved plug being edited, whose stored headers fill in the placeholder.
  testRESTConnection: (url: string, method: string = 'GET', headers?: string | null, plug_id?: number) =>
    request<{ success: boolean; error: string | null }>('/smart-plugs/rest/test-connection', {
      method: 'POST',
      body: JSON.stringify({ url, method, headers, plug_id }),
    }),

  // Print Queue
  getQueue: (printerId?: number, status?: string, targetModel?: string) => {
    const params = new URLSearchParams();
    if (printerId) params.set('printer_id', String(printerId));
    if (status) params.set('status', status);
    if (targetModel) params.set('target_model', targetModel);
    return request<PrintQueueItem[]>(`/queue/?${params}`);
  },
  getQueueTodo: () => request<QueueTodo>('/queue/todo'),
  // History (completed / failed / skipped / cancelled), one page at a time.
  getQueueHistory: (params: QueueHistoryParams) =>
    request<QueueHistoryPage>(`/queue/history?${queueHistorySearch(params)}`),
  // Removes the history matching the same filters, server-side.
  clearQueueHistory: (params: QueueHistoryFilters) =>
    request<{ cleared: number; kept: number }>(`/queue/history/clear?${queueHistorySearch(params)}`, {
      method: 'POST',
    }),
  // One printer's queue as GET /queue/?printer_id= returns it: its own jobs
  // plus the "Any <model>" jobs for its model. Batched across printer cards.
  getPrinterQueue: (printerId: number, status: string) => printerQueueBatch(status)(printerId),
  addToQueue: (data: PrintQueueItemCreate) =>
    request<PrintQueueItem>('/queue/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateQueueItem: (id: number, data: PrintQueueItemUpdate) =>
    request<PrintQueueItem>(`/queue/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  /** `deleted` is false when the item was kept as cancelled instead: it is the
   *  last run a batch order could re-queue its plate from (#2960). */
  removeFromQueue: (id: number) =>
    request<{ message: string; deleted: boolean }>(`/queue/${id}`, { method: 'DELETE' }),
  reorderQueue: (items: { id: number; position: number }[]) =>
    request<{ message: string }>('/queue/reorder', {
      method: 'POST',
      body: JSON.stringify({ items }),
    }),
  cancelQueueItem: (id: number) =>
    request<{ message: string }>(`/queue/${id}/cancel`, { method: 'POST' }),
  stopQueueItem: (id: number) =>
    request<{ message: string }>(`/queue/${id}/stop`, { method: 'POST' }),
  /** End a job's preheat or heat soak and send it now (#3839). 409 when it is not heating. */
  startQueueItemNow: (id: number) =>
    request<{ message: string }>(`/queue/${id}/start-now`, { method: 'POST' }),
  /**
   * Start a staged queue item. The backend re-checks live filament deficit
   * for the assigned spool and, when short, returns 409 with a structured
   * payload so the caller can confirm and retry. Pass `skipFilamentCheck`
   * after the user confirms "Print Anyway" (#1496).
   */
  startQueueItem: (id: number, opts?: { skipFilamentCheck?: boolean }) => {
    const qs = opts?.skipFilamentCheck ? '?skip_filament_check=true' : '';
    return request<PrintQueueItem>(`/queue/${id}/start${qs}`, { method: 'POST' });
  },
  /**
   * Clear the `require_previous_success` gate for a printer after the user
   * resolves the failure. Acknowledges any failed/aborted predecessors and
   * restores skipped items whose error_message matches the gate string
   * back to pending. Returns counts so the UI can render a precise toast.
   */
  // A job for any printer of a model waits when the last print failed on every
  // free one; this clears the gate on the model's printers.
  resumeModelQueueAfterFailure: (model: string) =>
    request<{ acknowledged: number; printers: number }>(
      `/queue/model/${encodeURIComponent(model)}/resume`,
      { method: 'POST' },
    ),
  resumeQueueAfterFailure: (printerId: number) =>
    request<{ acknowledged: number; restored: number }>(
      `/queue/printer/${printerId}/resume`,
      { method: 'POST' },
    ),
  duplicateQueueItems: (itemIds: number[]) =>
    request<PrintQueueDuplicateResponse>('/queue/duplicate', {
      method: 'POST',
      body: JSON.stringify({ item_ids: itemIds }),
    }),
  bulkUpdateQueue: (data: PrintQueueBulkUpdate) =>
    request<PrintQueueBulkUpdateResponse>('/queue/bulk', {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  // Batches
  getBatches: (status?: string) => {
    const params = status ? `?status=${status}` : '';
    return request<PrintBatch[]>(`/queue/batches${params}`);
  },
  cancelBatch: (id: number) =>
    request<{ message: string }>(`/queue/batches/${id}`, { method: 'DELETE' }),
  createBatch: (data: PrintBatchCreate) =>
    request<PrintBatch>('/queue/batches', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateBatch: (id: number, data: PrintBatchUpdate) =>
    request<PrintBatch>(`/queue/batches/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  dispatchBatch: (id: number, data: PrintBatchDispatchRequest = {}) =>
    request<PrintBatch>(`/queue/batches/${id}/dispatch`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  ungroupBatch: (id: number) =>
    request<{ ungrouped_count: number; message: string }>(
      `/queue/batches/${id}/ungroup`,
      { method: 'POST' },
    ),

  // K-Profiles
  getKProfiles: (printerId: number, nozzleDiameter = '0.4') =>
    request<KProfilesResponse>(`/printers/${printerId}/kprofiles/?nozzle_diameter=${nozzleDiameter}`),
  setKProfile: (printerId: number, profile: KProfileCreate) =>
    request<KProfileWriteResult>(`/printers/${printerId}/kprofiles/`, {
      method: 'POST',
      body: JSON.stringify(profile),
    }),
  deleteKProfile: (printerId: number, profile: KProfileDelete) =>
    request<KProfileWriteResult>(`/printers/${printerId}/kprofiles/`, {
      method: 'DELETE',
      body: JSON.stringify(profile),
    }),
  setKProfilesBatch: (printerId: number, profiles: KProfileCreate[]) =>
    request<KProfileWriteResult>(`/printers/${printerId}/kprofiles/batch`, {
      method: 'POST',
      body: JSON.stringify(profiles),
    }),

  // Finance
  getMyBalance: () => request<WalletBalance>('/finance/me/balance'),
  getMyTransactions: (limit = 50, offset = 0) =>
    request<WalletTransactionListResponse>(`/finance/me/transactions?limit=${limit}&offset=${offset}`),
  getAllTransactions: (limit = 50, offset = 0, userId?: number) => {
    const params = new URLSearchParams();
    params.set('limit', String(limit));
    params.set('offset', String(offset));
    if (userId !== undefined) params.set('user_id', String(userId));
    return request<WalletTransactionListResponse>(`/finance/transactions?${params.toString()}`);
  },
  deleteTransaction: (transactionId: number) =>
    request<{ status: string }>(`/finance/transactions/${transactionId}`, {
      method: 'DELETE',
    }),
  editTransaction: (transactionId: number, data: TransactionEditRequest) =>
    request<WalletTransaction>(`/finance/transactions/${transactionId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  createManualPrint: (data: ManualPrintRequest) =>
    request<WalletTransaction>('/finance/transactions/manual', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getMyCostCenters: () => request<CostCenterSummary[]>('/finance/cost-centers/mine'),
  listCostCenters: (includeInactive = false) =>
    request<CostCenterSummary[]>(`/finance/cost-centers?include_inactive=${includeInactive ? 'true' : 'false'}`),
  createCostCenter: (data: CostCenterCreateRequest) =>
    request<CostCenterSummary>('/finance/cost-centers', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateCostCenter: (costCenterId: number, data: CostCenterUpdateRequest) =>
    request<CostCenterSummary>(`/finance/cost-centers/${costCenterId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  updateCostCenterBudgets: (costCenterId: number, data: CostCenterBudgetUpdateRequest) =>
    request<CostCenterSummary>(`/finance/cost-centers/${costCenterId}/budgets`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteCostCenter: (costCenterId: number) =>
    request<{ status: string }>(`/finance/cost-centers/${costCenterId}`, {
      method: 'DELETE',
    }),
  getCostCenter: (costCenterId: number) =>
    request<CostCenterDetail>(`/finance/cost-centers/${costCenterId}`),
  upsertCostCenterMember: (costCenterId: number, data: CostCenterMemberRequest) =>
    request<CostCenterMemberResponse>(`/finance/cost-centers/${costCenterId}/members`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  removeCostCenterMember: (costCenterId: number, userId: number) =>
    request<{ status: string }>(`/finance/cost-centers/${costCenterId}/members/${userId}`, {
      method: 'DELETE',
    }),
  depositUserBalance: (userId: number, data: WalletAdjustmentRequest) =>
    request<WalletAdjustmentResponse>(`/finance/users/${userId}/deposit`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  withdrawUserBalance: (userId: number, data: WalletAdjustmentRequest) =>
    request<WalletAdjustmentResponse>(`/finance/users/${userId}/withdraw`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  rebuildBalanceLedger: () =>
    request<{ status: string }>('/finance/rebuild-balance-ledger', {
      method: 'POST',
    }),

  // K-Profile Notes (stored locally, not on printer)
  getKProfileNotes: (printerId: number) =>
    request<KProfileNotesResponse>(`/printers/${printerId}/kprofiles/notes`),
  setKProfileNote: (printerId: number, settingId: string, note: string) =>
    request<{ success: boolean; message: string }>(`/printers/${printerId}/kprofiles/notes`, {
      method: 'PUT',
      body: JSON.stringify({ setting_id: settingId, note }),
    }),

  // Slot Preset Mappings
  getSlotPresets: (printerId: number) => slotPresetsBatch(printerId),
  saveSlotPreset: (printerId: number, amsId: number, trayId: number, presetId: string, presetName: string, presetSource = 'cloud', trayInfoIdx?: string) =>
    request<SlotPresetMapping>(`/printers/${printerId}/slot-presets/${amsId}/${trayId}?preset_id=${encodeURIComponent(presetId)}&preset_name=${encodeURIComponent(presetName)}&preset_source=${encodeURIComponent(presetSource)}${trayInfoIdx ? `&tray_info_idx=${encodeURIComponent(trayInfoIdx)}` : ''}`, {
      method: 'PUT',
    }),

  // AMS Labels (user-defined friendly names)
  getAmsLabels: (printerId: number) => amsLabelsBatch(printerId),
  saveAmsLabel: (printerId: number, amsId: number, label: string, amsSerial = '') =>
    request<{ ams_id: number; label: string }>(
      `/printers/${printerId}/ams-labels/${amsId}`,
      {
        method: 'PUT',
        body: JSON.stringify({ label, ams_serial: amsSerial }),
      }
    ),
  deleteAmsLabel: (printerId: number, amsId: number, amsSerial = '') =>
    request<{ success: boolean }>(`/printers/${printerId}/ams-labels/${amsId}?ams_serial=${encodeURIComponent(amsSerial)}`, {
      method: 'DELETE',
    }),

  // External spool inputs: display name + link (#3874)
  getExternalSlots: (printerId: number) => externalSlotsBatch(printerId),
  saveExternalSlot: (printerId: number, trayId: number, setting: ExternalSlotSetting) =>
    request<ExternalSlotSetting>(`/printers/${printerId}/external-slots/${trayId}`, {
      method: 'PUT',
      body: JSON.stringify(setting),
    }),

  configureAmsSlot: (
    printerId: number,
    amsId: number,
    trayId: number,
    config: {
      tray_info_idx: string;
      tray_type: string;
      tray_sub_brands: string;
      tray_color: string;
      nozzle_temp_min: number;
      nozzle_temp_max: number;
      cali_idx: number;
      // "No K profile" picked by the user: also removes the profile stored
      // on the slot's spool for this nozzle (#3857).
      clear_k_profile?: boolean;
      nozzle_diameter: string;
      setting_id?: string;
      kprofile_filament_id?: string;
      kprofile_setting_id?: string;
      k_value?: number;
      // Orca Cloud profile the slot is set to; the backend looks up its
      // filament id when tray_info_idx is empty (#3216).
      orca_profile_id?: string;
    }
  ) => {
    const params = new URLSearchParams({
      tray_info_idx: config.tray_info_idx,
      tray_type: config.tray_type,
      tray_sub_brands: config.tray_sub_brands,
      tray_color: config.tray_color,
      nozzle_temp_min: config.nozzle_temp_min.toString(),
      nozzle_temp_max: config.nozzle_temp_max.toString(),
      cali_idx: config.cali_idx.toString(),
      nozzle_diameter: config.nozzle_diameter,
    });
    if (config.setting_id) {
      params.set('setting_id', config.setting_id);
    }
    if (config.kprofile_filament_id) {
      params.set('kprofile_filament_id', config.kprofile_filament_id);
    }
    if (config.kprofile_setting_id) {
      params.set('kprofile_setting_id', config.kprofile_setting_id);
    }
    if (config.k_value !== undefined && config.k_value > 0) {
      params.set('k_value', config.k_value.toString());
    }
    if (config.orca_profile_id) {
      params.set('orca_profile_id', config.orca_profile_id);
    }
    if (config.clear_k_profile) {
      params.set('clear_k_profile', 'true');
    }
    return request<{
      success: boolean;
      message: string;
      // The filament id the slot was actually given.
      tray_info_idx?: string;
      // Why an Orca profile went out as the generic for its material, or "".
      orca_fallback_reason?: '' | 'no_filament_id' | 'lookup_failed' | 'no_permission';
      /** A manual K value could not be sent; the filament setting was. */
      k_value_unsent?: boolean;
    }>(
      `/printers/${printerId}/slots/${amsId}/${trayId}/configure?${params}`,
      { method: 'POST' }
    );
  },
  resetAmsSlot: (printerId: number, amsId: number, trayId: number) =>
    request<{ success: boolean; message: string }>(
      `/printers/${printerId}/ams/${amsId}/tray/${trayId}/reset`,
      { method: 'POST' }
    ),

  // Notification Providers
  getNotificationProviders: () => request<NotificationProvider[]>('/notifications/'),
  createNotificationProvider: (data: NotificationProviderCreate) =>
    request<NotificationProvider>('/notifications/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateNotificationProvider: (id: number, data: NotificationProviderUpdate) =>
    request<NotificationProvider>(`/notifications/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteNotificationProvider: (id: number) =>
    request<{ message: string }>(`/notifications/${id}`, { method: 'DELETE' }),
  testNotificationProvider: (id: number) =>
    request<NotificationTestResponse>(`/notifications/${id}/test`, { method: 'POST' }),
  testNotificationConfig: (data: NotificationTestRequest) =>
    request<NotificationTestResponse>('/notifications/test-config', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  testAllNotificationProviders: () =>
    request<{
      tested: number;
      success: number;
      failed: number;
      results: Array<{
        provider_id: number;
        provider_name: string;
        provider_type: string;
        success: boolean;
        message: string;
      }>;
    }>('/notifications/test-all', { method: 'POST' }),

  // Notification Templates
  getNotificationTemplates: () => request<NotificationTemplate[]>('/notification-templates'),
  updateNotificationTemplate: (id: number, data: NotificationTemplateUpdate) =>
    request<NotificationTemplate>(`/notification-templates/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  resetNotificationTemplate: (id: number) =>
    request<NotificationTemplate>(`/notification-templates/${id}/reset`, {
      method: 'POST',
    }),
  getTemplateVariables: () => request<EventVariablesResponse[]>('/notification-templates/variables'),
  previewTemplate: (data: TemplatePreviewRequest) =>
    request<TemplatePreviewResponse>('/notification-templates/preview', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Notification Logs
  getNotificationLogs: (params?: {
    limit?: number;
    offset?: number;
    provider_id?: number;
    event_type?: string;
    success?: boolean;
    days?: number;
  }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    if (params?.provider_id) searchParams.set('provider_id', String(params.provider_id));
    if (params?.event_type) searchParams.set('event_type', params.event_type);
    if (params?.success !== undefined) searchParams.set('success', String(params.success));
    if (params?.days) searchParams.set('days', String(params.days));
    return request<NotificationLogEntry[]>(`/notifications/logs?${searchParams}`);
  },
  getNotificationLogStats: (days = 7) =>
    request<NotificationLogStats>(`/notifications/logs/stats?days=${days}`),
  clearNotificationLogs: (olderThanDays = 30) =>
    request<{ deleted: number; message: string }>(
      `/notifications/logs?older_than_days=${olderThanDays}`,
      { method: 'DELETE' }
    ),

  // Spoolman Integration
  getSpoolmanStatus: () => request<SpoolmanStatus>('/spoolman/status'),
  migrateSpoolmanTags: (dryRun: boolean) =>
    request<SpoolmanTagMigrationReport>(`/spoolman/inventory/tags/migrate?dry_run=${dryRun}`, {
      method: 'POST',
    }),
  connectSpoolman: () =>
    request<{ success: boolean; message: string }>('/spoolman/connect', {
      method: 'POST',
    }),
  syncPrinterAms: (printerId: number) =>
    request<SpoolmanSyncResult>(`/spoolman/sync/${printerId}`, {
      method: 'POST',
    }),
  syncAllPrintersAms: () =>
    request<SpoolmanSyncResult>('/spoolman/sync-all', {
      method: 'POST',
    }),
  getSpoolmanInventoryFilaments: () =>
    request<SpoolmanFilamentEntry[]>('/spoolman/inventory/filaments'),
  getUnlinkedSpools: () =>
    request<UnlinkedSpool[]>('/spoolman/spools/unlinked'),
  getLinkedSpools: () =>
    request<LinkedSpoolsMap>('/spoolman/spools/linked'),
  linkSpool: (
    spoolId: number,
    context: {
      spoolTag: string;
      printerId: number;
      amsId: number;
      trayId: number;
    }
  ) =>
    request<{ success: boolean; message: string }>(`/spoolman/spools/${spoolId}/link`, {
      method: 'POST',
      body: JSON.stringify({
        spool_tag: context.spoolTag,
        printer_id: context.printerId,
        ams_id: context.amsId,
        tray_id: context.trayId,
      }),
    }),
  unlinkSpool: (spoolId: number) =>
    request<{ success: boolean; message: string }>(`/spoolman/spools/${spoolId}/unlink`, {
      method: 'POST',
    }),
  createSpoolmanSpoolFromSlot: (data: { printer_id: number; ams_id: number; tray_id: number }) =>
    request<{ success: boolean; spool_id: number | null }>(`/spoolman/spools/from-slot`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  createSpoolFromSlot: (data: { printer_id: number; ams_id: number; tray_id: number; tag_uid?: string; tray_uuid?: string }) =>
    request<InventorySpool>(`/inventory/spools/from-slot`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getSpoolmanSettings: () =>
    request<{ spoolman_enabled: string; spoolman_url: string; spoolman_sync_mode: string; spoolman_disable_weight_sync: string; spoolman_report_partial_usage: string; auto_add_unknown_rfid: string; }>('/settings/spoolman'),
  updateSpoolmanSettings: (data: { spoolman_enabled?: string; spoolman_url?: string; spoolman_sync_mode?: string; spoolman_disable_weight_sync?: string; spoolman_report_partial_usage?: string; auto_add_unknown_rfid?: string; }) =>
    request<{ spoolman_enabled: string; spoolman_url: string; spoolman_sync_mode: string; spoolman_disable_weight_sync: string; spoolman_report_partial_usage: string; auto_add_unknown_rfid: string; }>('/settings/spoolman', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  // Inventory
  getSpools: (includeArchived = false) =>
    request<InventorySpool[]>(`/inventory/spools?include_archived=${includeArchived}`),
  getSpool: (id: number) => request<InventorySpool>(`/inventory/spools/${id}`),
  createSpool: (data: Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>) =>
    request<InventorySpool>('/inventory/spools', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  bulkCreateSpools: (data: Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>, quantity: number) =>
    request<InventorySpool[]>('/inventory/spools/bulk', {
      method: 'POST',
      body: JSON.stringify({ spool: data, quantity }),
    }),
  // ── CSV import/export (#1576) ────────────────────────────────────────────
  // dry_run=true → preview (no write); omitted → real import. Both share one
  // multipart upload helper; see `uploadSpoolsCsv` below.
  importSpoolsCsvPreview: (file: File): Promise<CsvImportPreview> => uploadSpoolsCsv<CsvImportPreview>(file, true),
  importSpoolsCsv: (file: File): Promise<CsvImportResult> => uploadSpoolsCsv<CsvImportResult>(file, false),
  exportSpoolsCsv: async (): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
    const response = await fetch(`${API_BASE}/inventory/spools/export`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(disposition) || 'bambuddy_inventory.csv';
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  updateSpool: (id: number, data: Partial<Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>>) =>
    request<InventorySpool>(`/inventory/spools/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteSpool: (id: number) =>
    request<{ status: string }>(`/inventory/spools/${id}`, { method: 'DELETE' }),
  archiveSpool: (id: number) =>
    request<InventorySpool>(`/inventory/spools/${id}/archive`, { method: 'POST' }),
  restoreSpool: (id: number) =>
    request<InventorySpool>(`/inventory/spools/${id}/restore`, { method: 'POST' }),
  resetSpoolConsumedCounter: (id: number) =>
    request<InventorySpool>(`/inventory/spools/${id}/reset-consumed-counter`, { method: 'POST' }),
  bulkResetSpoolConsumedCounter: (spoolIds: number[]) =>
    request<{ reset: number; not_found?: number[]; errors?: Array<{ id: number; status: number; detail: string }> }>(`/inventory/spools/reset-consumed-counter-bulk`, {
      method: 'POST',
      body: JSON.stringify({ spool_ids: spoolIds }),
    }),
  bulkUpdateSpools: (ids: number[], update: Partial<Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>>) =>
    request<{ updated: number; not_found: number[] }>(`/inventory/spools/bulk-update`, {
      method: 'POST',
      body: JSON.stringify({ ids, update }),
    }),
  bulkDeleteSpools: (ids: number[]) =>
    request<{ deleted: number; not_found: number[] }>(`/inventory/spools/bulk-delete`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  bulkArchiveSpools: (ids: number[]) =>
    request<{ archived: number; already_archived: number[]; not_found: number[] }>(`/inventory/spools/bulk-archive`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  bulkRestoreSpools: (ids: number[]) =>
    request<{ restored: number; already_active: number[]; not_found: number[] }>(`/inventory/spools/bulk-restore`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  getSpoolKProfiles: (spoolId: number) =>
    request<SpoolKProfile[]>(`/inventory/spools/${spoolId}/k-profiles`),
  saveSpoolKProfiles: (spoolId: number, profiles: SpoolKProfileInput[]) =>
    request<SpoolKProfile[]>(`/inventory/spools/${spoolId}/k-profiles`, {
      method: 'PUT',
      body: JSON.stringify(profiles),
    }),
  /**
   * What the spool assigned to this slot is configured to use *here* -- its
   * per-printer-model filament preset and the K profile for this slot's hotend.
   * Nulls when the slot holds no known spool.
   */
  getSlotSpoolDefaults: (printerId: number, amsId: number, trayId: number) =>
    request<SlotSpoolDefaults>(`/printers/${printerId}/slots/${amsId}/${trayId}/spool-defaults`),
  getSpoolFilamentPresets: (spoolId: number) =>
    request<SpoolFilamentPreset[]>(`/inventory/spools/${spoolId}/filament-presets`),
  saveSpoolFilamentPresets: (spoolId: number, presets: SpoolFilamentPresetInput[]) =>
    request<SpoolFilamentPreset[]>(`/inventory/spools/${spoolId}/filament-presets`, {
      method: 'PUT',
      body: JSON.stringify(presets),
    }),
  /**
   * The nozzle temperature range the slicer preset `slicerFilament` names carries (#3769),
   * resolved for the signed-in user. All fields are null when the preset is unknown, has no
   * range or cannot be looked up; nothing is stored.
   */
  getPresetNozzleRange: (slicerFilament: string) =>
    request<PresetNozzleRange>(`/inventory/preset-nozzle-range?${new URLSearchParams({ slicer_filament: slicerFilament })}`),
  getProfileDefaults: () => request<ProfileDefault[]>('/inventory/profile-defaults'),
  resolveProfileDefault: (key: ProfileDefaultKey) => {
    const params = new URLSearchParams({
      brand: key.brand,
      material: key.material,
      subtype: key.subtype,
      color_name: key.color_name,
    });
    return request<ResolvedProfileDefault | null>(`/inventory/profile-defaults/resolve?${params}`);
  },
  saveProfileDefault: (data: ProfileDefaultInput) =>
    request<ProfileDefault>('/inventory/profile-defaults', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteProfileDefault: (defaultId: number) =>
    request<{ status: string }>(`/inventory/profile-defaults/${defaultId}`, { method: 'DELETE' }),
  /** Fills in what active spools of the default's product lack; the inventory mode picks the route. */
  applyProfileDefault: (defaultId: number, spoolmanMode: boolean) =>
    request<{ updated: number }>(
      spoolmanMode
        ? `/spoolman/inventory/profile-defaults/${defaultId}/apply`
        : `/inventory/profile-defaults/${defaultId}/apply`,
      { method: 'POST' },
    ),
  getAssignments: (printerId?: number) =>
    request<SpoolAssignment[]>(`/inventory/assignments${printerId ? `?printer_id=${printerId}` : ''}`),
  // move: the spool also leaves any other slot it is in, in the same
  // transaction (#1574) -- for a scanned spool, the one in the user's hand.
  assignSpool: (data: { spool_id: number; printer_id: number; ams_id: number; tray_id: number; move?: boolean }) =>
    request<SpoolAssignment>('/inventory/assignments', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  unassignSpool: (printerId: number, amsId: number, trayId: number) =>
    request<{ status: string }>(`/inventory/assignments/${printerId}/${amsId}/${trayId}`, { method: 'DELETE' }),
  // ── Spool label printing (#809) ──────────────────────────────────────────
  // The print endpoints return a PDF, a PNG, or a ZIP of PNGs (#2981); the
  // preview endpoints one PNG. Callers get the Blob and decide what to do.
  printSpoolLabels: (data: PrintSpoolLabelsRequest): Promise<Blob> =>
    postForBlob('/inventory/labels', data),
  printSpoolmanSpoolLabels: (data: PrintSpoolLabelsRequest): Promise<Blob> =>
    postForBlob('/spoolman/labels', data),
  // Send labels straight to the configured label printer (#3612): spool
  // labels of either inventory, or project labels (#3655).
  printLabelsToPrinter: (
    source: 'inventory' | 'spoolman' | 'projects',
    data: DirectPrintLabelsRequest | DirectPrintProjectLabelsRequest,
  ) =>
    request<LabelPrintJobAccepted>(`/${source}/labels/print`, { method: 'POST', body: JSON.stringify(data) }),
  getLabelPrintJob: (jobId: string) =>
    request<LabelPrintJob>(`/labels/print-jobs/${encodeURIComponent(jobId)}`),
  testLabelPrinter: (data?: LabelPrinterTestRequest) =>
    request<LabelPrinterTestResult>('/settings/label-printer/test', {
      method: 'POST',
      ...(data ? { body: JSON.stringify(data) } : {}),
    }),
  previewSpoolLabel: (data: PreviewSpoolLabelRequest, signal?: AbortSignal): Promise<Blob> =>
    postForBlob('/inventory/labels/preview', data, signal),
  previewSpoolmanSpoolLabel: (data: PreviewSpoolLabelRequest, signal?: AbortSignal): Promise<Blob> =>
    postForBlob('/spoolman/labels/preview', data, signal),
  // Project labels for the bag or box of a project's parts (#3655).
  printProjectLabels: (data: PrintProjectLabelsRequest): Promise<Blob> =>
    postForBlob('/projects/labels', data),
  previewProjectLabel: (data: PreviewProjectLabelRequest, signal?: AbortSignal): Promise<Blob> =>
    postForBlob('/projects/labels/preview', data, signal),
  getLabelTemplates: () => request<SavedLabelTemplate[]>('/label-templates'),
  createLabelTemplate: (data: { name: string; layout: LabelSheetLayout }) =>
    request<SavedLabelTemplate>('/label-templates', { method: 'POST', body: JSON.stringify(data) }),
  updateLabelTemplate: (id: number, data: { name: string; layout: LabelSheetLayout }) =>
    request<SavedLabelTemplate>(`/label-templates/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteLabelTemplate: (id: number) => request<void>(`/label-templates/${id}`, { method: 'DELETE' }),
  getSpoolCatalog: () =>
    request<SpoolCatalogEntry[]>('/inventory/catalog'),
  addCatalogEntry: (data: { name: string; weight: number }) =>
    request<SpoolCatalogEntry>('/inventory/catalog', { method: 'POST', body: JSON.stringify(data) }),
  updateCatalogEntry: (id: number, data: { name: string; weight: number }) =>
    request<SpoolCatalogEntry>(`/inventory/catalog/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteCatalogEntry: (id: number) =>
    request<{ status: string }>(`/inventory/catalog/${id}`, { method: 'DELETE' }),
  bulkDeleteCatalogEntries: (ids: number[]) =>
    request<{ deleted: number }>('/inventory/catalog/bulk-delete', { method: 'POST', body: JSON.stringify({ ids }) }),
  resetSpoolCatalog: () =>
    request<{ status: string }>('/inventory/catalog/reset', { method: 'POST' }),
  // ── Suppliers (#2988) — inventory master data, Locations pattern ─────────
  getSuppliers: () =>
    request<Supplier[]>('/inventory/suppliers'),
  createSupplier: (data: SupplierInput) =>
    request<Supplier>('/inventory/suppliers', { method: 'POST', body: JSON.stringify(data) }),
  updateSupplier: (id: number, data: Partial<SupplierInput>) =>
    request<Supplier>(`/inventory/suppliers/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteSupplier: (id: number) =>
    request<{ status: string }>(`/inventory/suppliers/${id}`, { method: 'DELETE' }),
  setSpoolSuppliers: (spoolId: number, links: SpoolSupplierLinkInput[]) =>
    request<SpoolSupplierLink[]>(`/inventory/spools/${spoolId}/suppliers`, {
      method: 'PUT',
      body: JSON.stringify(links),
    }),
  // Spoolman parity: the assignment rows live Bambuddy-side, keyed by the
  // remote spool id — same request/response shape as the built-in inventory.
  setSpoolmanSpoolSuppliers: (spoolmanSpoolId: number, links: SpoolSupplierLinkInput[]) =>
    request<SpoolSupplierLink[]>(`/spoolman/inventory/spools/${spoolmanSpoolId}/suppliers`, {
      method: 'PUT',
      body: JSON.stringify(links),
    }),
  // date_from/date_to scope the usage half only, so the widget can follow the
  // dashboard timeframe; stock stays point-in-time.
  getSupplierStats: (dateFrom?: string, dateTo?: string) => {
    const params = new URLSearchParams();
    if (dateFrom) params.set('date_from', dateFrom);
    if (dateTo) params.set('date_to', dateTo);
    addDayZone(params);
    const qs = params.toString();
    return request<SupplierStats[]>(`/inventory/stats/suppliers${qs ? `?${qs}` : ''}`);
  },
  getLocations: () =>
    request<StorageLocation[]>('/inventory/locations'),
  createLocation: (data: { name: string; identifier?: string | null; max_spools?: number | null; parent_id?: number | null; wled_config?: LocationWLEDConfig | null }) =>
    request<StorageLocation>('/inventory/locations', { method: 'POST', body: JSON.stringify(data) }),
  updateLocation: (id: number, data: { name?: string; identifier?: string | null; max_spools?: number | null; parent_id?: number | null; wled_config?: LocationWLEDConfig | null }) =>
    request<StorageLocation>(`/inventory/locations/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteLocation: (id: number) =>
    request<{ status: string }>(`/inventory/locations/${id}`, { method: 'DELETE' }),
  getColorCatalog: () =>
    request<ColorCatalogEntry[]>('/inventory/colors'),
  /** Flat hex→name map, plus the names collapsing it loses. ``by_material`` is
   *  keyed ``"<material>|<hex>"`` and only carries entries that differ from the
   *  flat answer (e.g. ``"pla matte|ffffff" -> "Ivory White"`` where the flat
   *  map says "Jade White"). #2875. */
  getColorNameMap: () =>
    request<{
      colors: Record<string, string>;
      by_material?: Record<string, string>;
      bambu?: BambuCatalogColor[];
      preset_materials?: Record<string, string>;
    }>('/inventory/colors/map'),
  addColorEntry: (data: {
    manufacturer: string;
    color_name: string;
    hex_color: string;
    material: string | null;
    extra_colors?: string | null;
    effect_type?: string | null;
  }) =>
    request<ColorCatalogEntry>('/inventory/colors', { method: 'POST', body: JSON.stringify(data) }),
  updateColorEntry: (
    id: number,
    data: {
      manufacturer: string;
      color_name: string;
      hex_color: string;
      material: string | null;
      extra_colors?: string | null;
      effect_type?: string | null;
    },
  ) => request<ColorCatalogEntry>(`/inventory/colors/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteColorEntry: (id: number) =>
    request<{ status: string }>(`/inventory/colors/${id}`, { method: 'DELETE' }),
  bulkDeleteColorEntries: (ids: number[]) =>
    request<{ deleted: number }>('/inventory/colors/bulk-delete', { method: 'POST', body: JSON.stringify({ ids }) }),
  resetColorCatalog: () =>
    request<{ status: string }>('/inventory/colors/reset', { method: 'POST' }),
  searchColors: (manufacturer?: string, material?: string) =>
    request<ColorCatalogEntry[]>(`/inventory/colors/search?${manufacturer ? `manufacturer=${encodeURIComponent(manufacturer)}` : ''}${manufacturer && material ? '&' : ''}${material ? `material=${encodeURIComponent(material)}` : ''}`),
  // move: take the tag from the spool that has it instead of a 409. A slot:
  // also assign the spool there, as an RFID match does (#3658).
  linkTagToSpool: (spoolId: number, data: {
    tag_uid?: string;
    tray_uuid?: string;
    tag_type?: string;
    data_origin?: string;
    move?: boolean;
    source_spool_id?: number;
    printer_id?: number;
    ams_id?: number;
    tray_id?: number;
  }) =>
    request<InventorySpool>(`/inventory/spools/${spoolId}/link-tag`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  // Per-material-number inventory aggregate (#2870). The date range narrows
  // the usage half only — stock is point-in-time.
  getMaterialNumberStats: (options?: { dateFrom?: string; dateTo?: string }) => {
    const params = new URLSearchParams();
    if (options?.dateFrom) params.set('date_from', options.dateFrom);
    if (options?.dateTo) params.set('date_to', options.dateTo);
    addDayZone(params);
    const qs = params.toString();
    return request<MaterialNumberStats[]>(`/inventory/stats/material-numbers${qs ? `?${qs}` : ''}`);
  },
  getSpoolUsageHistory: (spoolId: number, limit = 50) =>
    request<SpoolUsageRecord[]>(`/inventory/spools/${spoolId}/usage?limit=${limit}`),
  // One inventory's at a time: ``spoolman`` for the Spoolman spools' (#3407).
  getAllUsageHistory: (limit = 100, printerId?: number, spoolman = false) =>
    request<SpoolUsageRecord[]>(
      `/inventory/usage?limit=${limit}${printerId ? `&printer_id=${printerId}` : ''}${spoolman ? '&spoolman=true' : ''}`,
    ),
  getSpoolmanSpoolUsageHistory: (spoolId: number, limit = 50) =>
    request<SpoolUsageRecord[]>(`/spoolman/inventory/spools/${spoolId}/usage?limit=${limit}`),
  clearSpoolmanSpoolUsageHistory: (spoolId: number) =>
    request<{ status: string }>(`/spoolman/inventory/spools/${spoolId}/usage`, { method: 'DELETE' }),
  clearSpoolUsageHistory: (spoolId: number) =>
    request<{ status: string }>(`/inventory/spools/${spoolId}/usage`, { method: 'DELETE' }),
  syncWeightsFromAms: () =>
    request<{ synced: number; skipped: number; printing?: number }>('/inventory/sync-ams-weights', { method: 'POST' }),
  getSkuSettings: () =>
    request<FilamentSkuSettings[]>('/inventory/sku-settings'),
  upsertSkuSettings: (data: Omit<FilamentSkuSettings, 'id'>) =>
    request<FilamentSkuSettings>('/inventory/sku-settings', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getShoppingList: () =>
    request<ShoppingListItem[]>('/inventory/shopping-list'),
  addToShoppingList: (data: ShoppingListItemCreate) =>
    request<ShoppingListItem>('/inventory/shopping-list', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  removeFromShoppingList: (id: number) =>
    request<{ status: string }>(`/inventory/shopping-list/${id}`, { method: 'DELETE' }),
  clearShoppingList: () =>
    request<{ deleted: number }>('/inventory/shopping-list', { method: 'DELETE' }),
  updateShoppingListStatus: (id: number, status: 'pending' | 'purchased' | 'received') =>
    request<ShoppingListItem>(`/inventory/shopping-list/${id}/status`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    }),
  getFilamentPresets: () =>
    request<SlicerSetting[]>('/cloud/filaments'),

  // Spoolman Inventory proxy (unified UI when Spoolman is enabled)
  getSpoolmanInventorySpools: (includeArchived = false) =>
    request<InventorySpool[]>(`/spoolman/inventory/spools?include_archived=${includeArchived}`),
  getSpoolmanInventorySpool: (id: number) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${id}`),
  createSpoolmanInventorySpool: (data: Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>) =>
    request<InventorySpool>('/spoolman/inventory/spools', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  bulkCreateSpoolmanInventorySpools: (
    data: Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>,
    quantity: number,
  ) =>
    request<SpoolmanBulkCreateResult | InventorySpool[]>('/spoolman/inventory/spools/bulk', {
      method: 'POST',
      body: JSON.stringify({ spool: data, quantity }),
    }),
  updateSpoolmanInventorySpool: (
    id: number,
    data: Partial<Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>>,
  ) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteSpoolmanInventorySpool: (id: number) =>
    request<{ status: string }>(`/spoolman/inventory/spools/${id}`, { method: 'DELETE' }),
  archiveSpoolmanInventorySpool: (id: number) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${id}/archive`, { method: 'POST' }),
  restoreSpoolmanInventorySpool: (id: number) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${id}/restore`, { method: 'POST' }),
  resetSpoolmanInventorySpoolConsumedCounter: (id: number) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${id}/reset-consumed-counter`, { method: 'POST' }),
  bulkResetSpoolmanInventorySpoolConsumedCounter: (spoolIds: number[]) =>
    request<{ reset: number; not_found?: number[]; errors?: Array<{ id: number; status: number; detail: string }> }>(`/spoolman/inventory/spools/reset-consumed-counter-bulk`, {
      method: 'POST',
      body: JSON.stringify({ spool_ids: spoolIds }),
    }),
  bulkUpdateSpoolmanInventorySpools: (ids: number[], update: Partial<Omit<InventorySpool, 'id' | 'archived_at' | 'created_at' | 'updated_at' | 'k_profiles'>>) =>
    request<{ updated: number; errors: Array<{ id: number; status: number; detail: string }> }>(`/spoolman/inventory/spools/bulk-update`, {
      method: 'POST',
      body: JSON.stringify({ ids, update }),
    }),
  bulkDeleteSpoolmanInventorySpools: (ids: number[]) =>
    request<{ deleted: number; errors: Array<{ id: number; status: number; detail: string }> }>(`/spoolman/inventory/spools/bulk-delete`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  bulkArchiveSpoolmanInventorySpools: (ids: number[]) =>
    request<{ archived: number; errors: Array<{ id: number; status: number; detail: string }> }>(`/spoolman/inventory/spools/bulk-archive`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  bulkRestoreSpoolmanInventorySpools: (ids: number[]) =>
    request<{ restored: number; errors: Array<{ id: number; status: number; detail: string }> }>(`/spoolman/inventory/spools/bulk-restore`, {
      method: 'POST',
      body: JSON.stringify({ ids }),
    }),
  linkTagToSpoolmanSpool: (spoolId: number, data: { tag_uid?: string; tray_uuid?: string }) =>
    request<InventorySpool>(`/spoolman/inventory/spools/${spoolId}/tag`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  syncSpoolmanSpoolWeight: (spoolId: number, weightGrams: number) =>
    request<{ status: string; weight_used: number }>(`/spoolman/inventory/spools/${spoolId}/weight`, {
      method: 'PATCH',
      body: JSON.stringify({ weight_grams: weightGrams }),
    }),
  // move: as assignSpool's (#1574).
  // The spool, plus whether its slot was configured; an offline printer's is
  // configured once it is back (#3771).
  assignSpoolmanSlot: (data: { spoolman_spool_id: number; printer_id: number; ams_id: number; tray_id: number; move?: boolean }) =>
    request<InventorySpool & { configured?: boolean; pending_config?: boolean; printer_offline?: boolean }>('/spoolman/inventory/slot-assignments', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  unassignSpoolmanSlot: (spoolmanSpoolId: number) =>
    request<InventorySpool>(`/spoolman/inventory/slot-assignments/${spoolmanSpoolId}`, { method: 'DELETE' }),
  getSpoolmanSlotAssignments: (printerId?: number) =>
    request<Array<{
      printer_id: number;
      printer_name: string | null;
      ams_id: number;
      tray_id: number;
      spoolman_spool_id: number;
      ams_label: string | null;
      printer_model?: string | null;
      pending_config: boolean;  // Not sent yet, the printer was offline (#3771)
      assigned_at: string;
    }>>(
      printerId !== undefined
        ? `/spoolman/inventory/slot-assignments/all?printer_id=${printerId}`
        : '/spoolman/inventory/slot-assignments/all',
    ),
  syncSpoolmanAmsWeights: () =>
    request<{ synced: number; skipped: number; printing?: number }>('/spoolman/inventory/sync-ams-weights', { method: 'POST' }),

  saveSpoolmanKProfiles: (spoolId: number, profiles: SpoolKProfileInput[]) =>
    request<SpoolKProfile[]>(`/spoolman/inventory/spools/${spoolId}/k-profiles`, {
      method: 'PUT',
      body: JSON.stringify(profiles),
    }),

  getSpoolmanFilamentPresets: (spoolId: number) =>
    request<SpoolFilamentPreset[]>(`/spoolman/inventory/spools/${spoolId}/filament-presets`),

  saveSpoolmanFilamentPresets: (spoolId: number, presets: SpoolFilamentPresetInput[]) =>
    request<SpoolFilamentPreset[]>(`/spoolman/inventory/spools/${spoolId}/filament-presets`, {
      method: 'PUT',
      body: JSON.stringify(presets),
    }),

  // Updates
  getVersion: () => request<VersionInfo>('/updates/version'),
  checkForUpdates: () => request<UpdateCheckResult>('/updates/check'),
  applyUpdate: () =>
    request<{ success: boolean; message: string; status?: UpdateStatus; is_docker?: boolean; is_ha_addon?: boolean; is_windows_installer?: boolean }>('/updates/apply', {
      method: 'POST',
    }),
  getUpdateStatus: () => request<UpdateStatus>('/updates/status'),

  // Maintenance
  getMaintenanceTypes: () => request<MaintenanceType[]>('/maintenance/types'),
  createMaintenanceType: (data: MaintenanceTypeCreate) =>
    request<MaintenanceType>('/maintenance/types', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateMaintenanceType: (id: number, data: Partial<MaintenanceTypeCreate>) =>
    request<MaintenanceType>(`/maintenance/types/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteMaintenanceType: (id: number) =>
    request<{ status: string }>(`/maintenance/types/${id}`, { method: 'DELETE' }),
  restoreDefaultMaintenanceTypes: () =>
    request<{ restored: number }>(`/maintenance/types/restore-defaults`, { method: 'POST' }),
  getMaintenanceOverview: () => request<PrinterMaintenanceOverview[]>('/maintenance/overview'),
  updateMaintenanceItem: (itemId: number, data: { custom_interval_hours?: number | null; custom_interval_type?: MaintenanceIntervalType | null; enabled?: boolean }) =>
    request<MaintenanceStatus>(`/maintenance/items/${itemId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  performMaintenance: (itemId: number, notes?: string) =>
    request<MaintenanceStatus>(`/maintenance/items/${itemId}/perform`, {
      method: 'POST',
      body: JSON.stringify({ notes }),
    }),
  getMaintenanceLog: (printerId: number, options?: { limit?: number; offset?: number }) => {
    const params = new URLSearchParams();
    if (options?.limit !== undefined) params.set('limit', String(options.limit));
    if (options?.offset !== undefined) params.set('offset', String(options.offset));
    const query = params.toString();
    return request<MaintenanceLogPage>(`/maintenance/printers/${printerId}/log${query ? `?${query}` : ''}`);
  },
  // One printer's log, or with no printer the whole fleet's (deleted printers included).
  downloadMaintenanceLog: async (printerId?: number): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const path = printerId === undefined ? '/maintenance/log/export' : `/maintenance/printers/${printerId}/log/export`;
    const response = await fetch(`${API_BASE}${path}`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(disposition) || 'maintenance_log.csv';
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  // Deletes the entries older than the given days: one printer's, or with no
  // printer the whole fleet's (deleted printers included for an unscoped caller).
  cleanUpMaintenanceLog: (olderThanDays: number, printerId?: number) => {
    const path = printerId === undefined ? '/maintenance/log' : `/maintenance/printers/${printerId}/log`;
    return request<{ deleted: number }>(`${path}?older_than_days=${olderThanDays}`, { method: 'DELETE' });
  },
  deleteMaintenanceLogEntry: (entryId: number) =>
    request<{ status: string; id: number }>(`/maintenance/log/${entryId}`, { method: 'DELETE' }),
  setPrinterHours: (printerId: number, totalHours: number) =>
    request<{ printer_id: number; total_hours: number; archive_hours: number; offset_hours: number }>(
      `/maintenance/printers/${printerId}/hours?total_hours=${totalHours}`,
      { method: 'PATCH' }
    ),
  assignMaintenanceType: (printerId: number, typeId: number) =>
    request<MaintenanceStatus>(`/maintenance/printers/${printerId}/assign/${typeId}`, {
      method: 'POST',
    }),
  removeMaintenanceItem: (itemId: number) =>
    request<{ status: string }>(`/maintenance/items/${itemId}`, {
      method: 'DELETE',
    }),

  // Camera
  getCameraStreamToken: () =>
    request<{ token: string }>('/printers/camera/stream-token', { method: 'POST' }),

  // Media token (#3025) — the credential for thumbnails, plate previews,
  // timelapses, cover images and link icons. Minted behind plain auth rather
  // than camera:view, and identified, so those routes gate on the resource's
  // own permission and ownership instead of on the camera.
  getMediaToken: () => request<{ token: string }>('/auth/media-token', { method: 'POST' }),

  // WebSocket auth (GHSA-r2qv follow-up) — mint a short-lived token for
  // the /ws connection. Browsers can't attach Authorization headers to a
  // WebSocket handshake, so the token rides in the ?token= query param.
  getWebSocketToken: () =>
    request<{ token: string }>('/auth/ws-token', { method: 'POST' }),

  // Connected apps: sign-in to external applications with Bambuddy
  listConnectedApps: () => request<ConnectedApp[]>('/connect/apps'),
  createConnectedApp: (payload: { name: string; redirect_uri: string }) =>
    request<ConnectedApp>('/connect/apps', { method: 'POST', body: JSON.stringify(payload) }),
  updateConnectedApp: (id: number, payload: { name?: string; redirect_uri?: string; enabled?: boolean }) =>
    request<ConnectedApp>(`/connect/apps/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  rotateConnectedAppSecret: (id: number) =>
    request<ConnectedApp>(`/connect/apps/${id}/rotate-secret`, { method: 'POST' }),
  deleteConnectedApp: (id: number) => request<void>(`/connect/apps/${id}`, { method: 'DELETE' }),
  getConnectAuthorizeInfo: (clientId: string, redirectUri: string) =>
    request<ConnectAuthorizeInfo>(
      `/connect/authorize/info?client_id=${encodeURIComponent(clientId)}&redirect_uri=${encodeURIComponent(redirectUri)}`,
    ),
  connectAuthorize: (payload: {
    client_id: string;
    redirect_uri: string;
    code_challenge: string;
    code_challenge_method: 'S256';
  }) =>
    request<{ code: string; redirect_uri: string }>('/connect/authorize', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Long-lived camera tokens (#1108, #2531)
  createLongLivedCameraToken: (payload: {
    name: string;
    expires_in_days: number;
    scope?: LongLivedTokenScope;
  }) =>
    request<LongLivedCameraToken>('/auth/tokens', {
      method: 'POST',
      body: JSON.stringify({ scope: 'camera_stream', ...payload }),
    }),
  listMyLongLivedCameraTokens: () =>
    request<LongLivedCameraToken[]>('/auth/tokens'),
  listAllLongLivedCameraTokens: () =>
    request<LongLivedCameraToken[]>('/auth/tokens/all'),
  revokeLongLivedCameraToken: (tokenId: number) =>
    request<void>(`/auth/tokens/${tokenId}`, { method: 'DELETE' }),
  // Token-authenticated Cam Wall feed (#2531). `token` is omitted only when
  // auth is disabled, where the backend gate is a no-op anyway.
  getCamWallPrinters: (token?: string) =>
    request<CamWallPrinter[]>(
      token ? `/camwall/printers?token=${encodeURIComponent(token)}` : '/camwall/printers',
    ),
  // Token-authenticated streaming-overlay feed (#2613). OBS (or any embed with
  // no login session) loads /overlay/{id}?token=... and this backs it. `token`
  // is omitted only when auth is disabled, where the backend gate is a no-op.
  getOverlayStatus: (printerId: number, token?: string) =>
    request<OverlayStatus>(
      token
        ? `/printers/${printerId}/overlay-status?token=${encodeURIComponent(token)}`
        : `/printers/${printerId}/overlay-status`,
    ),
  getCameraStatus: (printerId: number) =>
    request<{ active: boolean; stalled: boolean }>(`/printers/${printerId}/camera/status`),
  // Whether the camera may be opened now: with camera:view_own only, while the
  // printer runs a queue job of the caller's (#3854).
  getCameraAccess: (printerId: number) =>
    request<{ allowed: boolean }>(`/printers/${printerId}/camera/access`),
  diagnoseCamera: (printerId: number) =>
    request<CameraDiagnoseResult>(`/printers/${printerId}/camera/diagnose`, { method: 'POST' }),
  diagnosePrinter: (printerId: number) =>
    request<PrinterDiagnosticResult>(`/printers/${printerId}/diagnostic`),
  diagnoseConnection: (body: {
    ip_address: string;
    serial_number?: string;
    access_code?: string;
  }) =>
    request<PrinterDiagnosticResult>('/printers/diagnostic', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  // Plate Detection - Multi-reference calibration (stores up to 5 references per printer)
  checkPlateEmpty: (printerId: number, options?: { useExternal?: boolean; includeDebugImage?: boolean }) => {
    const params = new URLSearchParams();
    // Only forward use_external when the caller explicitly sets it. Omitted →
    // backend derives the default from the printer's external_camera_enabled
    // setting so calibration and runtime checks use the same camera (#1359).
    if (options?.useExternal !== undefined) {
      params.set('use_external', String(options.useExternal));
    }
    params.set('include_debug_image', String(options?.includeDebugImage ?? false));
    return request<PlateDetectionResult>(
      `/printers/${printerId}/camera/check-plate?${params.toString()}`
    );
  },
  calibratePlateDetection: (printerId: number, options?: { label?: string; useExternal?: boolean }) => {
    const params = new URLSearchParams();
    if (options?.label) params.set('label', options.label);
    if (options?.useExternal !== undefined) {
      params.set('use_external', String(options.useExternal));
    }
    return request<CalibrationResult & { index: number }>(
      `/printers/${printerId}/camera/plate-detection/calibrate?${params.toString()}`,
      { method: 'POST' }
    );
  },
  getPlateReferences: (printerId: number) => {
    return request<{
      references: PlateReference[];
      max_references: number;
    }>(`/printers/${printerId}/camera/plate-detection/references`);
  },
  getPlateReferenceThumbnailUrl: (printerId: number, index: number) =>
    withStreamToken(`${API_BASE}/printers/${printerId}/camera/plate-detection/references/${index}/thumbnail`),
  updatePlateReferenceLabel: (printerId: number, index: number, label: string) => {
    const params = new URLSearchParams();
    params.set('label', label);
    return request<{ success: boolean; index: number; label: string }>(
      `/printers/${printerId}/camera/plate-detection/references/${index}?${params.toString()}`,
      { method: 'PUT' }
    );
  },
  deletePlateReference: (printerId: number, index: number) => {
    return request<{ success: boolean; message: string }>(
      `/printers/${printerId}/camera/plate-detection/references/${index}`,
      { method: 'DELETE' }
    );
  },

  // External Links
  getExternalLinks: () => request<ExternalLink[]>('/external-links/'),
  getExternalLink: (id: number) => request<ExternalLink>(`/external-links/${id}`),
  createExternalLink: (data: ExternalLinkCreate) =>
    request<ExternalLink>('/external-links/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateExternalLink: (id: number, data: ExternalLinkUpdate) =>
    request<ExternalLink>(`/external-links/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteExternalLink: (id: number) =>
    request<{ message: string }>(`/external-links/${id}`, { method: 'DELETE' }),
  uploadExternalLinkIcon: async (id: number, file: File): Promise<ExternalLink> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/external-links/${id}/icon`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteExternalLinkIcon: (id: number) =>
    request<ExternalLink>(`/external-links/${id}/icon`, { method: 'DELETE' }),
  getExternalLinkIconUrl: (id: number) => withMediaToken(`${API_BASE}/external-links/${id}/icon`),

  // Projects
  getProjects: (status?: string) => {
    const params = new URLSearchParams();
    if (status) params.set('status', status);
    return request<ProjectListItem[]>(`/projects/?${params}`);
  },
  getProject: (id: number) => request<Project>(`/projects/${id}`),
  createProject: (data: ProjectCreate) =>
    request<Project>('/projects/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateProject: (id: number, data: ProjectUpdate) =>
    request<Project>(`/projects/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteProject: (id: number) =>
    request<{ message: string }>(`/projects/${id}`, { method: 'DELETE' }),
  getProjectArchives: (id: number, limit = 100, offset = 0) =>
    request<Archive[]>(`/projects/${id}/archives?limit=${limit}&offset=${offset}`),
  // Per-file print status (#1897); files with every counter at 0 are omitted
  getProjectFileProgress: (id: number) =>
    request<ProjectFileProgress[]>(`/projects/${id}/file-progress`),
  addArchivesToProject: (projectId: number, archiveIds: number[]) =>
    request<{ message: string; count: number }>(`/projects/${projectId}/add-archives`, {
      method: 'POST',
      body: JSON.stringify({ archive_ids: archiveIds }),
    }),

  // #1155: Cover image
  // Browsers can't attach `Authorization: Bearer ...` to `<img src>`, so we
  // append the stream-token query string the same way archive thumbnails do.
  // `version` cache-busts the browser copy after a re-upload. It has to go on
  // before the token does: callers used to append their own `?v=` to the
  // returned URL, which already ended in `?token=…`, so the second `?` landed
  // inside the token value and the image 401'd whenever auth was enabled.
  getProjectCoverImageUrl: (projectId: number, version?: string | number) =>
    withMediaToken(
      `${API_BASE}/projects/${projectId}/cover-image${
        version === undefined ? '' : `?v=${encodeURIComponent(String(version))}`
      }`
    ),
  uploadProjectCoverImage: async (
    projectId: number,
    file: File
  ): Promise<{ status: string; filename: string; size: number }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/projects/${projectId}/cover-image`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteProjectCoverImage: (projectId: number) =>
    request<{ status: string }>(`/projects/${projectId}/cover-image`, { method: 'DELETE' }),

  // BOM (Bill of Materials)
  getProjectBOM: (projectId: number) =>
    request<BOMItem[]>(`/projects/${projectId}/bom`),
  createBOMItem: (projectId: number, data: BOMItemCreate) =>
    request<BOMItem>(`/projects/${projectId}/bom`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateBOMItem: (projectId: number, itemId: number, data: BOMItemUpdate) =>
    request<BOMItem>(`/projects/${projectId}/bom/${itemId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  deleteBOMItem: (projectId: number, itemId: number) =>
    request<{ status: string; message: string }>(`/projects/${projectId}/bom/${itemId}`, {
      method: 'DELETE',
    }),

  // Templates
  getTemplates: () => request<ProjectListItem[]>('/projects/templates/'),
  createTemplateFromProject: (projectId: number) =>
    request<Project>(`/projects/${projectId}/create-template`, { method: 'POST' }),
  createProjectFromTemplate: (templateId: number, name?: string) =>
    request<Project>(`/projects/from-template/${templateId}${name ? `?name=${encodeURIComponent(name)}` : ''}`, {
      method: 'POST',
    }),

  // Timeline
  getProjectTimeline: (projectId: number, limit = 50) =>
    request<TimelineEvent[]>(`/projects/${projectId}/timeline?limit=${limit}`),

  // Project Export/Import
  exportProjectJson: (projectId: number) =>
    request<ProjectExport>(`/projects/${projectId}/export?format=json`),
  importProject: (data: ProjectImport) =>
    request<Project>('/projects/import', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  importProjectFile: async (file: File): Promise<Project> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/projects/import/file`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  exportProjectZip: async (projectId: number): Promise<{ blob: Blob; filename: string }> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/projects/${projectId}/export`, {
      headers,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const contentDisposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(contentDisposition) || `project_${projectId}.zip`;
    const blob = await response.blob();
    return { blob, filename };
  },

  // API Keys
  getAPIKeys: () => request<APIKey[]>('/api-keys/'),
  createAPIKey: (data: APIKeyCreate) =>
    request<APIKeyCreateResponse>('/api-keys/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  deleteAPIKey: (id: number) =>
    request<{ message: string }>(`/api-keys/${id}`, { method: 'DELETE' }),

  // AMS History
  getAMSHistory: (printerId: number, amsId: number, hours = 24) =>
    request<AMSHistoryResponse>(`/ams-history/${printerId}/${amsId}?hours=${hours}`),

  // Printer heater (nozzle / bed / chamber) sensor history
  getPrinterSensorHistory: (printerId: number, hours = 24, kinds?: string[]) => {
    const params = new URLSearchParams({ hours: String(hours) });
    if (kinds && kinds.length > 0) params.set('kinds', kinds.join(','));
    return request<PrinterSensorHistoryResponse>(`/printer-sensor-history/${printerId}?${params.toString()}`);
  },

  // System Info
  getSystemInfo: () => request<SystemInfo>('/system/info'),
  getSystemHealth: () => request<SystemHealthResult>('/system/health'),
  getStorageUsage: (options?: { refresh?: boolean }) => {
    const params = new URLSearchParams();
    if (options?.refresh) {
      params.set('refresh', 'true');
    }
    const query = params.toString();
    return request<StorageUsageResponse>(`/system/storage-usage${query ? `?${query}` : ''}`);
  },

  // Library (File Manager)
  getLibraryFolders: () => request<LibraryFolderTree[]>('/library/folders'),
  createLibraryFolder: (data: LibraryFolderCreate) =>
    request<LibraryFolder>('/library/folders', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateLibraryFolder: (id: number, data: LibraryFolderUpdate) =>
    request<LibraryFolder>(`/library/folders/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteLibraryFolder: (id: number) =>
    request<{ status: string; message: string }>(`/library/folders/${id}`, { method: 'DELETE' }),
  createExternalFolder: (data: ExternalFolderCreate) =>
    request<LibraryFolder>('/library/folders/external', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  scanExternalFolder: (folderId: number) =>
    request<{ status: string; added: number; removed: number }>(`/library/folders/${folderId}/scan`, {
      method: 'POST',
    }),
  getLibraryFoldersByProject: (projectId: number) =>
    request<LibraryFolder[]>(`/library/folders/by-project/${projectId}`),
  getLibraryFoldersByArchive: (archiveId: number) => foldersByArchiveBatch(archiveId),

  getLibraryFiles: (
    folderId?: number | null,
    includeRoot = true,
    projectId?: number,
    scope?: 'internal' | 'external',
    recursive = false,
    tagIds: number[] = [],
    withVariantMembers = false,
  ) => {
    const params = new URLSearchParams();
    if (folderId !== undefined && folderId !== null) {
      params.set('folder_id', String(folderId));
    }
    if (projectId !== undefined) {
      params.set('project_id', String(projectId));
    }
    params.set('include_root', String(includeRoot));
    if (scope === 'internal') params.set('internal_only', 'true');
    else if (scope === 'external') params.set('external_only', 'true');
    // recursive=true expands the folder_id filter to include every descendant
    // folder (#1268). Only meaningful when folder_id is set; ignored server-side
    // otherwise. Off by default so non-search callers keep folder-scoped behavior.
    if (recursive) params.set('recursive', 'true');
    // Tag filter (#1268). Repeated ?tag_ids=N&tag_ids=M form for AND semantics
    // — backend joins the association table and HAVING COUNT(DISTINCT) matches
    // the array length. Tag filter intentionally bypasses folder scoping
    // server-side (cross-cutting design decision).
    for (const tagId of tagIds) {
      params.append('tag_ids', String(tagId));
    }
    // Also list the members of the groups in the result that sit in other
    // folders or outside the filter, flagged `variant_elsewhere` (#3628).
    if (withVariantMembers) params.set('with_variant_members', 'true');
    return request<LibraryFileListItem[]>(`/library/files?${params}`);
  },
  getLibraryFolderReadme: (folderId: number) =>
    request<{ filename: string; content: string; truncated: boolean }>(
      `/library/folders/${folderId}/readme`,
    ),

  // ============ Library tag catalog (#1268) ============
  getLibraryTags: () =>
    request<LibraryTag[]>('/library/tags'),
  createLibraryTag: (name: string) =>
    request<LibraryTag>('/library/tags', {
      method: 'POST',
      body: JSON.stringify({ name }),
    }),
  updateLibraryTag: (id: number, name: string) =>
    request<LibraryTag>(`/library/tags/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ name }),
    }),
  deleteLibraryTag: (id: number) =>
    request<void>(`/library/tags/${id}`, { method: 'DELETE' }),
  bulkAssignLibraryTags: (
    fileIds: number[],
    tagIds: number[],
    action: 'add' | 'remove' | 'replace',
  ) =>
    request<LibraryTagBulkAssignResult>('/library/tags/bulk-assign', {
      method: 'POST',
      body: JSON.stringify({ file_ids: fileIds, tag_ids: tagIds, action }),
    }),
  // ============ Variant groups (#671 / #2570) ============
  // "These files are the same job sliced for different printers." Consumed from
  // both ends: the queue picks a printer and needs the matching file, the File
  // Manager's print action has the printer and needs the same match.
  createVariantGroup: (
    members: { library_file_id: number; target_model?: string }[],
    name?: string,
  ) =>
    request<VariantGroup>('/library/variant-groups', {
      method: 'POST',
      body: JSON.stringify({ members, ...(name ? { name } : {}) }),
    }),
  getVariantGroup: (groupId: number) =>
    request<VariantGroup>(`/library/variant-groups/${groupId}`),
  // Ungroup: the files themselves are kept.
  deleteVariantGroup: (groupId: number) =>
    request<void>(`/library/variant-groups/${groupId}`, { method: 'DELETE' }),
  removeVariantGroupMember: (groupId: number, fileId: number) =>
    request<void>(`/library/variant-groups/${groupId}/members/${fileId}`, { method: 'DELETE' }),

  getLibraryFile: (id: number) => request<LibraryFile>(`/library/files/${id}`),
  uploadLibraryFile: async (
    file: File,
    folderId?: number | null,
    generateStlThumbnails: boolean = true,
    clearsPlate: boolean = false,
    externalSpoolOnly: boolean = false
  ): Promise<LibraryFileUploadResponse> => {
    const formData = new FormData();
    formData.append('file', file);
    const params = new URLSearchParams();
    if (folderId) params.set('folder_id', String(folderId));
    params.set('generate_stl_thumbnails', String(generateStlThumbnails));
    if (clearsPlate) params.set('clears_plate', 'true');
    if (externalSpoolOnly) params.set('external_spool_only', 'true');
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/library/files?${params}`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  extractZipFile: async (
    file: File,
    folderId?: number | null,
    preserveStructure: boolean = true,
    createFolderFromZip: boolean = false,
    generateStlThumbnails: boolean = true,
    clearsPlate: boolean = false,
    externalSpoolOnly: boolean = false
  ): Promise<ZipExtractResponse> => {
    const formData = new FormData();
    formData.append('file', file);
    const params = new URLSearchParams();
    if (folderId) params.set('folder_id', String(folderId));
    params.set('preserve_structure', String(preserveStructure));
    params.set('create_folder_from_zip', String(createFolderFromZip));
    params.set('generate_stl_thumbnails', String(generateStlThumbnails));
    if (clearsPlate) params.set('clears_plate', 'true');
    if (externalSpoolOnly) params.set('external_spool_only', 'true');
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/library/files/extract-zip?${params}`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  updateLibraryFile: (id: number, data: LibraryFileUpdate) =>
    request<LibraryFile>(`/library/files/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteLibraryFile: (id: number) =>
    request<{ status: string; message: string; trashed: boolean }>(`/library/files/${id}`, { method: 'DELETE' }),

  // ========== Library Trash (#1008) ==========
  previewLibraryPurge: (olderThanDays: number, includeNeverPrinted: boolean = true) =>
    request<LibraryPurgePreview>(
      `/library/purge/preview?older_than_days=${olderThanDays}&include_never_printed=${includeNeverPrinted}`,
    ),
  executeLibraryPurge: (olderThanDays: number, includeNeverPrinted: boolean = true) =>
    request<{ moved_to_trash: number }>('/library/purge', {
      method: 'POST',
      body: JSON.stringify({ older_than_days: olderThanDays, include_never_printed: includeNeverPrinted }),
    }),
  listLibraryTrash: (limit: number = 100, offset: number = 0) =>
    request<LibraryTrashListResponse>(`/library/trash?limit=${limit}&offset=${offset}`),
  restoreLibraryTrash: (fileId: number) =>
    request<{ status: string; id: number }>(`/library/trash/${fileId}/restore`, { method: 'POST' }),
  hardDeleteLibraryTrash: (fileId: number) =>
    request<{ status: string }>(`/library/trash/${fileId}`, { method: 'DELETE' }),
  emptyLibraryTrash: () => request<{ deleted: number }>('/library/trash', { method: 'DELETE' }),
  getLibraryTrashSettings: () =>
    request<LibraryTrashSettings>('/library/trash/settings'),
  updateLibraryTrashSettings: (body: LibraryTrashSettings) =>
    request<LibraryTrashSettings>('/library/trash/settings', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  getLibraryFileDownloadUrl: (id: number) => `${API_BASE}/library/files/${id}/download`,
  createLibrarySlicerToken: (fileId: number) =>
    request<{ token: string }>(`/library/files/${fileId}/slicer-token`, { method: 'POST' }),
  getLibrarySlicerDownloadUrl: (fileId: number, token: string, filename: string, fileType?: string | null) =>
    `${API_BASE}/library/files/${fileId}/dl/${token}/${encodeURIComponent(buildSlicerUrlFilename(filename, fileType))}`,
  downloadLibraryFile: async (id: number, filename?: string): Promise<void> => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/library/files/${id}/download`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    const disposition = response.headers.get('Content-Disposition');
    const downloadFilename = parseContentDispositionFilename(disposition) || filename || `file_${id}`;
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = downloadFilename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },
  getLibraryFileThumbnailUrl: (id: number) => withMediaToken(`${API_BASE}/library/files/${id}/thumbnail`),
  // Client-rendered preview thumbnail upload (#2976). STEP/PDF/spreadsheet
  // previews render in the browser; the first render is posted back so the
  // grid gets a thumbnail without a server-side renderer for those formats.
  uploadLibraryPreviewThumbnail: async (fileId: number, thumbnail: Blob): Promise<{ updated: boolean }> => {
    const formData = new FormData();
    formData.append('thumbnail', thumbnail, 'preview.png');
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/library/files/${fileId}/preview-thumbnail`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  getLibraryFilePlateThumbnail: (id: number, plateIndex: number) =>
    withMediaToken(`${API_BASE}/library/files/${id}/plate-thumbnail/${plateIndex}`),
  // Photos of the printed result (#3077) — same shape as the archive photo API.
  getLibraryFilePhotoUrl: (fileId: number, filename: string) =>
    withMediaToken(`${API_BASE}/library/files/${fileId}/photos/${encodeURIComponent(filename)}`),
  uploadLibraryFilePhoto: async (fileId: number, file: File): Promise<{ status: string; filename: string; photos: string[] }> => {
    const formData = new FormData();
    formData.append('file', file);
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/library/files/${fileId}/photos`, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    return response.json();
  },
  deleteLibraryFilePhoto: (fileId: number, filename: string) =>
    request<{ status: string; photos: string[] }>(`/library/files/${fileId}/photos/${encodeURIComponent(filename)}`, {
      method: 'DELETE',
    }),
  getLibraryFileGcodeUrl: (id: number) => `${API_BASE}/library/files/${id}/gcode`,
  moveLibraryFiles: (fileIds: number[], folderId: number | null) =>
    request<{ status: string; moved: number }>('/library/files/move', {
      method: 'POST',
      body: JSON.stringify({ file_ids: fileIds, folder_id: folderId }),
    }),
  bulkDeleteLibrary: (fileIds: number[], folderIds: number[]) =>
    request<{ deleted_files: number; deleted_folders: number }>('/library/bulk-delete', {
      method: 'POST',
      body: JSON.stringify({ file_ids: fileIds, folder_ids: folderIds }),
    }),
  getLibraryStats: () => request<LibraryStats>('/library/stats'),
  batchGenerateStlThumbnails: (options: {
    file_ids?: number[];
    folder_id?: number;
    all_missing?: boolean;
  }) =>
    request<BatchThumbnailResponse>('/library/generate-stl-thumbnails', {
      method: 'POST',
      body: JSON.stringify(options),
    }),
  combineLibraryFiles: (items: { file_id: number; copies: number }[], filename: string, folderId: number | null) =>
    request<LibraryFileUploadResponse>('/library/files/combine', {
      method: 'POST',
      body: JSON.stringify({ items, filename, folder_id: folderId }),
    }),
  getLibraryFilePlates: (fileId: number) =>
    request<LibraryFilePlatesResponse>(`/library/files/${fileId}/plates`),
  getLibraryFileFilamentRequirements: (
    fileId: number,
    plateId?: number,
    requestId?: string,
    /** Ask for one entry per project slot instead of only the slots this
     * plate consumes. The slice modal needs it: its filament list is
     * positional, so a source whose only used slot is 4 must still present
     * four rows or the user's pick is bound to slot 1 (#2712). Print-time
     * AMS matching must NOT set this — it wants the used-only list. */
    fullSlots?: boolean,
  ) => {
    const qs = new URLSearchParams();
    if (plateId !== undefined) qs.set('plate_id', String(plateId));
    if (requestId) qs.set('request_id', requestId);
    if (fullSlots) qs.set('full_slots', 'true');
    return request<{
      file_id: number;
      filename: string;
      filaments: Array<{
        slot_id: number;
        type: string;
        color: string;
        used_grams: number;
        used_meters: number;
        used_in_plate?: boolean;
        /** Slicer filament preset id, e.g. GFG03; '' when the 3MF names none. */
        tray_info_idx?: string;
      }>;
      /** The plate's mixed filaments, never part of `filaments` (#3901). */
      mixed_filaments?: MixedFilament[];
      /** The project has a variable layer height profile (#3919). */
      variable_layer_height?: boolean;
    }>(`/library/files/${fileId}/filament-requirements${qs.toString() ? `?${qs}` : ''}`);
  },

  /** Poll the sidecar's per-request progress snapshot via the Bambuddy
   * proxy. Used by the SliceModal's filament-discovery path so the inline
   * spinner + persistent toast can show "Generating G-code (45%)" while
   * the preview slice runs. Returns null on 404 (sidecar doesn't yet
   * have an entry — early race window — or it expired) so the poller
   * can keep trying. */
  getPreviewSliceProgress: async (requestId: string): Promise<SliceJobProgress | null> => {
    try {
      return await request<SliceJobProgress>(`/slicer/preview-progress/${encodeURIComponent(requestId)}`);
    } catch {
      return null;
    }
  },

  // GitHub Backup
  getGitHubBackupConfig: () =>
    request<GitHubBackupConfig | null>('/github-backup/config'),

  getGitHubBackupCloudAccounts: () =>
    request<CloudAccountCounts>('/github-backup/cloud-accounts'),

  saveGitHubBackupConfig: (config: GitHubBackupConfigCreate) =>
    request<GitHubBackupConfig>('/github-backup/config', {
      method: 'POST',
      body: JSON.stringify(config),
    }),

  updateGitHubBackupConfig: (config: Partial<GitHubBackupConfigCreate>) =>
    request<GitHubBackupConfig>('/github-backup/config', {
      method: 'PATCH',
      body: JSON.stringify(config),
    }),

  testGitHubConnection: (repoUrl: string, token: string, provider: GitProviderType = 'github') =>
    request<GitHubTestConnectionResponse>('/github-backup/test', {
      method: 'POST',
      body: JSON.stringify({ repo_url: repoUrl, token, provider }),
    }),

  testGitHubStoredConnection: () =>
    request<GitHubTestConnectionResponse>('/github-backup/test-stored', { method: 'POST' }),

  triggerGitHubBackup: () =>
    request<GitHubBackupTriggerResponse>('/github-backup/run', { method: 'POST' }),

  getGitHubBackupStatus: () =>
    request<GitHubBackupStatus>('/github-backup/status'),

  getGitHubBackupLogs: (limit: number = 50) =>
    request<GitHubBackupLog[]>(`/github-backup/logs?limit=${limit}`),

  clearGitHubBackupLogs: (keepLast: number = 10) =>
    request<{ deleted: number; message: string }>(`/github-backup/logs?keep_last=${keepLast}`, { method: 'DELETE' }),

  // Restore from a Git backup (#2656)
  getGitHubBackupCommits: (limit: number = 20) =>
    request<GitHubCommitListResponse>(`/github-backup/commits?limit=${limit}`),

  getGitHubRestorePreview: (ref: string = 'HEAD') =>
    request<GitHubRestorePreview>(`/github-backup/restore/preview?ref=${encodeURIComponent(ref)}`),

  restoreFromGitHub: (payload: GitHubRestoreRequest) =>
    request<GitHubRestoreResponse>('/github-backup/restore', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Scheduled local backups
  getLocalBackupStatus: () =>
    request<LocalBackupStatus>('/local-backup/status'),

  triggerLocalBackup: () =>
    request<{ success: boolean; message: string; filename?: string; missing_files?: number }>('/local-backup/run', { method: 'POST' }),

  checkLocalBackupPath: () =>
    request<LocalBackupPathCheck>('/local-backup/path-check'),

  getLocalBackups: () =>
    request<LocalBackupFile[]>('/local-backup/backups'),

  downloadLocalBackup: async (filename: string): Promise<{ blob: Blob; filename: string }> => {
    const response = await fetch(`${API_BASE}/local-backup/backups/${encodeURIComponent(filename)}/download`, {
      headers: authToken ? { 'Authorization': `Bearer ${authToken}` } : {},
    });
    if (!response.ok) throw new Error('Download failed');
    const blob = await response.blob();
    return { blob, filename };
  },

  restoreLocalBackup: (filename: string) =>
    request<{ success: boolean; message: string }>(`/local-backup/backups/${encodeURIComponent(filename)}/restore`, { method: 'POST' }),

  deleteLocalBackup: (filename: string) =>
    request<{ success: boolean; message: string }>(`/local-backup/backups/${encodeURIComponent(filename)}`, { method: 'DELETE' }),

  // Obico AI failure detection
  getObicoStatus: () =>
    request<ObicoStatus>('/obico/status'),

  getObicoPrinterStatus: () =>
    request<ObicoPrinterStatus>('/obico/printer-status'),

  // `token` is sent as-is, so an empty string tests with no token at all.
  // Omitting the argument makes the backend fall back to the saved token.
  testObicoConnection: (url: string, token?: string) =>
    request<ObicoTestConnection>('/obico/test-connection', {
      method: 'POST',
      body: JSON.stringify(token === undefined ? { url } : { url, token }),
    }),

  // OctoEverywhere AI failure detection
  getOctoEverywhereStatus: () =>
    request<OctoEverywhereStatus>('/octoeverywhere/status'),

  getOctoEverywherePrinterStatus: () =>
    request<OctoEverywherePrinterStatus>('/octoeverywhere/printer-status'),

  // An omitted key uses the saved key; an explicit empty key is rejected.
  testOctoEverywhereConnection: (apiKey?: string, confidence?: OctoEverywhereConfidence) =>
    request<OctoEverywhereTestConnection>('/octoeverywhere/test-connection', {
      method: 'POST',
      body: JSON.stringify({ api_key: apiKey, confidence }),
    }),

  // Slicer API — slice in the background. Both endpoints return 202 + a
  // job_id; poll /slice-jobs/{id} until status is `completed` or `failed`.
  sliceLibraryFile: (fileId: number, body: SliceRequest) =>
    request<SliceJobEnqueueResponse>(`/library/files/${fileId}/slice`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  sliceArchive: (archiveId: number, body: SliceRequest) =>
    request<SliceJobEnqueueResponse>(`/archives/${archiveId}/slice`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getSliceJob: (jobId: number) =>
    request<SliceJobState>(`/slice-jobs/${jobId}`),
  // Actual slicer output 3MF, held only in memory. These are previews, not
  // background slice jobs and never create a file or archive in Bambuddy.
  previewLibraryGeometry: (fileId: number, body: SliceRequest, signal?: AbortSignal) =>
    postForBlob(`/library/files/${fileId}/geometry-preview`, body, signal),
  previewArchiveGeometry: (archiveId: number, body: SliceRequest, signal?: AbortSignal) =>
    postForBlob(`/archives/${archiveId}/geometry-preview`, body, signal),

  // Unified slicer-preset listing — cloud + local + standard, deduped by name.
  // Used by the SliceModal; see UnifiedPresetsResponse for the shape and
  // backend/app/api/routes/slicer_presets.py for the priority rules.
  // `refresh` bypasses the in-process cloud and bundled-preset caches on the
  // backend; the SliceModal's Refresh button passes true so a preset deleted
  // in Bambu Studio or Bambu Handy shows up without the 5-min TTL wait.
  getSlicerPresets: (options?: { refresh?: boolean }) =>
    request<UnifiedPresetsResponse>(
      options?.refresh ? '/slicer/presets?refresh=true' : '/slicer/presets',
    ),

  // Slicer Pipelines (#1425) — preset bundles the SliceModal can apply in
  // one click. CRUD is gated on PIPELINES_READ / PIPELINES_WRITE.
  listSlicerPipelines: () =>
    request<SlicerPipelinesListResponse>('/slicer-pipelines/'),
  createSlicerPipeline: (data: SlicerPipelineCreateRequest) =>
    request<SlicerPipeline>('/slicer-pipelines/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateSlicerPipeline: (id: number, data: SlicerPipelineUpdateRequest) =>
    request<SlicerPipeline>(`/slicer-pipelines/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteSlicerPipeline: (id: number) =>
    request<void>(`/slicer-pipelines/${id}`, { method: 'DELETE' }),
  checkPipelineEligibility: (
    pipelineId: number,
    source: { kind: 'libraryFile'; id: number } | { kind: 'archive'; id: number },
  ) =>
    request<PipelineEligibilityReport>(`/slicer-pipelines/${pipelineId}/check-eligibility`, {
      method: 'POST',
      body: JSON.stringify(
        source.kind === 'libraryFile'
          ? { source_library_file_id: source.id }
          : { source_archive_id: source.id },
      ),
    }),
  runPipeline: (
    pipelineId: number,
    source: { kind: 'libraryFile'; id: number } | { kind: 'archive'; id: number },
    force = false,
    copies = 1,
  ) =>
    request<PipelineRun>(`/slicer-pipelines/${pipelineId}/run`, {
      method: 'POST',
      body: JSON.stringify({
        ...(source.kind === 'libraryFile'
          ? { source_library_file_id: source.id }
          : { source_archive_id: source.id }),
        force,
        copies,
      }),
    }),
  listPipelineRuns: (pipelineId: number, limit = 5) =>
    request<PipelineRunListResponse>(
      `/slicer-pipelines/${pipelineId}/runs?limit=${limit}`,
    ),
  // Dashboard list across all pipelines (#1425 PR C).
  listAllPipelineRuns: (params: {
    limit?: number;
    offset?: number;
    pipelineId?: number;
    status?: string;
    targetPrinterId?: number;
    targetModelClass?: string;
  } = {}) => {
    const search = new URLSearchParams();
    if (params.limit) search.set('limit', String(params.limit));
    if (params.offset) search.set('offset', String(params.offset));
    if (params.pipelineId) search.set('pipeline_id', String(params.pipelineId));
    if (params.status) search.set('status', params.status);
    if (params.targetPrinterId) search.set('target_printer_id', String(params.targetPrinterId));
    if (params.targetModelClass) search.set('target_model_class', params.targetModelClass);
    const q = search.toString();
    return request<PipelineRunListResponse>(
      `/pipeline-runs${q ? '?' + q : ''}`,
    );
  },
  // Clear terminal pipeline runs (#1425 PR C polish). Deletes all runs in
  // a terminal state (completed/failed/cancelled/partial_failure); in-flight
  // runs are preserved.
  clearTerminalPipelineRuns: () =>
    request<{ deleted: number }>('/pipeline-runs/clear', { method: 'POST' }),
  cancelPipelineRun: (runId: number) =>
    request<PipelineRun>(`/pipeline-runs/${runId}/cancel`, { method: 'POST' }),
  retryFailedPipelineRun: (runId: number) =>
    request<PipelineRun>(`/pipeline-runs/${runId}/retry-failed`, { method: 'POST' }),

  // Canonical Bambu printer-model registry — "Bambu Lab <model>" → short code.
  // Single source of truth shared with backend (PRINTER_MODEL_MAP); the
  // SliceModal uses this to classify cloud / standard presets by their
  // `@BBL <code>` suffix against the selected printer-preset name (#1325).
  getSlicerPrinterModels: () =>
    request<Record<string, string>>('/slicer/printer-models'),
  getSlicerLoadedSpools: () =>
    request<LoadedSpoolsResponse>('/slicer/loaded-spools'),

  /**
   * Effective values of a process preset, with its `inherits:` chain flattened
   * by the slicer sidecar. Powers the slice modal's settings panel, which would
   * otherwise show the option schema's compiled-in defaults (a preset setting a
   * 0.42mm line width appears as the C++ default of 0).
   *
   * `resolved: false` means the values could not be obtained -- sidecar offline,
   * too old for the endpoint, or slicing not configured -- and the caller should
   * fall back to schema defaults rather than treat it as a failure.
   */
  getSlicerPresetValues: (ref: PresetRef) =>
    request<SlicerPresetValues>(
      `/slicer/preset-values?source=${encodeURIComponent(ref.source)}&id=${encodeURIComponent(ref.id)}`,
    ),

  // Local Presets (OrcaSlicer imports)
  getLocalPresets: () =>
    request<LocalPresetsResponse>('/local-presets/'),
  importLocalPresets: (formData: FormData) =>
    fetch(`${API_BASE}/local-presets/import`, {
      method: 'POST',
      headers: authToken ? { 'Authorization': `Bearer ${authToken}` } : {},
      body: formData,
    }).then(async (res) => {
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      return res.json() as Promise<ImportResponse>;
    }),
  deleteLocalPreset: (id: number) =>
    request<{ success: boolean }>(`/local-presets/${id}`, { method: 'DELETE' }),
};

// AMS History types
export interface AMSHistoryPoint {
  recorded_at: string;
  humidity: number | null;
  humidity_raw: number | null;
  temperature: number | null;
}

export interface AMSHistoryResponse {
  printer_id: number;
  ams_id: number;
  data: AMSHistoryPoint[];
  min_humidity: number | null;
  max_humidity: number | null;
  avg_humidity: number | null;
  min_temperature: number | null;
  max_temperature: number | null;
  avg_temperature: number | null;
}

export type HeaterSensorKind = 'nozzle' | 'nozzle_2' | 'bed' | 'chamber';

export interface HeaterHistoryPoint {
  recorded_at: string;
  value: number | null;
  target: number | null;
}

export interface HeaterSeries {
  sensor_kind: HeaterSensorKind;
  data: HeaterHistoryPoint[];
  min_value: number | null;
  max_value: number | null;
  avg_value: number | null;
}

export interface PrinterSensorHistoryResponse {
  printer_id: number;
  series: HeaterSeries[];
}

// System Info types
export interface SystemInfo {
  app: {
    version: string;
    base_dir: string;
    archive_dir: string;
  };
  database: {
    engine: string;
    version: string;
    archives: number;
    archives_completed: number;
    archives_failed: number;
    archives_printing: number;
    printers: number;
    filaments: number;
    projects: number;
    smart_plugs: number;
    total_print_time_seconds: number;
    total_print_time_formatted: string;
    total_filament_grams: number;
    total_filament_kg: number;
  };
  printers: {
    total: number;
    connected: number;
    connected_list: Array<{
      id: number;
      name: string;
      state: string;
      model: string;
    }>;
  };
  storage: {
    archive_size_bytes: number;
    archive_size_formatted: string;
    database_size_bytes: number;
    database_size_formatted: string;
    disk_total_bytes: number;
    disk_total_formatted: string;
    disk_used_bytes: number;
    disk_used_formatted: string;
    disk_free_bytes: number;
    disk_free_formatted: string;
    disk_percent_used: number;
  };
  system: {
    platform: string;
    platform_release: string;
    platform_version: string;
    architecture: string;
    hostname: string;
    python_version: string;
    uptime_seconds: number;
    uptime_formatted: string;
    boot_time: string;
  };
  memory: {
    total_bytes: number;
    total_formatted: string;
    available_bytes: number;
    available_formatted: string;
    used_bytes: number;
    used_formatted: string;
    percent_used: number;
  };
  cpu: {
    count: number;
    count_logical: number;
    percent: number;
  };
}

export interface StorageUsageCategory {
  key: string;
  label: string;
  bytes: number;
  formatted: string;
  percent_of_total: number;
}

export interface StorageUsageOtherItem {
  bucket: string;
  label: string;
  kind: 'system' | 'data';
  deletable: boolean;
  bytes: number;
  formatted: string;
  percent_of_total: number;
}

export interface StorageUsageResponse {
  roots: string[];
  total_bytes: number;
  total_formatted: string;
  categories: StorageUsageCategory[];
  other_breakdown: StorageUsageOtherItem[];
  scan_errors: number;
  generated_at: string;
  cache: {
    hit: boolean;
    age_seconds: number;
    max_age_seconds: number;
  };
}

// Library (File Manager) types
export interface LibraryFolderTree {
  id: number;
  name: string;
  parent_id: number | null;
  project_id: number | null;
  archive_id: number | null;
  project_name: string | null;
  archive_name: string | null;
  is_external: boolean;
  external_path: string | null;
  external_readonly: boolean;
  file_count: number;
  // max(folder.updated_at, max(immediate-child file.updated_at)). Used by
  // the File Manager folder tree's "sort by recent activity" mode (#1770).
  latest_activity_at: string | null;
  // Ownership (#3201). can_* are for the current user: what the File
  // Manager may offer on this folder. The backend enforces the same rules.
  created_by_id: number | null;
  shared: boolean;
  can_write: boolean;
  can_rename: boolean;
  can_delete: boolean;
  children: LibraryFolderTree[];
}

export interface LibraryFolder {
  id: number;
  name: string;
  parent_id: number | null;
  project_id: number | null;
  archive_id: number | null;
  project_name: string | null;
  archive_name: string | null;
  is_external: boolean;
  external_path: string | null;
  external_readonly: boolean;
  external_show_hidden: boolean;
  file_count: number;
  latest_activity_at: string | null;
  // Ownership (#3201). can_* are for the current user: what the File
  // Manager may offer on this folder. The backend enforces the same rules.
  created_by_id: number | null;
  shared: boolean;
  can_write: boolean;
  can_rename: boolean;
  can_delete: boolean;
  created_at: string;
  updated_at: string;
}

export interface LibraryFolderCreate {
  name: string;
  parent_id?: number | null;
  project_id?: number | null;
  archive_id?: number | null;
}

export interface ExternalFolderCreate {
  name: string;
  external_path: string;
  readonly?: boolean;
  show_hidden?: boolean;
  parent_id?: number | null;
}

export interface LibraryFolderUpdate {
  name?: string;
  parent_id?: number | null;
  project_id?: number | null;  // 0 to unlink
  archive_id?: number | null;  // 0 to unlink
  shared?: boolean;  // library:update_all only (#3201)
}

export interface LibraryFileDuplicate {
  id: number;
  filename: string;
  folder_id: number | null;
  folder_name: string | null;
  created_at: string;
}

export interface LibraryFile {
  id: number;
  // The file ends with a plate change or push-off (#3576)
  clears_plate: boolean;
  // Prints from the external spool only, never from an AMS (#4128)
  external_spool_only: boolean;
  folder_id: number | null;
  folder_name: string | null;
  project_id: number | null;
  project_name: string | null;
  is_external: boolean;
  filename: string;
  file_path: string;
  file_type: string;
  file_size: number;
  file_hash: string | null;
  thumbnail_path: string | null;
  metadata: Record<string, unknown> | null;
  print_count: number;
  last_printed_at: string | null;
  notes: string | null;
  // User link + photos of the printed result (#3077); source_url is the
  // read-only import provenance (MakerWorld).
  external_url: string | null;
  photos: string[];
  source_url: string | null;
  duplicates: LibraryFileDuplicate[] | null;
  duplicate_count: number;
  // User tracking (Issue #206)
  created_by_id: number | null;
  created_by_username: string | null;
  created_at: string;
  updated_at: string;
  // Metadata fields
  print_name: string | null;
  print_time_seconds: number | null;
  filament_used_grams: number | null;
  sliced_for_model: string | null;
}

export interface LibraryTagSummary {
  id: number;
  name: string;
}

export interface LibraryFileListItem {
  id: number;
  clears_plate: boolean;
  // Prints from the external spool only, never from an AMS (#4128)
  external_spool_only: boolean;
  folder_id: number | null;
  is_external: boolean;
  filename: string;
  file_type: string;
  file_size: number;
  thumbnail_path: string | null;
  print_count: number;
  duplicate_count: number;
  // User tracking (Issue #206)
  created_by_id: number | null;
  created_by_username: string | null;
  created_at: string;
  // Real on-disk modification time (#2680). Null for managed uploads; the date
  // sort and "Modified" column use `fs_modified_at ?? created_at`.
  fs_modified_at: string | null;
  print_name: string | null;
  print_time_seconds: number | null;
  filament_used_grams: number | null;
  sliced_for_model: string | null;
  // Tags assigned to this file (#1268). The backend always emits an empty
  // array when a file has no tags, but the field is typed optional so any
  // legacy code path (or mock) that constructs a LibraryFileListItem without
  // it doesn't crash the renderer. Read sites use `file.tags ?? []`.
  tags?: LibraryTagSummary[];
  // Variant grouping (#671 / #2570). `variant_count` is the size of the whole
  // group, which may include files in other folders — never the number of
  // matching rows on screen. 0 when the file is not grouped.
  variant_group_id?: number | null;
  variant_count?: number;
  // Only with `with_variant_members=true` (#3628): the group's name and this
  // file's place in it, whether the caller may change the group (ungroup it,
  // take a version out; false when the server would refuse), whether the file
  // was appended from outside the listing's folder or filter, and the folder
  // it sits in then.
  variant_group_name?: string | null;
  variant_position?: number | null;
  variant_group_editable?: boolean | null;
  variant_elsewhere?: boolean;
  folder_name?: string | null;
  // Metadata indicators (#3077). Optional for the same reason as `tags`: older
  // mocks construct list items without them. Read sites default to falsy.
  external_url?: string | null;
  has_notes?: boolean;
  photo_count?: number;
}

// Variant groups (#671 / #2570): the same job sliced for different printers.
export interface VariantGroupMember {
  library_file_id: number;
  filename: string;
  target_model: string;
  position: number;
  // The member file clears its own plate (#3576)
  clears_plate: boolean;
  // Prints from the external spool only, never from an AMS (#4128)
  external_spool_only: boolean;
}

export interface VariantGroup {
  id: number;
  name: string;
  /** In priority order — index 0 wins when several printers are free at once. */
  members: VariantGroupMember[];
}

// Library tag catalog (#1268)
export interface LibraryTag {
  id: number;
  name: string;
  file_count: number;
  created_at: string;
  updated_at: string;
}

export interface LibraryTagBulkAssignResult {
  files_updated: number;
  associations_added: number;
  associations_removed: number;
}

export interface LibraryFileUpdate {
  filename?: string;
  folder_id?: number | null;
  project_id?: number | null;
  notes?: string | null;
  external_url?: string | null;
  clears_plate?: boolean;
  // Prints from the external spool only (#4128); omitted like clears_plate
  external_spool_only?: boolean;
}

// Library trash (#1008)
export interface LibraryTrashItem {
  id: number;
  filename: string;
  file_size: number;
  thumbnail_path: string | null;
  folder_id: number | null;
  folder_name: string | null;
  created_by_id: number | null;
  created_by_username: string | null;
  deleted_at: string;
  auto_purge_at: string;
}

export interface LibraryTrashListResponse {
  items: LibraryTrashItem[];
  total: number;
  retention_days: number;
}

export interface LibraryPurgePreview {
  count: number;
  total_bytes: number;
  sample_filenames: string[];
  older_than_days: number;
  include_never_printed: boolean;
}

export interface LibraryTrashSettings {
  retention_days: number;
  auto_purge_enabled: boolean;
  auto_purge_days: number;
  auto_purge_include_never_printed: boolean;
}

export interface ArchivePurgePreview {
  count: number;
  total_bytes: number;
  sample_filenames: string[];
  older_than_days: number;
  /** Favourites past the cutoff, which the purge keeps (#3700). */
  favorites_kept: number;
}

export interface ArchiveMergeMember {
  id: number;
  print_name: string | null;
  filename: string;
  created_at: string | null;
  run_count: number;
}

/** Why a group is left out: at work now, or holding files only one can keep. */
export type ArchiveMergeSkip = 'busy' | 'conflicting_files' | 'failed' | 'not_a_group';

export interface ArchiveMergeGroup {
  survivor: ArchiveMergeMember;
  merged: ArchiveMergeMember[];
  skipped: ArchiveMergeSkip | null;
}

export interface ArchiveMergePreview {
  groups: ArchiveMergeGroup[];
}

export interface ArchiveMergeResult {
  merged: { survivor_id: number; merged_ids: number[] }[];
  skipped: { survivor_id: number; reason: ArchiveMergeSkip }[];
}

export interface ArchivePurgeSettings {
  enabled: boolean;
  days: number;
  // #1390: when true, bulk-deletes the linked PrintLogEntry rows so the
  // contribution drops from Quick Stats too. Default false — soft-delete,
  // Quick Stats preserved.
  purge_stats: boolean;
}

export interface LibraryFileUploadResponse {
  id: number;
  filename: string;
  file_type: string;
  file_size: number;
  thumbnail_path: string | null;
  duplicate_of: number | null;
  metadata: Record<string, unknown> | null;
}

export interface LibraryStats {
  total_files: number;
  total_folders: number;
  total_size_bytes: number;
  files_by_type: Record<string, number>;
  total_prints: number;
  disk_free_bytes: number;
  disk_total_bytes: number;
  disk_used_bytes: number;
}

export interface ZipExtractResult {
  filename: string;
  file_id: number;
  folder_id: number | null;
}

export interface ZipExtractError {
  filename: string;
  error: string;
}

export interface ZipExtractResponse {
  extracted: number;
  folders_created: number;
  files: ZipExtractResult[];
  errors: ZipExtractError[];
}

// STL Thumbnail Generation types
export interface BatchThumbnailResult {
  file_id: number;
  filename: string;
  success: boolean;
  error?: string | null;
}

export interface BatchThumbnailResponse {
  processed: number;
  succeeded: number;
  failed: number;
  results: BatchThumbnailResult[];
}

// Discovery types
export interface DiscoveredPrinter {
  serial: string;
  name: string;
  ip_address: string;
  model: string | null;
  discovered_at: string | null;
}

export interface DiscoveryStatus {
  running: boolean;
}

export interface DiscoveryInfo {
  is_docker: boolean;
  ssdp_running: boolean;
  scan_running: boolean;
  subnets: string[];
}

export interface SubnetScanStatus {
  running: boolean;
  scanned: number;
  total: number;
}

// Discovery API
export const discoveryApi = {
  getInfo: () => request<DiscoveryInfo>('/discovery/info'),

  startDiscovery: (duration: number = 10) =>
    request<DiscoveryStatus>(`/discovery/start?duration=${duration}`, { method: 'POST' }),

  stopDiscovery: () =>
    request<DiscoveryStatus>('/discovery/stop', { method: 'POST' }),

  getDiscoveredPrinters: () =>
    request<DiscoveredPrinter[]>('/discovery/printers'),

  // Subnet scanning (for Docker environments)
  startSubnetScan: (subnet: string, timeout: number = 1.0) =>
    request<SubnetScanStatus>('/discovery/scan', {
      method: 'POST',
      body: JSON.stringify({ subnet, timeout }),
    }),

  getScanStatus: () => request<SubnetScanStatus>('/discovery/scan/status'),

  stopSubnetScan: () =>
    request<SubnetScanStatus>('/discovery/scan/stop', { method: 'POST' }),
};

// Virtual Printer types
// Canonical wire values: `archive`, `review`, `queue`, `proxy`. The legacy
// `immediate` (→ archive) and `print_queue` (→ queue) names are still
// accepted by the backend so older API clients keep working, but new code
// should send the canonical names.
// 'archive' and 'immediate' are older names of 'library', 'print_queue' of 'queue'.
export type VirtualPrinterMode = 'library' | 'review' | 'queue' | 'proxy' | 'archive' | 'immediate' | 'print_queue';

export interface VirtualPrinterProxyStatus {
  running: boolean;
  target_host: string;
  ftp_port: number;
  mqtt_port: number;
  ftp_connections: number;
  mqtt_connections: number;
}

export interface VirtualPrinterStatus {
  enabled: boolean;
  running: boolean;
  mode: VirtualPrinterMode;
  name: string;
  serial: string;
  model: string;
  model_name: string;
  pending_files: number;
  target_printer_ip?: string;  // For proxy mode
  proxy?: VirtualPrinterProxyStatus;  // For proxy mode
}

export interface VirtualPrinterSettings {
  tailscale_disabled: boolean;
  archive_name_source: 'metadata' | 'filename';  // Source for archive's display name
  status: VirtualPrinterStatus;
}

export interface NetworkInterface {
  name: string;
  ip: string;
  netmask: string;
  subnet: string;
  is_alias?: boolean;
  label?: string;
}

export interface PendingUpload {
  id: number;
  filename: string;
  // Resolved name the review card should show — mirrors what archive_print
  // will eventually write to PrintArchive.print_name (#1152 follow-up). Falls
  // back to the stripped filename stem when the 3MF has no embedded title or
  // the operator has chosen the "filename" archive-name source.
  display_name: string;
  file_size: number;
  source_ip: string | null;
  status: string;
  tags: string | null;
  notes: string | null;
  project_id: number | null;
  uploaded_at: string;
}

// Virtual Printer API
export const virtualPrinterApi = {
  getSettings: () => request<VirtualPrinterSettings>('/settings/virtual-printer'),

  updateSettings: (data: {
    tailscale_disabled?: boolean;
    archive_name_source?: 'metadata' | 'filename';
  }) => {
    const params = new URLSearchParams();
    if (data.tailscale_disabled !== undefined) params.set('tailscale_disabled', String(data.tailscale_disabled));
    if (data.archive_name_source !== undefined) params.set('archive_name_source', data.archive_name_source);

    return request<VirtualPrinterSettings>(`/settings/virtual-printer?${params.toString()}`, {
      method: 'PUT',
    });
  },
};

// Multi Virtual Printer API
export interface VirtualPrinterConfig {
  id: number;
  name: string;
  enabled: boolean;
  mode: VirtualPrinterMode;
  model: string | null;
  model_name: string | null;
  access_code_set: boolean;
  serial: string;
  target_printer_id: number | null;
  // File Manager folder uploads land in; null = the shared "Virtual Printer" folder.
  library_folder_id: number | null;
  // Queue mode: remove the file from the File Manager once its print starts.
  queue_remove_after_print: boolean;
  auto_dispatch: boolean;
  queue_force_color_match: boolean;
  save_ams_mapping: boolean;
  gcode_injection: boolean;
  tailscale_disabled: boolean;
  bind_ip: string | null;
  remote_interface_ip: string | null;
  position: number;
  status: { running: boolean; pending_files: number; proxy?: VirtualPrinterProxyStatus };
}

export interface VirtualPrinterListResponse {
  printers: VirtualPrinterConfig[];
  models: Record<string, string>;
  // Serial family (first 3 characters) per model code: tells apart codes of one name (H2C: O1C 094, O1C2 31B).
  model_serial_prefixes?: Record<string, string>;
}

export const multiVirtualPrinterApi = {
  list: () => request<VirtualPrinterListResponse>('/virtual-printers'),

  get: (id: number) => request<VirtualPrinterConfig>(`/virtual-printers/${id}`),

  create: (data: {
    name?: string;
    enabled?: boolean;
    mode?: string;
    model?: string;
    access_code?: string;
    target_printer_id?: number;
    auto_dispatch?: boolean;
    queue_force_color_match?: boolean;
    save_ams_mapping?: boolean;
    gcode_injection?: boolean;
    bind_ip?: string;
    remote_interface_ip?: string;
  }) =>
    request<VirtualPrinterConfig>('/virtual-printers', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  update: (id: number, data: {
    name?: string;
    enabled?: boolean;
    mode?: string;
    model?: string;
    access_code?: string;
    // null clears the target (a queue VP then sends to any printer of its model).
    target_printer_id?: number | null;
    // null: back to the shared "Virtual Printer" folder.
    library_folder_id?: number | null;
    queue_remove_after_print?: boolean;
    auto_dispatch?: boolean;
    queue_force_color_match?: boolean;
    save_ams_mapping?: boolean;
    gcode_injection?: boolean;
    tailscale_disabled?: boolean;
    bind_ip?: string;
    remote_interface_ip?: string;
  }) =>
    request<VirtualPrinterConfig>(`/virtual-printers/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  remove: (id: number) =>
    request<{ detail: string; id: number }>(`/virtual-printers/${id}`, {
      method: 'DELETE',
    }),

  getTailscaleStatus: () =>
    request<TailscaleStatusResponse>('/virtual-printers/tailscale-status'),

  getCaCertificate: () =>
    request<VPCaCertificate>('/virtual-printers/ca-certificate'),

  // The signed-in user's personal access code (#1430); renewing replaces it.
  getMyAccessCode: () => request<{ code: string }>('/virtual-printers/my-access-code'),
  renewMyAccessCode: () => request<{ code: string }>('/virtual-printers/my-access-code', { method: 'POST' }),

  // What the signed-in user enters in their slicer (#3602).
  getConnectInfo: () => request<VPConnectInfo>('/virtual-printers/connect-info'),

  // A script that adds the CA to Bambu Studio and OrcaSlicer, with the CA
  // written into it: 'windows' (.cmd) or 'unix' (.sh, Linux and macOS).
  getCaCertificateInstaller: (platform: 'windows' | 'unix') =>
    request<{ filename: string; content: string }>(`/virtual-printers/ca-certificate/installer/${platform}`),

  diagnose: (id: number) =>
    request<VPDiagnosticResult>(`/virtual-printers/${id}/diagnostic`),
};

/** A virtual printer the signed-in user may send to with their personal code (#3602). */
export interface VPConnectPrinter {
  id: number;
  name: string;
  mode: 'library' | 'review' | 'queue';
  model: string;
  model_name: string;
  serial: string;
  address: string;
  target_printer_name: string | null;
  running: boolean;
}

export interface VPConnectInfo {
  auth_enabled: boolean;
  instructions: string;
  printers: VPConnectPrinter[];
}

/** The shared CA certificate every virtual printer presents — imported once
 *  into the slicer's trust store. Only the public certificate is returned. */
export interface VPCaCertificate {
  pem: string;
  fingerprint_sha256: string;
  not_valid_after: string;
}

export type VPDiagnosticStatus = 'pass' | 'fail' | 'warn' | 'skip';

export interface VPDiagnosticCheck {
  id:
    | 'enabled'
    | 'running'
    | 'bind_interface'
    | 'access_code'
    | 'target_printer'
    | 'port_ftps'
    | 'port_mqtt'
    | 'port_bind'
    | 'privileged_ports'
    | 'certificate'
    | 'slicer_trust';
  status: VPDiagnosticStatus;
  params: Record<string, string | number>;
}

export interface VPDiagnosticResult {
  vp_id: number;
  vp_name: string;
  mode: string;
  overall: 'ok' | 'warnings' | 'problems';
  checks: VPDiagnosticCheck[];
}

export interface TailscaleStatusResponse {
  available: boolean;
  fqdn: string;
  hostname: string;
  tailnet_name: string;
  tailscale_ips: string[];
  error: string | null;
}

// Pending Uploads API
export const pendingUploadsApi = {
  list: () => request<PendingUpload[]>('/pending-uploads/'),

  getCount: () => request<{ count: number }>('/pending-uploads/count'),

  get: (id: number) => request<PendingUpload>(`/pending-uploads/${id}`),

  // Approve: the file goes to its virtual printer's File Manager folder.
  archive: (id: number, data?: { tags?: string; notes?: string; project_id?: number }) =>
    request<{ id: number; filename: string; folder_id: number | null }>(`/pending-uploads/${id}/archive`, {
      method: 'POST',
      body: JSON.stringify(data || {}),
    }),

  discard: (id: number) =>
    request<{ success: boolean }>(`/pending-uploads/${id}`, { method: 'DELETE' }),

  archiveAll: () =>
    request<{ stored: number; failed: number }>('/pending-uploads/archive-all', { method: 'POST' }),

  discardAll: () =>
    request<{ discarded: number }>('/pending-uploads/discard-all', { method: 'DELETE' }),
};

// Firmware API Types
export interface AvailableFirmwareVersion {
  version: string;
  file_available: boolean;
  download_url: string | null;
  release_notes: string | null;
  release_time: string | null;
}

export interface FirmwareUpdateInfo {
  printer_id: number;
  printer_name: string;
  model: string | null;
  current_version: string | null;
  latest_version: string | null;
  update_available: boolean;
  download_url: string | null;
  release_notes: string | null;
  available_versions: AvailableFirmwareVersion[];
}

export interface FirmwareUploadPrepare {
  can_proceed: boolean;
  sd_card_present: boolean;
  sd_card_free_space: number;
  firmware_size: number;
  space_sufficient: boolean;
  update_available: boolean;
  current_version: string | null;
  latest_version: string | null;
  target_version: string | null;
  firmware_filename: string | null;
  errors: string[];
}

export interface FirmwareUploadStatus {
  status: 'idle' | 'preparing' | 'downloading' | 'uploading' | 'complete' | 'error';
  progress: number;
  message: string;
  error: string | null;
  firmware_filename: string | null;
  firmware_version: string | null;
}

// Firmware API
export const firmwareApi = {
  checkUpdates: () =>
    request<{ updates: FirmwareUpdateInfo[]; updates_available: number }>('/firmware/updates'),

  checkPrinterUpdate: (printerId: number) => firmwareUpdateBatch(printerId),

  prepareUpload: (printerId: number, version?: string) =>
    request<FirmwareUploadPrepare>(
      `/firmware/updates/${printerId}/prepare${version ? `?version=${encodeURIComponent(version)}` : ''}`,
    ),

  startUpload: (printerId: number, version?: string) =>
    request<{ started: boolean; message: string }>(
      `/firmware/updates/${printerId}/upload${version ? `?version=${encodeURIComponent(version)}` : ''}`,
      { method: 'POST' },
    ),

  getUploadStatus: (printerId: number) =>
    request<FirmwareUploadStatus>(`/firmware/updates/${printerId}/upload/status`),
};

// Support types
export interface DebugLoggingState {
  enabled: boolean;
  enabled_at: string | null;
  duration_seconds: number | null;
}

export interface LogEntry {
  timestamp: string;
  level: string;
  logger_name: string;
  message: string;
}

export interface LogsResponse {
  entries: LogEntry[];
  total_in_file: number;
  filtered_count: number;
}

// Support API
export const supportApi = {
  getDebugLoggingState: () =>
    request<DebugLoggingState>('/support/debug-logging'),

  setDebugLogging: (enabled: boolean) =>
    request<DebugLoggingState>('/support/debug-logging', {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),

  downloadSupportBundle: async () => {
    const headers: Record<string, string> = {};
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }
    const response = await fetch(`${API_BASE}/support/bundle`, { headers });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || `HTTP ${response.status}`);
    }
    // Get filename from Content-Disposition header or use default
    const disposition = response.headers.get('Content-Disposition');
    const filename = parseContentDispositionFilename(disposition) || 'bambuddy-support.zip';

    // Download the blob
    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },

  getLogs: (params?: { limit?: number; level?: string; search?: string }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', params.limit.toString());
    if (params?.level) searchParams.set('level', params.level);
    if (params?.search) searchParams.set('search', params.search);
    const query = searchParams.toString();
    return request<LogsResponse>(`/support/logs${query ? `?${query}` : ''}`);
  },

  clearLogs: () =>
    request<{ message: string }>('/support/logs', { method: 'DELETE' }),
};

// SpoolBuddy types
export interface SpoolBuddyDevice {
  id: number;
  device_id: string;
  hostname: string;
  ip_address: string;
  backend_url?: string | null;
  firmware_version: string | null;
  has_nfc: boolean;
  has_scale: boolean;
  tare_offset: number;
  calibration_factor: number;
  nfc_reader_type: string | null;
  nfc_connection: string | null;
  display_brightness: number;
  display_blank_timeout: number;
  scan_start_weight: number;
  has_backlight: boolean;
  last_calibrated_at: string | null;
  last_seen: string | null;
  pending_command: string | null;
  nfc_ok: boolean;
  scale_ok: boolean;
  uptime_s: number;
  update_status: string | null;
  update_message: string | null;
  system_stats: {
    os?: { os?: string; kernel?: string; arch?: string; python?: string };
    cpu_temp_c?: number;
    cpu_count?: number;
    load_avg?: number[];
    memory?: { total_mb?: number; available_mb?: number; used_mb?: number; percent?: number };
    disk?: { total_gb?: number; used_gb?: number; free_gb?: number; percent?: number };
    system_uptime_s?: number;
  } | null;
  online: boolean;
}

export interface DaemonUpdateCheck {
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
}

// SpoolBuddy API
export const spoolbuddyApi = {
  getDevices: () =>
    request<SpoolBuddyDevice[]>('/spoolbuddy/devices'),

  deleteDevice: (deviceId: string) =>
    request<{ status: string; device_id: string }>(`/spoolbuddy/devices/${deviceId}`, {
      method: 'DELETE',
    }),

  tare: (deviceId: string) =>
    request<{ status: string }>(`/spoolbuddy/devices/${deviceId}/calibration/tare`, {
      method: 'POST',
      body: '{}',
    }),

  setCalibrationFactor: (deviceId: string, knownWeightGrams: number, rawAdc: number, tareRawAdc?: number) =>
    request<{ tare_offset: number; calibration_factor: number }>(`/spoolbuddy/devices/${deviceId}/calibration/set-factor`, {
      method: 'POST',
      body: JSON.stringify({ known_weight_grams: knownWeightGrams, raw_adc: rawAdc, tare_raw_adc: tareRawAdc }),
    }),

  updateSpoolWeight: (spoolId: number, weightGrams: number) =>
    request<{ status: string; weight_used: number }>('/spoolbuddy/scale/update-spool-weight', {
      method: 'POST',
      body: JSON.stringify({ spool_id: spoolId, weight_grams: weightGrams }),
    }),

  updateDisplay: (deviceId: string, brightness: number, blankTimeout: number) =>
    request<{ status: string }>(`/spoolbuddy/devices/${deviceId}/display`, {
      method: 'PUT',
      body: JSON.stringify({ brightness, blank_timeout: blankTimeout }),
    }),

  updateScanStartWeight: (deviceId: string, grams: number) =>
    request<{ status: string; scan_start_weight: number }>(`/spoolbuddy/devices/${deviceId}/scale`, {
      method: 'PUT',
      body: JSON.stringify({ scan_start_weight: grams }),
    }),

  updateSystemConfig: (deviceId: string, backendUrl: string, apiKey?: string) =>
    request<{ status: string; message: string }>(`/spoolbuddy/devices/${deviceId}/system/config`, {
      method: 'POST',
      body: JSON.stringify({ backend_url: backendUrl, ...(apiKey ? { api_key: apiKey } : {}) }),
    }),

  checkDaemonUpdate: (deviceId: string) =>
    request<DaemonUpdateCheck>(`/spoolbuddy/devices/${deviceId}/update-check`),

  triggerUpdate: (deviceId: string) =>
    request<{ status: string; message: string }>(`/spoolbuddy/devices/${deviceId}/update`, {
      method: 'POST',
      body: '{}',
    }),

  getSSHPublicKey: () =>
    request<{ public_key: string }>('/spoolbuddy/ssh/public-key'),

  writeTag: (deviceId: string, spoolId: number) =>
    request<{ status: string; expires_in?: number; warnings?: string[] }>('/spoolbuddy/nfc/write-tag', {
      method: 'POST',
      body: JSON.stringify({ device_id: deviceId, spool_id: spoolId }),
    }),

  cancelWrite: (deviceId: string) =>
    request<{ status: string }>(`/spoolbuddy/devices/${deviceId}/cancel-write`, {
      method: 'POST',
      body: '{}',
    }),

  systemCommand: (deviceId: string, command: 'reboot' | 'shutdown' | 'restart_daemon' | 'restart_browser') =>
    request<{ status: string; command: string }>(`/spoolbuddy/devices/${deviceId}/system/command`, {
      method: 'POST',
      body: JSON.stringify({ command }),
    }),

  queueDiagnostics: (deviceId: string, type: 'nfc' | 'scale' | 'read_tag') =>
    request<{ status: string; diagnostic: string; message: string }>(
      `/spoolbuddy/diagnostics/${deviceId}/run?diagnostic=${type}`,
      { method: 'POST', body: '{}' }
    ),

  getDiagnosticResult: (deviceId: string, type: 'nfc' | 'scale' | 'read_tag') =>
    request<{ diagnostic: string; success: boolean; output: string; exit_code: number }>(
      `/spoolbuddy/diagnostics/${deviceId}/result?diagnostic=${type}`,
      { method: 'GET' }
    ),
};

export interface BugReportRequest {
  description: string;
  email?: string;
  screenshot_base64?: string;
  include_support_info?: boolean;
  debug_logs?: string;
}

export interface BugReportResponse {
  success: boolean;
  message: string;
  issue_url?: string;
  issue_number?: number;
}

export const bugReportApi = {
  submit: (data: BugReportRequest) =>
    request<BugReportResponse>('/bug-report/submit', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  startLogging: () =>
    request<{ started: boolean; was_debug: boolean }>('/bug-report/start-logging', {
      method: 'POST',
    }),
  stopLogging: (wasDebug: boolean) =>
    request<{ logs: string }>(`/bug-report/stop-logging?was_debug=${wasDebug}`, {
      method: 'POST',
    }),
};

export type AnnouncementLevel = 'info' | 'important' | 'critical';

export interface AnnouncementText {
  title: string;
  body: string;
  link_label?: string;
}

// One message from the Bambuddy maintainers. `texts` holds every language the
// message was written in; English is always there.
export interface Announcement {
  id: string;
  level: AnnouncementLevel;
  texts: Record<string, AnnouncementText>;
  link_url: string | null;
  published_at: string | null;
  expires_at: string | null;
  // Past its expiry: kept as history, listed under "Earlier", never unread.
  archived: boolean;
  read: boolean;
}

// `visible` says whether this user may see announcements at all (switched on,
// and admin or "show to all users"); it keeps the sidebar entry while nothing
// is published.
export interface AnnouncementList {
  visible: boolean;
  announcements: Announcement[];
}

export const announcementsApi = {
  list: () => request<AnnouncementList>('/announcements'),
  markRead: (id: string) =>
    request<void>(`/announcements/${encodeURIComponent(id)}/read`, { method: 'POST' }),
};

export interface SponsorPromptCheckResponse {
  show: boolean;
  milestone?: string;
  family?: 'prints' | 'cost' | 'archives' | 'anniversary' | 'version-update';
  threshold?: number;
  payload?: Record<string, unknown>;
}

export const sponsorPromptApi = {
  check: () => request<SponsorPromptCheckResponse>('/sponsor-prompt/check'),
  dismiss: (milestone: string) =>
    request<void>('/sponsor-prompt/dismiss', {
      method: 'POST',
      body: JSON.stringify({ milestone }),
    }),
};
