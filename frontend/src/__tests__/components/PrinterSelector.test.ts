/**
 * Tests for InlineMappingEditor auto-match and nozzle filtering logic. The
 * editor shows the multi-printer mapping, which `autoPickTrays` picks (#3917).
 *
 * Regression test for #624: multi-printer filament mapping showed filaments
 * from both nozzles on dual-nozzle printers (H2D). The single-printer path
 * (FilamentMapping.tsx) was fixed in commit 29e9593 but the multi-printer
 * path (InlineMappingEditor in PrinterSelector.tsx) was missed.
 */

import { describe, it, expect } from 'vitest';
import {
  canonicalFilamentType,
  filamentTypesCompatible,
  filterFilamentsByNozzle,
} from '../../utils/amsHelpers';
import type { LoadedFilament, FilamentRequirement } from '../../hooks/useFilamentMapping';
import { autoPickTrays } from '../../hooks/useMultiPrinterFilamentMapping';

/** The tray auto-picked for one slot, with `used` trays already taken by other slots. */
function autoMatchFilament(
  req: FilamentRequirement,
  filaments: LoadedFilament[],
  used: Set<number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
): LoadedFilament | undefined {
  const taken = Object.fromEntries([...used].map((tray, i) => [1000 + i, tray]));
  return autoPickTrays([req], filaments, taken, preferLowest, inventoryByTrayId).get(0)?.loaded;
}

// -- helpers -----------------------------------------------------------------

function makeFilament(overrides: Partial<LoadedFilament> & { globalTrayId: number }): LoadedFilament {
  return {
    type: 'PLA',
    color: '#FFFFFF',
    colorName: 'White',
    amsId: 0,
    trayId: 0,
    isHt: false,
    isExternal: false,
    label: 'AMS1-T1',
    trayInfoIdx: '',
    extruderId: undefined,
    remain: -1,
    ...overrides,
  };
}

function makeReq(overrides: Partial<FilamentRequirement> = {}): FilamentRequirement {
  return {
    slot_id: 1,
    type: 'PLA',
    color: '#FFFFFF',
    used_grams: 10,
    ...overrides,
  };
}

// Dual-nozzle H2D-like setup:
// Left nozzle (extruderId=1): AMS0 with PLA Black (tray 0) and PETG White (tray 1)
// Right nozzle (extruderId=0): AMS1 with PLA White (tray 4) and PLA Red (tray 5)
const H2D_FILAMENTS: LoadedFilament[] = [
  makeFilament({ globalTrayId: 0, type: 'PLA', color: '#000000', colorName: 'Black', amsId: 0, trayId: 0, label: 'AMS1-T1', extruderId: 1 }),
  makeFilament({ globalTrayId: 1, type: 'PETG', color: '#FFFFFF', colorName: 'White', amsId: 0, trayId: 1, label: 'AMS1-T2', extruderId: 1 }),
  makeFilament({ globalTrayId: 4, type: 'PLA', color: '#FFFFFF', colorName: 'White', amsId: 1, trayId: 0, label: 'AMS2-T1', extruderId: 0 }),
  makeFilament({ globalTrayId: 5, type: 'PLA', color: '#FF0000', colorName: 'Red', amsId: 1, trayId: 1, label: 'AMS2-T2', extruderId: 0 }),
];

// -- canonicalFilamentType / filamentTypesCompatible -------------------------

describe('canonicalFilamentType', () => {
  it('maps PA-CF variants to the same canonical type', () => {
    const canonical = canonicalFilamentType('PA-CF');
    expect(canonicalFilamentType('PA12-CF')).toBe(canonical);
    expect(canonicalFilamentType('PAHT-CF')).toBe(canonical);
  });

  it('is case-insensitive', () => {
    expect(canonicalFilamentType('pa-cf')).toBe(canonicalFilamentType('PA-CF'));
    expect(canonicalFilamentType('Pa12-Cf')).toBe(canonicalFilamentType('PA12-CF'));
  });

  it('returns the type unchanged for non-equivalent types', () => {
    expect(canonicalFilamentType('PLA')).toBe('PLA');
    expect(canonicalFilamentType('PETG')).toBe('PETG');
    expect(canonicalFilamentType('ABS')).toBe('ABS');
  });

  it('returns empty string for undefined/empty input', () => {
    expect(canonicalFilamentType(undefined)).toBe('');
    expect(canonicalFilamentType('')).toBe('');
  });
});

