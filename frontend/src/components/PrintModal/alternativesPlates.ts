/** A plate, as far as matching plates across versions needs it. */
export interface PlateLike {
  index: number;
  name: string | null;
}

/** What `getLibraryFilePlates` answers, as far as the plate grid needs it. */
export interface PlateListLike<P extends PlateLike = PlateLike> {
  is_multi_plate: boolean;
  plates: P[];
}

/**
 * Each version's plates, when every version of an alternatives job has the
 * same plates (#3812): the same count and the same names, plate by plate in
 * index order. Then plate N of one version is plate N of every other, and the
 * dialog can offer one plate grid for the whole group instead of a dropdown
 * per version.
 *
 * `null` while any list is missing (still loading, or failed), for a list of
 * one version, and when any version is single-plate or differs from the
 * others. The dialog then keeps the per-version dropdowns.
 */
export function sharedPlateLayout<P extends PlateLike>(
  lists: ReadonlyArray<PlateListLike<P> | undefined>,
): P[][] | null {
  if (lists.length < 2) return null;
  const sorted: P[][] = [];
  for (const list of lists) {
    if (!list || !list.is_multi_plate || list.plates.length < 2) return null;
    sorted.push([...list.plates].sort((a, b) => a.index - b.index));
  }
  const [first, ...rest] = sorted;
  for (const plates of rest) {
    if (plates.length !== first.length) return null;
    // Two unnamed plates match; a named one only its own name.
    if (plates.some((plate, i) => (plate.name ?? '') !== (first[i].name ?? ''))) return null;
  }
  return sorted;
}

/**
 * The plate of every version that matches `plateIndex` of the reference
 * version: the one in the same position. Versions missing from `layout` are
 * left out.
 */
export function matchingPlates(
  layout: Readonly<Record<number, readonly PlateLike[]>>,
  referenceFileId: number,
  plateIndex: number,
): Record<number, number> {
  const position = layout[referenceFileId]?.findIndex((p) => p.index === plateIndex) ?? -1;
  const out: Record<number, number> = {};
  if (position < 0) return out;
  for (const [fileId, plates] of Object.entries(layout)) {
    const plate = plates[position];
    if (plate) out[Number(fileId)] = plate.index;
  }
  return out;
}
