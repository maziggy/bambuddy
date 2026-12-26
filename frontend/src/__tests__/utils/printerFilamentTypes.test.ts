/**
 * Slot types read from a preset name (#4006).
 *
 * A `\b` match on a short list of base materials found "PETG" inside
 * "PETG-CF", so a PETG-CF preset went into the slot as PETG and a job sliced
 * for PETG-CF waited forever.
 */
import { describe, expect, it } from 'vitest';
import { findPrinterFilamentType, isPrinterFilamentType } from '../../utils/printerFilamentTypes';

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

// That PRINTER_FILAMENT_TYPES matches the backend's list is checked by
// backend/tests/unit/test_printer_filament_types_4006.py: the frontend test
// container has no backend/.
