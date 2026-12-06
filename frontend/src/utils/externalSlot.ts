import { useQuery } from '@tanstack/react-query';
import { api, type ExternalSlotSettings } from '../api/client';

/**
 * User-defined names and links for external spool inputs (#3874).
 *
 * Keyed by the input's global tray id: 254/255 on single and dual-nozzle
 * printers, 247-255 on a rack printer (H3C, P3C).
 */

/** The query every view reads a printer's external slot settings through (one cache entry per printer). */
export function externalSlotsQueryKey(printerId: number | null | undefined) {
  return ['externalSlots', printerId] as const;
}

export function useExternalSlots(printerId: number | null | undefined, enabled = true) {
  return useQuery({
    queryKey: externalSlotsQueryKey(printerId),
    queryFn: () => api.getExternalSlots(printerId as number),
    enabled: enabled && typeof printerId === 'number',
    staleTime: 60_000,
  });
}

/** The user's name for external input `trayId`, or undefined to keep the default label. */
export function externalSlotName(settings: ExternalSlotSettings | undefined, trayId: number): string | undefined {
  const name = settings?.[trayId]?.name?.trim();
  return name || undefined;
}

// Whitespace, control characters (DEL included), invisible formatting
// characters (zero-width space, bidi marks) and backslashes, which a browser
// reads as "/".
const UNSAFE_LINK_CHARS = /[\s\p{Cc}\p{Cf}\\]/u;
// Characters a browser refuses or rewrites in a host name; "%" is decoded.
const FORBIDDEN_HOST_CHARS = /[ #%/:<>?@[\\\]^|]/;
// A host a browser reads as an IPv4 address ends in a number (decimal or 0x hex).
const ENDS_IN_A_NUMBER = /^(?:\d+|0[xX][0-9a-fA-F]*)$/;
const IPV4_PART = /^(?:0|[1-9]\d{0,2})$/;

/** Whether the host and port of `rest` (the link after "scheme://") are ones a browser opens as written. */
function authorityIsExact(rest: string): boolean {
  const authority = rest.split(/[/?#]/, 1)[0];
  const hostPort = authority.slice(authority.lastIndexOf('@') + 1);
  let port: string | null;
  if (hostPort.startsWith('[')) {
    const close = hostPort.indexOf(']');
    if (close < 0 || hostPort.slice(1, close).includes('%')) return false;
    const after = hostPort.slice(close + 1);
    if (after && !after.startsWith(':')) return false;
    port = after ? after.slice(1) : null;
  } else {
    const colon = hostPort.indexOf(':');
    const host = colon < 0 ? hostPort : hostPort.slice(0, colon);
    port = colon < 0 ? null : hostPort.slice(colon + 1);
    if (!host || FORBIDDEN_HOST_CHARS.test(host)) return false;
    const labels = host.split('.');
    const last = labels[labels.length - 1] || labels.length === 1 ? labels[labels.length - 1] : labels[labels.length - 2];
    if (ENDS_IN_A_NUMBER.test(last)) {
      if (labels.length !== 4 || !labels.every((part) => IPV4_PART.test(part) && Number(part) <= 255)) return false;
    }
  }
  if (port) {
    if (!/^\d{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535) return false;
  }
  return true;
}

/**
 * `link` when it is an absolute http(s) URL, else null.
 *
 * The backend only stores http(s) links; this checks again where the link is
 * rendered, so a row written some other way can never become a javascript: or
 * data: href. Same rules as the backend (schemas/printer.py
 * _validate_external_slot_link): `http://` or `https://` written out, nothing
 * a browser would rewrite (a space, a backslash, "%" in the host, a short or
 * hex IPv4 address, an IPv6 zone), a port from 1 to 65535. So the page opened
 * is the one that was saved.
 */
export function safeExternalLink(link: string | null | undefined): string | null {
  const trimmed = link?.trim();
  if (!trimmed || UNSAFE_LINK_CHARS.test(trimmed)) return null;
  const scheme = /^https?:\/\//i.exec(trimmed);
  if (!scheme || !authorityIsExact(trimmed.slice(scheme[0].length))) return null;
  try {
    const url = new URL(trimmed);
    if ((url.protocol === 'http:' || url.protocol === 'https:') && url.hostname) return url.href;
  } catch {
    // not a URL
  }
  return null;
}

/** The link of external input `trayId` when it is safe to open, else null. */
export function externalSlotLink(settings: ExternalSlotSettings | undefined, trayId: number): string | null {
  return safeExternalLink(settings?.[trayId]?.link);
}
