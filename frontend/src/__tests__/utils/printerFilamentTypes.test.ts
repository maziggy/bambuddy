/**
 * Slot types read from a preset name (#4006).
 *
 * A `\b` match on a short list of base materials found "PETG" inside
 * "PETG-CF", so a PETG-CF preset went into the slot as PETG and a job sliced
 * for PETG-CF waited forever.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { findPrinterFilamentType, isPrinterFilamentType, PRINTER_FILAMENT_TYPES } from '../../utils/printerFilamentTypes';

describe('findPrinterFilamentType', () => {
  it.each([
    ['Eryone PETG-CF Matte', 'PETG-CF', 'Eryone'],
    ['Bambu PETG-CF', 'PETG-CF', 'Bambu'],
    ['Bambu PLA-CF', 'PLA-CF', 'Bambu'],
    ['SUNLU PA6-CF Basic', 'PA6-CF', 'SUNLU'],
    ['Bambu ABS-GF', 'ABS-GF', 'Bambu'],
    ['Polymaker PC-ABS', 'PC-ABS', 'Polymaker'],
    ['Bambu PLA Aero', 'PLA-AERO', 'Bambu'],
    ['Polymaker PLA PLA Silk', 'PLA', 'Polymaker'],
    ['Bambu PLA-Aero', 'PLA-AERO', 'Bambu'],
    ['Bambu PETG HF', 'PETG', 'Bambu'],
    ['eSUN PLA+', 'PLA', 'eSUN'],
    ['eSUN PLA-Matte', 'PLA', 'eSUN'],
    ['Generic PCTG', 'PCTG', 'Generic'],
    ['Polymaker Nylon', 'PA', 'Polymaker'],
  ])('%s is %s', (name, type, brand) => {
    const found = findPrinterFilamentType(name);
    expect(found?.type).toBe(type);
    expect(name.slice(0, found!.index).trim()).toBe(brand);
  });

  it('finds no type inside another word', () => {
    expect(findPrinterFilamentType('SUNLU PA6 Basic')).toBeNull();
    expect(findPrinterFilamentType('Something Special')).toBeNull();
  });

  it('knows only whole slot types', () => {
    expect(isPrinterFilamentType('petg-cf')).toBe(true);
    expect(isPrinterFilamentType('PETG HF')).toBe(false);
  });
});

describe('the slot types', () => {
  it('are the backend\'s, in its order', () => {
    // The backend reduces every material to these; the two lists drifting
    // apart is how a type gets lost between the dialog and the printer.
    const source = readFileSync(
      join(__dirname, '..', '..', '..', '..', 'backend', 'app', 'utils', 'filament_types.py'),
      'utf8',
    );
    const block = source.slice(source.indexOf('_PRINTER_TYPES: tuple[str, ...] = ('));
    const tuple = block.slice(0, block.indexOf('\n)'));
    const backend = [...tuple.matchAll(/^\s+"([^"]+)",/gm)].map((m) => m[1]);
    expect(backend.length).toBeGreaterThan(30);
    expect([...PRINTER_FILAMENT_TYPES]).toEqual(backend);
  });
});
