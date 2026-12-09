/**
 * globalTraySlotLabel names the AMS slot of a global tray id. The queue's
 * colour note uses it (#3279): a P3C file whose one filament is number 2, sent
 * to slot 7 of the AMS 3P (tray 43), used to read "Slot 2".
 */
import { describe, it, expect } from 'vitest';
import { globalTraySlotLabel } from '../../utils/amsHelpers';

describe('globalTraySlotLabel', () => {
  it('names a regular AMS slot', () => {
    expect(globalTraySlotLabel(1)).toBe('A2');
    expect(globalTraySlotLabel(6)).toBe('B3');
  });

  it('names AMS 3H and AMS 3P slots of a rack printer', () => {
    expect(globalTraySlotLabel(33)).toBe('3H-6');
    expect(globalTraySlotLabel(43)).toBe('3P-7');
  });

  it('names an AMS-HT slot and the external inputs', () => {
    expect(globalTraySlotLabel(128)).toBe('HT-A');
    expect(globalTraySlotLabel(254)).toBe('Ext');
    expect(globalTraySlotLabel(249)).toMatch(/^Ext-\d$/);
  });

  it('is null for no tray', () => {
    expect(globalTraySlotLabel(-1)).toBeNull();
  });
});
