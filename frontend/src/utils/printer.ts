export function getPrinterImage(model: string | null | undefined): string {
  if (!model) return '/img/printers/default.png';
  const m = model.toLowerCase().replace(/\s+/g, '');
  if (m.includes('x1e')) return '/img/printers/x1e.png';
  if (m.includes('x1c') || m.includes('x1carbon')) return '/img/printers/x1c.png';
  if (m.includes('x1')) return '/img/printers/x1c.png';
  if (m.includes('x2d') || m === 'n6') return '/img/printers/x2d.png';
  if (m.includes('h2dpro') || m.includes('h2d-pro')) return '/img/printers/h2dpro.png';
  if (m.includes('h2d')) return '/img/printers/h2d.png';
  if (m.includes('h2c')) return '/img/printers/h2c.png';
  // Bambu Studio 02.09's own H3C render (resources/images/printer_thumbnail_N10_png.png).
  if (m.includes('h3c') || m === 'n10') return '/img/printers/h3c.png';
  // Bambu Studio's own P3C render (resources/images/printer_thumbnail_N11_png.png, #3737).
  if (m.includes('p3c') || m === 'n11') return '/img/printers/p3c.png';
  if (m.includes('h2s')) return '/img/printers/h2d.png';
  if (m.includes('p2s')) return '/img/printers/p2s.png';
  if (m.includes('p1s')) return '/img/printers/p1s.png';
  if (m.includes('p1p')) return '/img/printers/p1p.png';
  if (m.includes('a2l') || m === 'n9') return '/img/printers/a2l.png';
  if (m.includes('a1mini')) return '/img/printers/a1mini.png';
  if (m.includes('a1')) return '/img/printers/a1.png';
  return '/img/printers/default.png';
}

// Ceiling for every chamber-temperature target the UI accepts (manual set,
// preheat filament map, per-item preheat override, chamber quick-select
// presets). Mirrors backend MAX_CHAMBER_TEMP_C in
// backend/app/utils/printer_models.py — keep the two in sync. The H2 series
// (H2C / H2D / H2D Pro / H2S) and X2D heat the chamber to 65 °C; X1E tops out
// at 60 and its firmware clamps anything higher.
export const MAX_CHAMBER_TEMP_C = 65;

/** Highest target a BIQU Panda Breath takes, from its firmware (#1466). */
export const PANDA_BREATH_MAX_TARGET_C = 60;

// G-code interchange families (#2578). Mirrors backend GCODE_COMPAT_FAMILIES
// in backend/app/utils/printer_models.py — keep the two in sync. A sliced 3MF
// may target a different model ONLY within its family; everything else is
// exact-match only.
const GCODE_COMPAT_FAMILIES: ReadonlyArray<ReadonlySet<string>> = [
  new Set(['X1', 'X1C', 'X1E', 'P1P', 'P1S']),
];
// Bare names mapModelCode does not know (the backend's _GCODE_MODEL_ALIASES).
const GCODE_MODEL_ALIASES: Readonly<Record<string, string>> = { X1CARBON: 'X1C', A1M: 'A1MINI' };

/** True when G-code sliced for one model may be dispatched to the other.
 *  Unknown/missing metadata on either side returns true (can't validate). */
export function isGcodeCompatible(
  slicedForModel: string | null | undefined,
  targetModel: string | null | undefined,
): boolean {
  if (!slicedForModel || !targetModel) return true;
  // Any spelling to one form, as the backend's is_gcode_compatible does (#3843):
  // SSDP codes ("C12", which a saved printer's model can be) and long names
  // ("Bambu Lab X1 Carbon") first, or the dialog refuses a printer the queue
  // accepts.
  const norm = (m: string) => {
    const short = mapModelCode(m.trim().replace(/^bambu\s*lab\s+/i, ''));
    const key = short.toUpperCase().replace(/[\s-]/g, '');
    return GCODE_MODEL_ALIASES[key] ?? key;
  };
  const a = norm(slicedForModel);
  const b = norm(targetModel);
  if (a === b) return true;
  return GCODE_COMPAT_FAMILIES.some((family) => family.has(a) && family.has(b));
}