describe('filamentTypesCompatible', () => {
  it('treats PA-CF and PA12-CF as compatible', () => {
    expect(filamentTypesCompatible('PA-CF', 'PA12-CF')).toBe(true);
  });

  it('treats PA-CF and PAHT-CF as compatible', () => {
    expect(filamentTypesCompatible('PA-CF', 'PAHT-CF')).toBe(true);
  });

  it('treats PLA and PETG as incompatible', () => {
    expect(filamentTypesCompatible('PLA', 'PETG')).toBe(false);
  });

  it('treats same types as compatible', () => {
    expect(filamentTypesCompatible('PLA', 'PLA')).toBe(true);
  });
});

// -- filterFilamentsByNozzle -------------------------------------------------

describe('filterFilamentsByNozzle', () => {
  it('returns all filaments when nozzle_id is null', () => {
    const result = filterFilamentsByNozzle(H2D_FILAMENTS, null);
    expect(result).toHaveLength(4);
  });

  it('returns all filaments when nozzle_id is undefined', () => {
    const result = filterFilamentsByNozzle(H2D_FILAMENTS, undefined);
    expect(result).toHaveLength(4);
  });

  it('filters to left nozzle (extruderId=1)', () => {
    const result = filterFilamentsByNozzle(H2D_FILAMENTS, 1);
    expect(result).toHaveLength(2);
    expect(result.every((f) => f.extruderId === 1)).toBe(true);
  });

  it('filters to right nozzle (extruderId=0)', () => {
    const result = filterFilamentsByNozzle(H2D_FILAMENTS, 0);
    expect(result).toHaveLength(2);
    expect(result.every((f) => f.extruderId === 0)).toBe(true);
  });
});

// -- auto-pick, one slot -----------------------------------------------------

