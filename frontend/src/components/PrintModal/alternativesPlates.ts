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
 * The plates every version of an alternatives job holds, when they all hold
 * the same ones (#3812): the same plate numbers, each with the same name. Then
 * plate N is plate N of every version, whichever of them a printer picks, and
 * the dialog can offer one plate grid for the whole group instead of a
 * dropdown per version. Returned in plate order.
 *
 * Plate numbers have to agree too, not only the count and the names: a job
 * carries its plate number (a batch counts its runs per plate by it), and the
 * version a printer picks replaces it with its own.
 *
 * `null` while any list is missing (still loading, or failed), for a list of
 * one version, and when any version is single-plate or differs from the
 * others. The dialog then keeps the per-version dropdowns.
 */
export function sharedPlates<P extends PlateLike>(
  lists: ReadonlyArray<PlateListLike<P> | undefined>,
): P[] | null {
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
    if (plates.some((plate, i) => plate.index !== first[i].index || (plate.name ?? '') !== (first[i].name ?? ''))) {
      return null;
    }
  }
  return first;
}
