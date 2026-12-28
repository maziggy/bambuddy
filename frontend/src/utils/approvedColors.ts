import type { ApprovedColor } from '../api/client';
import { forcedColorsMatch, normalizeColorForCompare } from './amsHelpers';
import { isGenericFilamentId } from './filamentPresets';

// The colours a forced filament slot accepts (#3721). Everything that reads a
// forced colour asks here. The twin of backend/app/utils/approved_colors.py and
// of `forced_trays` in backend/app/services/spool_identity.py: change both.

const HEX_COLOR = /^#?(?:[0-9a-f]{6}|[0-9a-f]{8})$/i;

/** The most further colours the server takes for one slot (MAX_ALT_COLORS). */
export const MAX_APPROVED_COLORS = 15;

interface ForcedColor {
  color?: string;
  color_name?: string;
  tray_info_idx?: string | null;
  force_color_match?: boolean;
  alt_colors?: ApprovedColor[] | null;
}

/**
 * The colours an override accepts, its own first and then `alt_colors` in order
 * of preference. Without "Force color match" only its own. A malformed colour
 * and one listed twice are left out.
 */
export function acceptedColors(override: ForcedColor): ApprovedColor[] {
  const own: ApprovedColor = {
    color: override.color ?? '',
    ...(override.color_name ? { color_name: override.color_name } : {}),
    ...(override.tray_info_idx ? { tray_info_idx: override.tray_info_idx } : {}),
  };
  if (override.force_color_match !== true || !Array.isArray(override.alt_colors)) return [own];
  const key = (c: ApprovedColor) => `${normalizeColorForCompare(c.color)}|${(c.tray_info_idx ?? '').trim()}`;
  const seen = new Set([key(own)]);
  const others = override.alt_colors.filter((c) => {
    if (typeof c?.color !== 'string' || !HEX_COLOR.test(c.color) || seen.has(key(c))) return false;
    seen.add(key(c));
    return true;
  });
  return [own, ...others];
}

/** The variant a preset id holds a slot to; '' for none. A generic preset names none (#4036). */
export function forcedVariant(trayInfoIdx: string | null | undefined): string {
  const idx = (trayInfoIdx ?? '').trim();
  return isGenericFilamentId(idx) ? '' : idx;
}

/** Whether a spool of this colour and preset is one of `accepted`, each judged with its own variant. */
export function fitsAccepted(
  accepted: ApprovedColor[] | undefined,
  color: string | undefined,
  trayInfoIdx?: string | null,
): boolean {
  const variant = forcedVariant(trayInfoIdx);
  return (accepted ?? []).some((c) => {
    const wanted = forcedVariant(c.tray_info_idx);
    return forcedColorsMatch(color, c.color) && (!wanted || !variant || wanted === variant);
  });
}

/** Colour names for a sentence, "White or Grey", each once. `or` is the translated word. */
export function joinColorNames(names: (string | undefined)[], or: string): string {
  return [...new Set(names.filter(Boolean))].join(` ${or} `);
}

/** What the tray matchers read of a requirement. */
interface ForcedSlot {
  tray_info_idx?: string;
  accepted?: ApprovedColor[];
}

/** Whether a slot accepts more than one colour. */
export function hasColorChoice(req: ForcedSlot): boolean {
  return (req.accepted?.length ?? 0) > 1;
}

interface Tray {
  globalTrayId: number;
  color: string;
  trayInfoIdx?: string;
}

/** The trays a forced slot accepts, best first: the first colour, in it the named variant, then the same hex. */
function rankTrays<T extends Tray>(req: ForcedSlot, trays: T[]): T[] {
  const ranked = (req.accepted ?? []).flatMap((c, i) => {
    // The slot's own colour also prefers the preset it was sliced with, as without a choice.
    const idx = c.tray_info_idx || (i === 0 ? req.tray_info_idx : '');
    const rank = (t: T) =>
      (idx && t.trayInfoIdx === idx ? 0 : 2)
      + (normalizeColorForCompare(t.color) === normalizeColorForCompare(c.color) ? 0 : 1);
    return trays.filter((t) => fitsAccepted([c], t.color, t.trayInfoIdx)).sort((a, b) => rank(a) - rank(b));
  });
  return [...new Set(ranked)];
}

/**
 * The trays of the forced slots (`accepted`) of one print, by index in `reqs`.
 * Empty unless a slot has a choice of colours: other jobs keep the usual order.
 *
 * The slots accepting the fewest colours go first, those naming a variant before
 * others, as in the scheduler. A slot left without a tray
 * moves another one to a different tray that one accepts, when there is one.
 */
export function assignAcceptedTrays<T extends Tray>(
  reqs: ForcedSlot[],
  traysFor: (index: number) => T[],
): Map<number, T> {
  const picks = new Map<number, T>();
  if (!reqs.some(hasColorChoice)) return picks;
  const ranked = reqs.map((req, i) => (req.accepted ? rankTrays(req, traysFor(i)) : []));
  const holder = new Map<number, number>(); // tray id -> index of its slot
  const take = (slot: number, asked: Set<number>): boolean => {
    const tray =
      ranked[slot].find((t) => !holder.has(t.globalTrayId)) ??
      ranked[slot].find((t) => {
        if (asked.has(t.globalTrayId)) return false;
        asked.add(t.globalTrayId);
        return take(holder.get(t.globalTrayId)!, asked);
      });
    if (!tray) return false;
    holder.set(tray.globalTrayId, slot);
    picks.set(slot, tray);
    return true;
  };
  reqs
    .map((req, i) => ({ i, colors: req.accepted?.length ?? 0, open: req.accepted?.[0]?.tray_info_idx ? 0 : 1 }))
    .sort((a, b) => a.colors - b.colors || a.open - b.open)
    .forEach(({ i }) => take(i, new Set()));
  return picks;
}
