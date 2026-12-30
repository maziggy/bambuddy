export interface LocationWithSlots {
  id: number;
  name: string;
  /** Full path of a nested location (#4164); the name when unset. */
  path?: string;
  /** Slot limit; null/undefined = no limit set. */
  max_spools?: number | null;
  /** Spools currently stored there. */
  spool_count?: number;
}

type TFn = (key: string, opts?: Record<string, unknown>) => string;

/**
 * "Drybox 1 · 2 free" / "Drybox 1 · full"; just the name when the location has no
 * limit. A spool that already sits in `ownLocationId` does not use up a slot there
 * for itself, so it is not counted in that location.
 */
export function locationLabelWithFreeSlots(
  loc: LocationWithSlots,
  ownLocationId: number | null,
  t: TFn,
): string {
  const name = loc.path || loc.name;
  if (!loc.max_spools) return name;
  const used = Math.max(0, (loc.spool_count ?? 0) - (loc.id === ownLocationId ? 1 : 0));
  const free = loc.max_spools - used;
  return `${name} · ${free > 0 ? t('locations.slotsFree', { free }) : t('locations.slotsFull')}`;
}

/** `rootId` and the ids of every location below it (#4164). */
export function locationBranchIds(
  locations: ReadonlyArray<{ id: number; parent_id?: number | null }>,
  rootId: number,
): Set<number> {
  const found = new Set<number>([rootId]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const loc of locations) {
      if (loc.parent_id != null && found.has(loc.parent_id) && !found.has(loc.id)) {
        found.add(loc.id);
        grew = true;
      }
    }
  }
  return found;
}

/** Empty = no limit (null); a whole number 1-1000 = that limit; anything else = undefined (invalid). */
export function parseMaxSpools(raw: string): number | null | undefined {
  const trimmed = raw.trim();
  if (trimmed === '') return null;
  const n = Number(trimmed);
  return Number.isInteger(n) && n >= 1 && n <= 1000 ? n : undefined;
}