describe('autoPickTrays, one slot', () => {
  it('matches exact type+color on correct nozzle', () => {
    const req = makeReq({ type: 'PLA', color: '#FFFFFF', nozzle_id: 0 });
    const result = autoMatchFilament(req, H2D_FILAMENTS, new Set());
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(4); // AMS2-T1 on right nozzle
  });

  it('does NOT match filament on wrong nozzle — regression #624', () => {
    // Require PLA Black on right nozzle (extruderId=0).
    // PLA Black exists only on left nozzle (tray 0, extruderId=1).
    const req = makeReq({ type: 'PLA', color: '#000000', nozzle_id: 0 });
    const result = autoMatchFilament(req, H2D_FILAMENTS, new Set());
    // Should NOT match tray 0 (wrong nozzle). May match tray 4 or 5 as type-only.
    if (result) {
      expect(result.extruderId).toBe(0);
      expect(result.globalTrayId).not.toBe(0);
    }
  });

  it('matches without nozzle constraint for single-nozzle printers', () => {
    const req = makeReq({ type: 'PLA', color: '#000000' }); // no nozzle_id
    const result = autoMatchFilament(req, H2D_FILAMENTS, new Set());
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(0); // Exact match: PLA Black
  });

  it('falls back to type-only match on correct nozzle', () => {
    // Require PETG Green on left nozzle — no exact color match, but PETG White exists
    const req = makeReq({ type: 'PETG', color: '#00FF00', nozzle_id: 1 });
    const result = autoMatchFilament(req, H2D_FILAMENTS, new Set());
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(1); // PETG White on left nozzle
    expect(result!.extruderId).toBe(1);
  });

  it('returns undefined when no filament matches on required nozzle', () => {
    // Require PETG on right nozzle — PETG only exists on left nozzle
    const req = makeReq({ type: 'PETG', color: '#FFFFFF', nozzle_id: 0 });
    const result = autoMatchFilament(req, H2D_FILAMENTS, new Set());
    expect(result).toBeUndefined();
  });

  it('skips already-used tray IDs', () => {
    const req = makeReq({ type: 'PLA', color: '#FFFFFF', nozzle_id: 0 });
    const used = new Set([4]); // AMS2-T1 already used
    const result = autoMatchFilament(req, H2D_FILAMENTS, used);
    // Should fall back to PLA Red (tray 5) as type-only match
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(5);
  });

  // #3522: InlineMappingEditor's loaded list comes from the multi-printer
  // hook, which flags the trays the user's groups block.
  it('never picks a blocked filament, even the only exact colour match', () => {
    const filaments: LoadedFilament[] = [
      makeFilament({ globalTrayId: 0, type: 'PETG', color: '#FFFFFF', blocked: true }),
      makeFilament({ globalTrayId: 1, type: 'PETG', color: '#000000', colorName: 'Black' }),
    ];
    const req = makeReq({ type: 'PETG', color: '#FFFFFF' });
    expect(autoMatchFilament(req, filaments, new Set())?.globalTrayId).toBe(1);
    expect(autoMatchFilament(req, filaments.slice(0, 1), new Set())).toBeUndefined();
  });

  it('matches PA-CF requirement to PA12-CF filament — #688', () => {
    const filaments: LoadedFilament[] = [
      makeFilament({ globalTrayId: 0, type: 'PA12-CF', color: '#000000', colorName: 'Black' }),
    ];
    const req = makeReq({ type: 'PA-CF', color: '#000000' });
    const result = autoMatchFilament(req, filaments, new Set());
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(0);
  });

  it('matches PAHT-CF requirement to PA-CF filament — #688', () => {
    const filaments: LoadedFilament[] = [
      makeFilament({ globalTrayId: 0, type: 'PA-CF', color: '#333333', colorName: 'Dark Gray' }),
    ];
    const req = makeReq({ type: 'PAHT-CF', color: '#333333' });
    const result = autoMatchFilament(req, filaments, new Set());
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(0);
  });
});

// -- auto-pick with preferLowest ---------------------------------------------

describe('autoPickTrays preferLowest', () => {
  it('picks spool with lowest remain when enabled', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 80 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 30 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const result = autoMatchFilament(req, filaments, new Set(), true);
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(1); // 30% < 80%
  });

  it('picks first spool when disabled (default behavior)', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 80 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 30 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const result = autoMatchFilament(req, filaments, new Set(), false);
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(0); // First match
  });

  it('sorts unknown remain (-1) to end', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: -1 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 50 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const result = autoMatchFilament(req, filaments, new Set(), true);
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(1); // Known 50% over unknown
  });

  it('still respects nozzle constraint with preferLowest', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 10, extruderId: 1 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 80, extruderId: 0 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000', nozzle_id: 0 });
    const result = autoMatchFilament(req, filaments, new Set(), true);
    expect(result).toBeDefined();
    expect(result!.globalTrayId).toBe(1); // Only tray on correct nozzle
  });
});

// #1766: identical-material spools that only differ in inventory grams used to
// tie at the printer's `remain%` and the first one always won. The map lets
// the sort see the bound spool's `label_weight - weight_used` instead.
describe('autoPickTrays preferLowest with inventory map (#1766)', () => {
  it('picks lower inventory grams when remain% ties', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 100 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 100 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const inventory = new Map<number, number>([[0, 900], [1, 60]]);
    const result = autoMatchFilament(req, filaments, new Set(), true, inventory);
    expect(result!.globalTrayId).toBe(1); // 60 g < 900 g
  });

  it('inventory-bound spool beats MQTT-only one even when remain% would order them differently', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 10 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 90 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const inventory = new Map<number, number>([[1, 200]]); // Only tray 1 bound.
    const result = autoMatchFilament(req, filaments, new Set(), true, inventory);
    expect(result!.globalTrayId).toBe(1); // Tier 0 always beats tier 1.
  });

  it('falls back to remain% sort when map is undefined', () => {
    const filaments = [
      makeFilament({ globalTrayId: 0, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 80 }),
      makeFilament({ globalTrayId: 1, type: 'PLA', color: '#FF0000', colorName: 'Red', remain: 30 }),
    ];
    const req = makeReq({ type: 'PLA', color: '#FF0000' });
    const result = autoMatchFilament(req, filaments, new Set(), true, undefined);
    expect(result!.globalTrayId).toBe(1); // Same as the pre-#1766 path.
  });
});

