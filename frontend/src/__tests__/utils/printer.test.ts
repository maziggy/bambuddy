/**
 * Tests for getPrinterImage — model → printer card image resolver.
 *
 * X2D support (#988): both the display name "X2D" and the internal SSDP
 * code "N6" must resolve to /img/printers/x2d.png so the Printers page
 * and PrinterInfoModal show the correct artwork instead of falling back
 * to default.png.
 */

import { describe, it, expect } from 'vitest';
import { getPrinterImage, isGcodeCompatible, filterCompatibleQueueItems } from '../../utils/printer';
import type { PrintQueueItem } from '../../api/client';

describe('getPrinterImage', () => {
  describe('H3C', () => {
    it('uses its own image, by name or model code', () => {
      expect(getPrinterImage('H3C')).toBe('/img/printers/h3c.png');
      expect(getPrinterImage('h3c')).toBe('/img/printers/h3c.png');
      expect(getPrinterImage('N10')).toBe('/img/printers/h3c.png');
    });

    it('does not take the H2C image', () => {
      expect(getPrinterImage('H2C')).toBe('/img/printers/h2c.png');
    });
  });

  describe('X2D (#988)', () => {
    it('resolves display name "X2D" to x2d.png', () => {
      expect(getPrinterImage('X2D')).toBe('/img/printers/x2d.png');
    });

    it('resolves case-insensitive variants', () => {
      expect(getPrinterImage('x2d')).toBe('/img/printers/x2d.png');
      expect(getPrinterImage(' X2D ')).toBe('/img/printers/x2d.png');
    });

    it('resolves the internal SSDP code "N6" to x2d.png', () => {
      expect(getPrinterImage('N6')).toBe('/img/printers/x2d.png');
    });

    it('does not match X2D on unrelated model strings', () => {
      // Regression guard: a hypothetical future "X2" model must not
      // silently pick up x2d.png until it's explicitly mapped.
      expect(getPrinterImage('X2E')).toBe('/img/printers/default.png');
    });
  });

  describe('A2L (#1684)', () => {
    it('resolves display name "A2L" to a2l.png', () => {
      expect(getPrinterImage('A2L')).toBe('/img/printers/a2l.png');
    });

    it('resolves case-insensitive variants', () => {
      expect(getPrinterImage('a2l')).toBe('/img/printers/a2l.png');
      expect(getPrinterImage(' A2L ')).toBe('/img/printers/a2l.png');
    });

    it('resolves the internal SSDP code "N9" to a2l.png', () => {
      expect(getPrinterImage('N9')).toBe('/img/printers/a2l.png');
    });

    it('does not match A2L on unrelated A-series strings', () => {
      // Regression guard: a hypothetical future "A2M" or similar must not
      // silently pick up a2l.png until it's explicitly mapped, and "A1" /
      // "A1 Mini" must still resolve to their own artwork.
      expect(getPrinterImage('A2M')).toBe('/img/printers/default.png');
      expect(getPrinterImage('A1')).toBe('/img/printers/a1.png');
      expect(getPrinterImage('A1 Mini')).toBe('/img/printers/a1mini.png');
    });
  });

  describe('regression: existing families unchanged', () => {
    it('X1C → x1c.png', () => {
      expect(getPrinterImage('X1C')).toBe('/img/printers/x1c.png');
    });

    it('X1E → x1e.png', () => {
      expect(getPrinterImage('X1E')).toBe('/img/printers/x1e.png');
    });

    it('H2D → h2d.png', () => {
      expect(getPrinterImage('H2D')).toBe('/img/printers/h2d.png');
    });

    it('H2D Pro → h2dpro.png', () => {
      expect(getPrinterImage('H2D Pro')).toBe('/img/printers/h2dpro.png');
    });

    it('P2S → p2s.png', () => {
      expect(getPrinterImage('P2S')).toBe('/img/printers/p2s.png');
    });

    it('P1S → p1s.png', () => {
      // Ensure that P1S still resolves correctly
      expect(getPrinterImage('P1S')).toBe('/img/printers/p1s.png');
    });

    it('A1 Mini → a1mini.png (not a1.png)', () => {
      // The "a1mini" branch must run before the generic "a1" branch —
      // the X2D branch was inserted above both and must not break order.
      expect(getPrinterImage('A1 Mini')).toBe('/img/printers/a1mini.png');
    });

    it('null / undefined → default.png', () => {
      expect(getPrinterImage(null)).toBe('/img/printers/default.png');
      expect(getPrinterImage(undefined)).toBe('/img/printers/default.png');
    });

    it('unknown model → default.png', () => {
      expect(getPrinterImage('SomeFuturePrinter')).toBe(
        '/img/printers/default.png',
      );
    });
  });
});

