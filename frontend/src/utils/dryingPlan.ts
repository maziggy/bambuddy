// Helpers for the AMS drying popover's plan and slot tiles (#3892).
//
// The plan itself (which temperature and time, which spool limits it, what to
// pull out of the inlet) comes from the backend's drying plan, the same one
// auto-drying uses. Nothing here recomputes it.

import { parseUTCDate } from './date';
import { formatDecimal } from './number';

/**
 * A spool dried within this many days is flagged in the drying popover. A week
 * covers the usual "dried it on the weekend, am I drying it again?" case;
 * longer and most spools in regular use would carry the flag.
 */
export const RECENTLY_DRIED_DAYS = 7;

const DAY_MS = 24 * 60 * 60 * 1000;

/** Whether a spool's last drying is within RECENTLY_DRIED_DAYS of `now`. */
export function isDriedRecently(lastDriedAt: string | null | undefined, now: Date = new Date()): boolean {
  const dried = parseUTCDate(lastDriedAt ?? null);
  if (!dried) return false;
  return now.getTime() - dried.getTime() < RECENTLY_DRIED_DAYS * DAY_MS;
}

/** "65°C · 12h" for a last drying, as the Inventory list shows it; empty when neither is known. */
export function formatDryingDetails(temp: number | null | undefined, hours: number | null | undefined): string {
  const parts: string[] = [];
  if (temp != null) parts.push(`${temp}°C`);
  if (hours != null) parts.push(`${formatDecimal(hours, 1)}h`);
  return parts.join(' · ');
}

/** Minutes left in a drying cycle as the card's badge shows them ("11h 6m", "45m"). */
export function formatDryingMinutes(minutes: number): string {
  return minutes >= 60 ? `${Math.floor(minutes / 60)}h ${minutes % 60}m` : `${minutes}m`;
}
