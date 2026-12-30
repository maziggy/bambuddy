import type { InventorySpool } from '../../api/client';

const norm = (value: string | null | undefined) => (value ?? '').trim().toLowerCase();

/** "Basic" is the plain variant, so a spool without a subtype counts as one. */
const subtypeOf = (spool: InventorySpool) => norm(spool.subtype) || 'basic';

const sameColor = (a: InventorySpool, b: InventorySpool) => {
  if (norm(a.color_name) && norm(b.color_name)) return norm(a.color_name) === norm(b.color_name);
  // Without a name on both, only the color value tells the product's colors apart.
  return norm(a.rgba) !== '' && norm(a.rgba) === norm(b.rgba);
};

const sameProduct = (a: InventorySpool, b: InventorySpool) =>
  norm(a.brand) === norm(b.brand) &&
  norm(a.material) === norm(b.material) &&
  subtypeOf(a) === subtypeOf(b) &&
  sameColor(a, b);

/** In Spoolman the product is the filament that the spools share. */
const sameSpoolmanFilament = (a: InventorySpool, b: InventorySpool) =>
  a.spoolman_filament_id != null && a.spoolman_filament_id === b.spoolman_filament_id;

/** The other active spools of the same product as `spool`, as stored before the
 *  edit. A ticked spool stays listed once it has been updated and no longer
 *  matches, so that a save that failed halfway can be retried. */
export function matchingSpools(
  spool: InventorySpool,
  all: InventorySpool[],
  ticked: number[] = [],
  spoolmanMode = false,
): InventorySpool[] {
  const matches = spoolmanMode ? sameSpoolmanFilament : sameProduct;
  return all.filter((s) => s.id !== spool.id && !s.archived_at && (ticked.includes(s.id) || matches(s, spool)));
}