// Mirrors backend/tests/unit/test_scheduler_model_mismatch.py — the frontend
// table must stay in sync with backend GCODE_COMPAT_FAMILIES (#2578).
describe('isGcodeCompatible', () => {
  it('accepts same model', () => {
    expect(isGcodeCompatible('X1C', 'X1C')).toBe(true);
    expect(isGcodeCompatible('H2D', 'H2D')).toBe(true);
  });

  it('accepts the X1/P1 interchange family', () => {
    expect(isGcodeCompatible('X1C', 'P1S')).toBe(true);
    expect(isGcodeCompatible('X1C', 'P1P')).toBe(true);
    expect(isGcodeCompatible('P1S', 'X1E')).toBe(true);
    expect(isGcodeCompatible('X1', 'P1P')).toBe(true);
  });

  it('rejects cross-family targets', () => {
    // The reporter's case: X1C-sliced G-code targeted at an H2D (#2578)
    expect(isGcodeCompatible('X1C', 'H2D')).toBe(false);
    expect(isGcodeCompatible('P1S', 'H2D')).toBe(false);
    expect(isGcodeCompatible('X1C', 'A1')).toBe(false);
    expect(isGcodeCompatible('A1', 'A1 Mini')).toBe(false);
    expect(isGcodeCompatible('H2D', 'H2S')).toBe(false);
    expect(isGcodeCompatible('X1C', 'P2S')).toBe(false);
  });

  // The same pairs as the backend's test, so the print dialog never refuses a
  // printer the queue accepts, nor lets one through it refuses (#3843).
  it.each([
    ['P1S', 'Bambu Lab P1S'],
    ['P1S', 'C12'],
    ['X1C', 'Bambu Lab X1 Carbon'],
    ['X1C', 'X1 Carbon'],
    ['X1C', 'BL-P001'],
    ['A1 Mini', 'A1M'],
    ['A1 Mini', 'N1'],
    ['H2D', 'O1D'],
    ['H2D Pro', 'O1E'],
    ['P2S', 'N7'],
  ])('reads %s and %s as one model', (sliced, printer) => {
    expect(isGcodeCompatible(sliced, printer)).toBe(true);
    expect(isGcodeCompatible(printer, sliced)).toBe(true);
  });

  it('still tells models apart in any spelling', () => {
    expect(isGcodeCompatible('A1', 'Bambu Lab P1S')).toBe(false);
    expect(isGcodeCompatible('N2S', 'A1M')).toBe(false);
    expect(isGcodeCompatible('O1D', 'O1S')).toBe(false);
  });

  it('is fail-safe on unknown metadata', () => {
    expect(isGcodeCompatible(null, 'H2D')).toBe(true);
    expect(isGcodeCompatible('X1C', null)).toBe(true);
    expect(isGcodeCompatible(undefined, undefined)).toBe(true);
    expect(isGcodeCompatible('', 'H2D')).toBe(true);
  });

  it('normalizes case, spaces and dashes', () => {
    expect(isGcodeCompatible('x1c', 'X1C')).toBe(true);
    expect(isGcodeCompatible('A1 Mini', 'A1-MINI')).toBe(true);
    expect(isGcodeCompatible('H2D Pro', 'H2DPRO')).toBe(true);
  });
});