export function getWifiStrength(rssi: number): { labelKey: string; color: string; bars: number } {
  if (rssi >= -50) return { labelKey: 'printers.wifiSignal.excellent', color: 'text-bambu-green', bars: 4 };
  if (rssi >= -60) return { labelKey: 'printers.wifiSignal.good', color: 'text-bambu-green', bars: 3 };
  if (rssi >= -70) return { labelKey: 'printers.wifiSignal.fair', color: 'text-yellow-400', bars: 2 };
  if (rssi >= -80) return { labelKey: 'printers.wifiSignal.weak', color: 'text-orange-400', bars: 1 };
  return { labelKey: 'printers.wifiSignal.veryWeak', color: 'text-red-400', bars: 1 };
}

import type { PrinterStatus, PrintQueueItem } from '../api/client';
import { externalSpoolStatus } from '../hooks/useFilamentMapping';
import { forcedColorsMatch } from './amsHelpers';
import { mapModelCode } from './printerModel';

/** Gcode states with no print loaded. */
export const IDLE_PRINTER_STATES = ['IDLE', 'FINISH', 'FAILED'];

/** Gcode states in which a print is loaded or starting (mirrors the backend's ACTIVE_PRINT_STATES). */
export const ACTIVE_PRINT_STATES = ['RUNNING', 'PAUSE', 'PREPARE', 'SLICING'];

/**
 * True when a queue item aimed at this printer would start now rather than wait.
 *
 * Every print Bambuddy sends goes through the queue, so this is not "can we
 * print at all" — it is "will ASAP mean now". The PrintModal uses it to promise
 * a later start, and the printer card uses it to say whether a dropped file
 * prints or queues. Both must agree, or the card promises one thing and the
 * modal immediately says another.
 */
export function isPrinterCurrentlyDispatchable(status: PrinterStatus | undefined): boolean {
  if (!status?.connected) return false;
  if (status.awaiting_plate_clear) return false;
  // A parked drying timer (#2896) never ends, so it does not hold a print back.
  if (status.ams?.some((ams) => ams.dry_time > 0 && !ams.dry_countdown_stalled)) return false;
  return IDLE_PRINTER_STATES.includes(status.state ?? '');
}

/**
 * Filters queue items based on printer compatibility (filament types and colors).
 * Mirrors backend _find_idle_printer_for_model() logic.
 * @param items - Array of queue items to filter
 * @param allTypes - Set of loaded filament types (e.g., "PLA", "PETG")
 * @param allFilaments - Set of loaded filament type+color pairs (e.g., "PLA:ffffff", "PETG:ff0000")
 * @param allVariants - Set of loaded type+color+tray_info_idx triples
 *   (e.g., "PLA:ffffff:GFA01"; the idx is "" for custom/third-party spools). Used to
 *   distinguish Bambu PLA sub-variants (Basic GFA00 / Matte GFA01 / Silk GFA06) that
 *   share a base type+colour, mirroring the backend _get_missing_force_color_slots (#2650).
 *   When omitted, force matching falls back to type+colour so the hint is never stricter
 *   than the data available.
 * @param externalSpools - The same for the external spools alone, which is all an
 *   "External spool only" job is checked against (#4128)
 * @returns Array of compatible queue items
 */
/**
 * The alternative of a queue job that a printer of ``printerModel`` would print
 * (#3815), or undefined for a job without alternatives or an unknown model.
 */
export function queueAlternativeFor(item: PrintQueueItem, printerModel?: string | null) {
  const model = printerModel?.toLowerCase();
  if (!model || !item.variants?.length) return undefined;
  return item.variants.find((v) => v.target_model.toLowerCase() === model);
}

/** What a printer has loaded, as `filterCompatibleQueueItems` compares it. */
export interface LoadedFilamentSets {
  types: Set<string>;
  /** "TYPE:rrggbb" */
  filaments: Set<string>;
  /** "TYPE:rrggbb:idx" */
  variants: Set<string>;
}

/** The sets for the external spools alone, for a job that prints from nothing else (#4128). */
export function externalSpoolSets(status: PrinterStatus | undefined): LoadedFilamentSets {
  const sets: LoadedFilamentSets = { types: new Set(), filaments: new Set(), variants: new Set() };
  for (const tray of externalSpoolStatus(status, true)?.vt_tray ?? []) {
    if (!tray.tray_type) continue;
    const type = tray.tray_type.toUpperCase();
    sets.types.add(type);
    if (!tray.tray_color) continue;
    const color = tray.tray_color.replace('#', '').toLowerCase().slice(0, 6);
    sets.filaments.add(`${type}:${color}`);
    sets.variants.add(`${type}:${color}:${tray.tray_info_idx || ''}`);
  }
  return sets;
}