// -- #3917: nearest colour, after every slot's good match ----------------------

describe('autoPickTrays two passes (#3917)', () => {
  // A CMYK kit with Black and Red ahead of Magenta and Yellow.
  const CMYK: LoadedFilament[] = [
    makeFilament({ globalTrayId: 0, color: '#000000', colorName: 'Black' }),
    makeFilament({ globalTrayId: 1, color: '#FFFFFF', colorName: 'White' }),
    makeFilament({ globalTrayId: 2, color: '#0086D6', colorName: 'Cyan' }),
    makeFilament({ globalTrayId: 3, color: '#C12E1F', colorName: 'Red' }),
    makeFilament({ globalTrayId: 4, color: '#EC008C', colorName: 'Magenta' }),
    makeFilament({ globalTrayId: 5, color: '#F4EE2A', colorName: 'Yellow' }),
  ];

  it('gives Bambu PLA Palette colours their nearest trays', () => {
    const reqs = [
      makeReq({ slot_id: 1, color: '#E24585' }),
      makeReq({ slot_id: 2, color: '#FCE300' }),
      makeReq({ slot_id: 3, color: '#000000' }),
    ];
    const picks = autoPickTrays(reqs, CMYK, {});
    expect([0, 1, 2].map((i) => picks.get(i)?.loaded?.globalTrayId)).toEqual([4, 5, 0]);
    expect([0, 1, 2].map((i) => picks.get(i)?.colourMatch)).toEqual([false, false, true]);
  });

  it('never lets a fallback take a tray a later slot matches exactly', () => {
    // Dark grey is nearest to black, but the black slot has it exactly.
    const trays = [
      makeFilament({ globalTrayId: 0, color: '#000000' }),
      makeFilament({ globalTrayId: 1, color: '#FFFFFF' }),
    ];
    const reqs = [makeReq({ slot_id: 1, color: '#333333' }), makeReq({ slot_id: 2, color: '#000000' })];
    const picks = autoPickTrays(reqs, trays, {});
    expect(picks.get(1)?.loaded?.globalTrayId).toBe(0);
    expect(picks.get(0)?.loaded?.globalTrayId).toBe(1);
  });
});

describe('autoPickTrays nozzle rule', () => {
  it('never takes a tray of the other nozzle, even when its own nozzle has none', () => {
    // Only the left nozzle (extruder 1) has trays; the slot prints on the right.
    const leftOnly = H2D_FILAMENTS.filter((f) => f.extruderId === 1);
    const req = makeReq({ type: 'PLA', color: '#000000', nozzle_id: 0 });
    expect(autoPickTrays([req], leftOnly, {}).get(0)?.loaded).toBeUndefined();
  });

  it('with an FTS, takes a tray of the other nozzle', () => {
    const req = makeReq({ type: 'PETG', color: '#FFFFFF', nozzle_id: 0 });
    expect(autoPickTrays([req], H2D_FILAMENTS, {}, false, undefined, true).get(0)?.loaded?.globalTrayId).toBe(1);
  });

  it('on a printer that reports no extruders, ignores the slot nozzle', () => {
    const single = [makeFilament({ globalTrayId: 0, type: 'PETG', color: '#FFFFFF' })];
    const req = makeReq({ type: 'PETG', color: '#FFFFFF', nozzle_id: 1 });
    expect(autoPickTrays([req], single, {}).get(0)?.loaded?.globalTrayId).toBe(0);
  });
});
