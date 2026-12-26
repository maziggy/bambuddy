export const API_BASE = '/api/v1';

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
  /** FastAPI/Pydantic validation issues, including nested `loc` paths. */
  validationErrors: ApiValidationIssue[] | null;
  constructor(
    message: string,
    status: number,
    code: string | null = null,
    detail: Record<string, unknown> | null = null,
    validationErrors: ApiValidationIssue[] | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.validationErrors = validationErrors;
  }
}

export interface ApiValidationIssue {
  type?: string;
  loc: Array<string | number>;
  msg: string;
}

// Remove credentials saved by earlier browser versions on upgrade.
for (const name of ['sessionStorage', 'localStorage'] as const) {
  try {
    window[name].removeItem('auth_token');
  } catch {
    // Storage can be disabled by the browser.
  }
}

export let authToken: string | null = null;
export type TokenPersistence = 'session' | 'persistent';

export function setAuthToken(token: string | null) {
  updateAuthSession(token, null);
}

export const getAuthToken = () => authToken;
let browserSessionExpiry: number | null = null;
export const getBrowserSessionExpiry = () => browserSessionExpiry;
/** When the server wants an open app to renew; null keeps renewal just before expiry. */
let browserSessionRenewAt: number | null = null;
export const getBrowserSessionRenewAt = () => browserSessionRenewAt;

export function setBrowserSession(expiry: number | null, newLogin = false, renewAt: number | null = null) {
  browserSessionRenewAt = expiry === null ? null : renewAt;
  updateAuthSession(null, expiry, newLogin);
}

function updateAuthSession(token: string | null, expiry: number | null, newLogin = false) {
  if (!newLogin && authToken === token && browserSessionExpiry === expiry) return;
  authToken = token;
  browserSessionExpiry = expiry;
  streamToken = null;
  mediaToken = null;
  authSessionId += 1;
  authSessionListeners.forEach(listener => listener());
}

/** Decode the `exp` claim (seconds since epoch) from a JWT without verifying it — the
 *  server is the source of truth for validity; this is only used to time a client-side
 *  refresh. Returns null for non-JWT tokens (e.g. API keys) or malformed payloads. */
export function getTokenExpiry(token: string): number | null {
  const parts = token.split('.');
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const json = atob(base64);
    const payload = JSON.parse(json) as { exp?: number };
    return typeof payload.exp === 'number' ? payload.exp : null;
  } catch {
    return null;
  }
}

// A generation identifies this tab's credential session without putting its JWT
// in query-cache keys. Renewals and account changes clear URL credentials.
let authSessionId = 0;
const authSessionListeners = new Set<() => void>();
export const getAuthSessionId = () => authSessionId;
export function subscribeAuthSession(listener: () => void) {
  authSessionListeners.add(listener);
  return () => { authSessionListeners.delete(listener); };
}

let mediaToken: string | null = null;
export function setMediaToken(token: string | null) { mediaToken = token; }
export function getMediaToken(): string | null { return mediaToken; }
export function withMediaToken(url: string): string {
  if (!mediaToken) return url;
  try {
    const target = new URL(url, window.location.origin);
    if (target.origin !== window.location.origin || !target.pathname.startsWith(`${API_BASE}/`)) return url;
  } catch { return url; }
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(mediaToken)}`;
}

// Stream token for image/video URLs loaded via <img>/<video> tags
// (these can't send Authorization headers, so a query param token is used)
let streamToken: string | null = null;

export function setStreamToken(token: string | null) {
  streamToken = token;
}

export function getStreamToken(): string | null {
  return streamToken;
}

/** Append the stream token to a URL if available (for <img>/<video> src). */
export function withStreamToken(url: string): string {
  if (!streamToken) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(streamToken)}`;
}

export function parseContentDispositionFilename(header: string | null): string | null {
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

export function buildSlicerUrlFilename(filename: string, fileType?: string | null): string {
  const safe = filename.replace(/[/\\?#]/g, '_');
  const current = safe.match(/\.(3mf|stl|ste?p)$/i)?.[1].toLowerCase();
  const expected = fileType?.match(/^(?:gcode\.)?(3mf|stl|ste?p)$/i)?.[1].toLowerCase();
  if (!expected) return current ? safe : `${safe}.3mf`;
  if (expected === current || (expected.startsWith('st') && expected !== 'stl'
      && (current === 'step' || current === 'stp'))) return safe;
  return `${safe}.${expected}`;
}

export async function request<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const requestSession = getAuthSessionId();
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
    let validationErrors: ApiValidationIssue[] | null = null;
    if (typeof detail === 'string') {
      message = detail;
    } else if (Array.isArray(detail)) {
      // FastAPI 422 shape: each entry has `msg` like "Value error, <real msg>".
      // Strip the prefix and join. Fall back to raw JSON if every entry has an
      // empty msg (defensive — shouldn't happen with stock Pydantic, but the
      // previous fallback masked the real cause as a bare "HTTP 422" toast).
      const sanitizedIssues = detail
        .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
        .map((entry) => ({
          type: typeof entry.type === 'string' ? entry.type : undefined,
          loc: Array.isArray(entry.loc)
            ? entry.loc.filter((part): part is string | number => typeof part === 'string' || typeof part === 'number')
            : [],
          msg: typeof entry.msg === 'string' ? entry.msg.replace(/^Value error,\s*/i, '') : '',
        }));
      if (response.status === 422) validationErrors = sanitizedIssues;
      const joined = sanitizedIssues
        .map((entry) => entry.msg)
        .filter(Boolean)
        .join('; ');
      message = joined || (response.status === 422 ? 'Validation failed.' : JSON.stringify(detail) || `HTTP ${response.status}`);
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
    const browserRefresh = endpoint === '/auth/refresh' && browserSessionExpiry !== null;
    if (response.status === 401 && requestSession === getAuthSessionId() && !browserRefresh) {
      const invalidTokenMessages = [
        'Could not validate credentials',
        'Token has expired',
        'User not found or inactive',
        'Invalid API key',
        'API key has expired',
      ];
      const endedBrowserSession = browserSessionExpiry !== null
        && (message === 'Authentication required' || message === 'Token no longer valid');
      if (endedBrowserSession || invalidTokenMessages.some(m => message.includes(m))) {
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

    throw new ApiError(message, response.status, code, structuredDetail, validationErrors);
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
export async function uploadSpoolsCsv<T>(file: File, dryRun: boolean): Promise<T> {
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