describe('filterCompatibleQueueItems — force-color PLA variant (#2650)', () => {
  const makeItem = (
    overrides: Array<{ slot_id: number; type: string; color: string; tray_info_idx?: string; force_color_match?: boolean }>,
  ): PrintQueueItem => ({ id: 1, filament_overrides: overrides } as unknown as PrintQueueItem);

  // A job sliced for White PLA Matte (GFA01).
  const matteJob = makeItem([
    { slot_id: 1, type: 'PLA', color: '#FFFFFF', tray_info_idx: 'GFA01', force_color_match: true },
  ]);
  const loadedTypes = new Set(['PLA']);
  const loaded = new Set(['PLA:ffffff']);

  it('rejects a printer loaded only with other white PLA variants (Basic/Silk)', () => {
    const variants = new Set(['PLA:ffffff:GFA00', 'PLA:ffffff:GFA06']);
    expect(filterCompatibleQueueItems([matteJob], loadedTypes, loaded, variants)).toHaveLength(0);
  });

  it('accepts a printer loaded with the matching variant (Matte GFA01)', () => {
    const variants = new Set(['PLA:ffffff:GFA00', 'PLA:ffffff:GFA01']);
    expect(filterCompatibleQueueItems([matteJob], loadedTypes, loaded, variants)).toHaveLength(1);
  });

  it('accepts a same-colour spool that reports no tray_info_idx (custom/third-party)', () => {
    const variants = new Set(['PLA:ffffff:']);
    expect(filterCompatibleQueueItems([matteJob], loadedTypes, loaded, variants)).toHaveLength(1);
  });

  it('falls back to type+colour when no variant data is supplied', () => {
    // loadedVariants omitted → the hint is never stricter than the data it has.
    expect(filterCompatibleQueueItems([matteJob], loadedTypes, loaded)).toHaveLength(1);
  });

  it('an override without a tray_info_idx keeps the old type+colour behaviour', () => {
    const noIdxJob = makeItem([{ slot_id: 1, type: 'PLA', color: '#FFFFFF', force_color_match: true }]);
    const variants = new Set(['PLA:ffffff:GFA06']);
    expect(filterCompatibleQueueItems([noIdxJob], loadedTypes, loaded, variants)).toHaveLength(1);
  });
});

describe('filterCompatibleQueueItems — a colour no eye tells apart (#3763)', () => {
  const makeItem = (tray_info_idx?: string): PrintQueueItem =>
    ({
      id: 1,
      filament_overrides: [{ slot_id: 1, type: 'PLA', color: '#55B687', tray_info_idx, force_color_match: true }],
    }) as unknown as PrintQueueItem;
  const types = new Set(['PLA']);

  it('accepts the spool of the report, one shade off', () => {
    expect(filterCompatibleQueueItems([makeItem()], types, new Set(['PLA:55b688']))).toHaveLength(1);
    expect(
      filterCompatibleQueueItems([makeItem('GFL96')], types, new Set(['PLA:55b688']), new Set(['PLA:55b688:'])),
    ).toHaveLength(1);
  });

  it('rejects a shade an eye can tell apart', () => {
    expect(filterCompatibleQueueItems([makeItem()], types, new Set(['PLA:55b68c']))).toHaveLength(0);
    expect(
      filterCompatibleQueueItems([makeItem('GFL96')], types, new Set(['PLA:55b68c']), new Set(['PLA:55b68c:'])),
    ).toHaveLength(0);
  });

  it('still needs the variant and the type', () => {
    expect(
      filterCompatibleQueueItems([makeItem('GFA06')], types, new Set(['PLA:55b688']), new Set(['PLA:55b688:GFA00'])),
    ).toHaveLength(0);
    expect(filterCompatibleQueueItems([makeItem()], types, new Set(['PETG:55b687']))).toHaveLength(0);
  });
});

describe('filterCompatibleQueueItems — printer-targeted jobs (#3133)', () => {
  // A job moved from "Any P2S" to one P2S keeps its override. The printer is
  // already chosen, so a colour it has not loaded must not hide the job from
  // that printer's card — the scheduler maps the trays at dispatch.
  const boneWhite = [{ slot_id: 1, type: 'PLA', color: '#F5F5DC', force_color_match: false }];
  const loadedTypes = new Set(['PLA']);
  const loadedBrown = new Set(['PLA:8b4513']);

  it('keeps a specific-printer job whose override colour is not loaded', () => {
    const item = { id: 1, printer_id: 3, filament_overrides: boneWhite } as unknown as PrintQueueItem;
    expect(filterCompatibleQueueItems([item], loadedTypes, loadedBrown)).toHaveLength(1);
  });

  it('still filters the same job while it targets any printer of a model', () => {
    const item = { id: 1, printer_id: null, target_model: 'P2S', filament_overrides: boneWhite } as unknown as PrintQueueItem;
    expect(filterCompatibleQueueItems([item], loadedTypes, loadedBrown)).toHaveLength(0);
  });
});

