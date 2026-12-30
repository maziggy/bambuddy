/** Which spools are offered a 3DFP lookup's details as well (#4101). */
import { describe, it, expect } from 'vitest';
import { matchingSpools } from '../../components/spool-form/threedfpMatch';
import type { InventorySpool } from '../../api/client';

const make = (id: number, over: Partial<InventorySpool> = {}) =>
  ({
    id, brand: 'Polymaker', material: 'PLA', subtype: 'Basic', color_name: 'Red', rgba: 'FF0000FF', archived_at: null, ...over,
  }) as InventorySpool;
const ids = (spool: InventorySpool, all: InventorySpool[], ticked?: number[]) =>
  matchingSpools(spool, all, ticked).map((s) => s.id);

describe('matchingSpools', () => {
  it('matches brand, material, subtype and color name, ignoring case and spaces', () => {
    const all = [
      make(1),
      make(2, { brand: ' polymaker ', color_name: 'RED' }),
      make(3, { brand: 'SUNLU' }),
      make(4, { material: 'PETG' }),
      make(5, { subtype: 'Silk' }),
      make(6, { subtype: null }),
      make(9, { subtype: ' ' }),
      make(7, { color_name: 'Blue' }),
      make(8, { rgba: 'EE0000FF' }),
    ];
    expect(ids(make(1), all)).toEqual([2, 6, 9, 8]);
  });

  it('treats a blank subtype and "Basic" as the same, and no other', () => {
    const all = [make(2), make(3, { subtype: '' }), make(4, { subtype: 'Matte' })];
    expect(ids(make(1, { subtype: null }), all)).toEqual([2, 3]);
    expect(ids(make(1, { subtype: 'Matte' }), all)).toEqual([4]);
  });

  it('matches the spools of the same Spoolman filament in Spoolman mode', () => {
    const all = [
      make(1, { spoolman_filament_id: 7 }),
      make(2, { spoolman_filament_id: 7, color_name: 'Blue' }),
      make(3, { spoolman_filament_id: 8 }),
      make(4, { spoolman_filament_id: 7, archived_at: '2025-02-01T00:00:00Z' }),
      make(5, { spoolman_filament_id: null }),
    ];
    const spoolman = (spool: InventorySpool) => matchingSpools(spool, all, [], true).map((s) => s.id);
    expect(spoolman(all[0])).toEqual([2]);
    expect(spoolman(all[4])).toEqual([]);
  });

  it('leaves out the edited spool and archived ones', () => {
    expect(ids(make(1), [make(1), make(2, { archived_at: '2025-02-01T00:00:00Z' })])).toEqual([]);
  });

  it('compares the color value when either spool has no color name', () => {
    const all = [
      make(2, { color_name: null, rgba: 'ff0000ff' }),
      make(3, { color_name: null, rgba: '0000FFFF' }),
      make(4, { color_name: '', rgba: null }),
      make(5),
    ];
    expect(ids(make(1), all)).toEqual([2, 5]);
    expect(ids(make(1, { color_name: null }), all)).toEqual([2, 5]);
    expect(ids(make(1, { color_name: null, rgba: null }), all)).toEqual([]);
  });

  it('keeps a ticked spool listed once it no longer matches', () => {
    expect(ids(make(1), [make(2, { brand: 'Bambu Lab' })], [2])).toEqual([2]);
  });
});
