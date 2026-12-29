import type { InventorySpool } from '../../api/client';

const norm = (value: string | null | undefined) => (value ?? '').trim().toLowerCase();

const sameColor = (a: InventorySpool, b: InventorySpool) => {
  if (norm(a.color_name) && norm(b.color_name)) return norm(a.color_name) === norm(b.color_name);
  // Without a name on both, only the color value tells the product's colors apart.
  return norm(a.rgba) !== '' && norm(a.rgba) === norm(b.rgba);
};

/** The other active spools of the same product as `spool`, as stored before the
 *  edit. A ticked spool stays listed once it has been updated and no longer
 *  matches, so that a save that failed halfway can be retried. */
export function matchingSpools(spool: InventorySpool, all: InventorySpool[], ticked: number[] = []): InventorySpool[] {
  return all.filter(
    (s) =>
      s.id !== spool.id &&
      !s.archived_at &&
      (ticked.includes(s.id) ||
        (norm(s.brand) === norm(spool.brand) &&
          norm(s.material) === norm(spool.material) &&
          norm(s.subtype) === norm(spool.subtype) &&
          sameColor(s, spool))),
  );
}
