/**
 * Amounts in the chosen number format (#4189).
 */

import { afterEach, describe, expect, it } from 'vitest';
import { formatDecimal, formatNumber, getNumberLocale, setNumberFormat } from '../../utils/number';
import { formatWeight } from '../../utils/weight';

// fr-FR groups with a narrow no-break space.
const NNBSP = '\u202F';

describe('number format (#4189)', () => {
  afterEach(() => setNumberFormat('system'));

  it('writes 1,234.56 with the dot format', () => {
    setNumberFormat('dot');
    expect(formatNumber(12345.678, 2)).toBe('12,345.68');
  });

  it('writes 1.234,56 with the comma format', () => {
    setNumberFormat('comma');
    expect(formatNumber(12345.678, 2)).toBe('12.345,68');
    expect(formatNumber(0.5, 1)).toBe('0,5');
  });

  it('writes 1 234,56 with the space format', () => {
    setNumberFormat('space');
    expect(formatNumber(12345.678, 2)).toBe(`12${NNBSP}345,68`);
  });

  it('keeps the digits of toFixed, trailing zeros included', () => {
    setNumberFormat('comma');
    expect(formatNumber(3, 2)).toBe('3,00');
    expect(formatNumber(2.345, 0)).toBe('2');
  });

  it('drops trailing zeros in formatDecimal', () => {
    setNumberFormat('comma');
    expect(formatDecimal(1.5, 1)).toBe('1,5');
    expect(formatDecimal(2, 1)).toBe('2');
  });

  it('never writes -0', () => {
    setNumberFormat('dot');
    expect(formatNumber(-0, 2)).toBe('0.00');
  });

  it('uses the browser locale for system and for an unknown value', () => {
    setNumberFormat('comma');
    setNumberFormat('nonsense');
    expect(getNumberLocale()).toBeUndefined();
    expect(formatNumber(1234.5, 2)).toBe(new Intl.NumberFormat(undefined, { minimumFractionDigits: 2 }).format(1234.5));
    setNumberFormat(undefined);
    expect(getNumberLocale()).toBeUndefined();
  });

  it('applies to weights', () => {
    setNumberFormat('comma');
    expect(formatWeight(1500)).toBe('1,5kg');
    expect(formatWeight(2_500_000)).toBe('2,5t');
    expect(formatWeight(350)).toBe('350g');
  });
});