describe('filterCompatibleQueueItems — a job with alternatives (#3815)', () => {
  // Queued for an H3C first and an H2D second: the row carries the H3C slice's
  // needs, the H2D slice needs PETG.
  const job = {
    id: 1,
    printer_id: null,
    target_model: 'H3C',
    required_filament_types: ['PLA'],
    filament_overrides: null,
    variants: [
      { library_file_id: 1, filename: 'a_h3c.3mf', target_model: 'H3C', position: 0, clears_plate: false, required_filament_types: ['PLA'] },
      { library_file_id: 2, filename: 'a_h2d.3mf', target_model: 'H2D', position: 1, clears_plate: false, required_filament_types: ['PETG'] },
    ],
  } as unknown as PrintQueueItem;

  it("checks an H2D against the H2D slice's filament, not the first one's", () => {
    expect(filterCompatibleQueueItems([job], new Set(['PETG']), undefined, undefined, 'H2D')).toEqual([job]);
    expect(filterCompatibleQueueItems([job], new Set(['PLA']), undefined, undefined, 'H2D')).toEqual([]);
  });

  it('checks the first model against its own slice', () => {
    expect(filterCompatibleQueueItems([job], new Set(['PLA']), undefined, undefined, 'h3c')).toEqual([job]);
    expect(filterCompatibleQueueItems([job], new Set(['PETG']), undefined, undefined, 'H3C')).toEqual([]);
  });

  it('uses the row when the printer model is not given', () => {
    expect(filterCompatibleQueueItems([job], new Set(['PLA']))).toEqual([job]);
  });
});

describe('filterCompatibleQueueItems — approved colours (#3721)', () => {
  // White PLA Matte, or grey of any variant.
  const job = (over: Record<string, unknown> = {}): PrintQueueItem =>
    ({
      id: 1,
      filament_overrides: [
        {
          slot_id: 1,
          type: 'PLA',
          color: '#FFFFFF',
          tray_info_idx: 'GFA01',
          force_color_match: true,
          alt_colors: [{ color: '#8E9089', color_name: 'Grey' }, { color: '#0000FF', tray_info_idx: 'GFA06' }],
          ...over,
        },
      ],
    }) as unknown as PrintQueueItem;
  const fits = (item: PrintQueueItem, ...trays: string[]) =>
    filterCompatibleQueueItems(
      [item],
      new Set(['PLA', 'PETG']),
      new Set(trays.map((key) => key.split(':').slice(0, 2).join(':'))),
      new Set(trays),
    ).length === 1;

  it('accepts a printer with only the second colour loaded', () => {
    expect(fits(job(), 'PLA:8e9089:GFA00')).toBe(true);
  });
  it('rejects a colour off the list, and an approved colour of another type', () => {
    expect(fits(job(), 'PLA:000000:GFA01')).toBe(false);
    expect(fits(job(), 'PETG:8e9089:')).toBe(false);
  });
  it('judges each colour with its own variant', () => {
    expect(fits(job(), 'PLA:0000ff:GFA01')).toBe(false);
    expect(fits(job(), 'PLA:0000ff:GFA06')).toBe(true);
    expect(fits(job(), 'PLA:ffffff:GFA00')).toBe(false);
  });
  it('ignores the list without a forced colour', () => {
    expect(fits(job({ force_color_match: false }), 'PLA:8e9089:')).toBe(false);
  });
  it('reads a generic preset as no variant, as the scheduler does (#4036)', () => {
    expect(fits(job({ tray_info_idx: 'GFL99', alt_colors: undefined }), 'PLA:ffffff:GFA00')).toBe(true);
    expect(fits(job(), 'PLA:ffffff:GFL99')).toBe(true);
  });
});