export function filterCompatibleQueueItems(
  items: PrintQueueItem[],
  allTypes?: Set<string>,
  allFilaments?: Set<string>,
  allVariants?: Set<string>,
  printerModel?: string | null,
  externalSpools?: LoadedFilamentSets,
): PrintQueueItem[] {
  return items.filter(job => {
    // A job bound to one printer has no printer left to choose, and the backend
    // never gates it on filament: the scheduler maps its trays at dispatch. Such
    // a job can carry overrides — one moved from "Any P2S" to a specific P2S
    // keeps its colour (#3133) — and filtering on them would hide a job that is
    // going to run from the card of the printer it is going to run on.
    if (job.printer_id != null) return true;

    // A job with alternatives is checked against the one for this printer's
    // model, as the scheduler does: each slice has its own filament needs (#3815).
    const alternative = queueAlternativeFor(job, printerModel);
    const item = alternative
      ? {
          ...job,
          required_filament_types: alternative.required_filament_types ?? null,
          filament_overrides: alternative.filament_overrides ?? null,
        }
      : job;

    // A job for the external spool only is not helped by what is in the AMS (#4128).
    const only = (alternative ?? job).external_spool_only ? externalSpools : undefined;
    const loadedFilamentTypes = only?.types ?? allTypes;
    const loadedFilaments = only?.filaments ?? allFilaments;
    const loadedVariants = only?.variants ?? allVariants;

    // Type check: all required filament types must be loaded
    if (item.required_filament_types && item.required_filament_types.length > 0 && loadedFilamentTypes !== undefined) {
      if (!item.required_filament_types.every((t: string) => loadedFilamentTypes.has(t.toUpperCase()))) {
        return false;
      }
    }

    // Color check: evaluate force_color_match per slot
    // Only apply when loadedFilaments is provided (not undefined).
    // An empty Set means no filaments are loaded — force-matched slots cannot match.
    if (item.filament_overrides && item.filament_overrides.length > 0 && loadedFilaments !== undefined) {
      const forceOverrides = item.filament_overrides.filter(o => o.force_color_match === true);
      const prefOverrides = item.filament_overrides.filter(o => o.force_color_match !== true);

      // All force-matched slots must have an exact type+color match — and, when the
      // override carries a tray_info_idx, the same variant too (a loaded tray with a
      // blank idx still satisfies it, matching the backend's type+colour fallback).
      if (forceOverrides.length > 0) {
        // A colour no eye tells apart counts as the same colour (#3763), as in the scheduler.
        const holds = (keys: Iterable<string>, oType: string, oColor: string, idx?: (key: string) => boolean) =>
          Array.from(keys).some(key => {
            const [type, color] = key.split(':');
            return type === oType && forcedColorsMatch(color, oColor) && (!idx || idx(key));
          });
        const allForceMatch = forceOverrides.every(o => {
          const oType = (o.type || '').toUpperCase();
          const oColor = (o.color || '').replace('#', '').toLowerCase().slice(0, 6);
          const oIdx = o.tray_info_idx || '';
          // No variant on the override, or no variant data supplied → type+colour only.
          if (!oIdx || loadedVariants === undefined) {
            return holds(loadedFilaments, oType, oColor);
          }
          // Variant-specific: same idx, or a same-colour tray that reports no idx.
          return holds(loadedVariants, oType, oColor, key => {
            const keyIdx = key.split(':')[2] ?? '';
            return keyIdx === oIdx || keyIdx === '';
          });
        });
        if (!allForceMatch) return false;
      }

      // Preference-only overrides: at least one color must match (existing behaviour)
      if (prefOverrides.length > 0 && forceOverrides.length === 0) {
        const hasColorMatch = prefOverrides.some(o => {
          const oType = (o.type || '').toUpperCase();
          const oColor = (o.color || '').replace('#', '').toLowerCase().slice(0, 6);
          return loadedFilaments.has(`${oType}:${oColor}`);
        });
        if (!hasColorMatch) return false;
      }
    }

    return true;
  });
}
