/**
 * The nozzle side helpers of the Slice dialog (#3814).
 */
import { describe, it, expect } from 'vitest';
import type { LoadedSpoolPrinter } from '../../api/client';
import {
  autoSide,
  defaultNozzleFlows,
  fittedSides,
  hasNozzleSideChoice,
  resolvedSide,
  sideMisfit,
  sideSize,
} from '../../utils/sliceNozzleFlow';

function h2d(name: string, left: string | null, right: string | null): LoadedSpoolPrinter {
  return {
    id: name.length,
    name,
    model: 'H2D',
    ams: [],
    external: [],
    external_holders: 2,
    nozzles: [
      { extruder_id: 0, diameter: right, flow: 'High Flow' },
      { extruder_id: 1, diameter: left, flow: 'Standard' },
    ],
  };
}

describe('nozzle side helpers (#3814)', () => {
  it('offers the side on dual-nozzle printers without a rack', () => {
    expect(hasNozzleSideChoice('H2D')).toBe(true);
    expect(hasNozzleSideChoice('X2D')).toBe(true);
    expect(hasNozzleSideChoice('H2C')).toBe(false);
    expect(hasNozzleSideChoice('P2S')).toBe(false);
    expect(hasNozzleSideChoice(null)).toBe(false);
  });

  it('reads every printer that reports both sizes, by slicer extruder', () => {
    const fitted = fittedSides([h2d('Attic', null, '0.4'), h2d('Farm', '0.2', '0.4')], 'H2D');
    expect(fitted).toEqual([{ printerName: 'Farm', sizes: { 1: '0.2', 2: '0.4' } }]);
    expect(fittedSides([h2d('Farm', '0.2', '0.4')], 'H2C')).toEqual([]);
  });

  it('Auto goes where the sizes of every printer decide, and is undecided otherwise', () => {
    const mixed = fittedSides([h2d('Farm', '0.2', '0.4')], 'H2D');
    expect(autoSide(mixed, '0.4')).toBe(2);
    expect(autoSide(mixed, '0.2')).toBe(1);
    expect(autoSide(mixed, '0.6')).toBeNull();
    expect(autoSide(mixed, null)).toBeNull();
    expect(autoSide([], '0.4')).toBeNull();
    const disagree = fittedSides([h2d('A', '0.2', '0.4'), h2d('B', '0.4', '0.2')], 'H2D');
    expect(autoSide(disagree, '0.4')).toBeNull();
    expect(resolvedSide(0, disagree, '0.4')).toBe(1);
    expect(resolvedSide(0, mixed, '0.4')).toBe(2);
    expect(resolvedSide(1, mixed, '0.4')).toBe(1);
  });

  it('names the first printer a side does not fit, and a size all printers share', () => {
    const fitted = fittedSides([h2d('A', '0.4', '0.4'), h2d('B', '0.2', '0.4')], 'H2D');
    expect(sideMisfit(fitted, 1, '0.4')?.printerName).toBe('B');
    expect(sideMisfit(fitted, 2, '0.4')).toBeNull();
    expect(sideMisfit(fitted, 1, null)).toBeNull();
    expect(sideSize(fitted, 2)).toBe('0.4');
    expect(sideSize(fitted, 1)).toBeNull();
  });

  it('needs the profile size only on the sides the slice uses', () => {
    const printers = [h2d('Farm', '0.2', '0.4')];
    expect(defaultNozzleFlows(printers, 'H2D', '0.4')).toBeNull();
    expect(defaultNozzleFlows(printers, 'H2D', '0.4', new Set([2]))).toEqual({
      flows: ['Standard', 'High Flow'],
      printerName: 'Farm',
    });
    expect(defaultNozzleFlows(printers, 'H2D', '0.4', new Set([1]))).toBeNull();
  });
});
