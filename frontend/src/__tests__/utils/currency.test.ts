import { existsSync, readFileSync } from 'fs';
import { resolve } from 'path';
import { describe, it, expect } from 'vitest';
import { getCurrencySymbol, SUPPORTED_CURRENCIES } from '../../utils/currency';

describe('getCurrencySymbol', () => {
  it('returns $ for USD', () => {
    expect(getCurrencySymbol('USD')).toBe('$');
  });

  it('returns € for EUR', () => {
    expect(getCurrencySymbol('EUR')).toBe('€');
  });

  it('returns £ for GBP', () => {
    expect(getCurrencySymbol('GBP')).toBe('£');
  });

  it('returns ₹ for INR', () => {
    expect(getCurrencySymbol('INR')).toBe('₹');
  });

  it('returns HK$ for HKD', () => {
    expect(getCurrencySymbol('HKD')).toBe('HK$');
  });

  it('returns RM for MYR', () => {
    expect(getCurrencySymbol('MYR')).toBe('RM');
  });

  it('returns ₴ for UAH', () => {
    expect(getCurrencySymbol('UAH')).toBe('₴');
  });

  it('returns BZ$ for BZD', () => {
    expect(getCurrencySymbol('BZD')).toBe('BZ$');
  });

  it('returns ₱ for PHP', () => {
    expect(getCurrencySymbol('PHP')).toBe('₱');
  });

  it('returns E£ for EGP', () => {
    expect(getCurrencySymbol('EGP')).toBe('E£');
  });

  it('returns RD$ for DOP', () => {
    expect(getCurrencySymbol('DOP')).toBe('RD$');
  });

  it('returns د.إ for AED', () => {
    expect(getCurrencySymbol('AED')).toBe('د.إ');
  });

  it('returns the code itself for unknown currencies', () => {
    expect(getCurrencySymbol('XYZ')).toBe('XYZ');
  });

  it('is case-insensitive', () => {
    expect(getCurrencySymbol('usd')).toBe('$');
    expect(getCurrencySymbol('eur')).toBe('€');
  });
});

describe('SUPPORTED_CURRENCIES', () => {
  it('contains INR', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'INR')).toBeDefined();
  });

  it('contains EGP', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'EGP')).toBeDefined();
  });

  it('contains DOP', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'DOP')).toEqual({ code: 'DOP', label: 'DOP (RD$)' });
  });

  it('contains MYR', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'MYR')).toBeDefined();
  });

  it('contains BZD', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'BZD')).toBeDefined();
  });

  it('contains IDR', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'IDR')).toBeDefined();
  });

  it('contains PHP', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'PHP')).toEqual({ code: 'PHP', label: 'PHP (₱)' });
  });

  it('contains SAR with the riyal sign and its code (#3845)', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'SAR')).toEqual({ code: 'SAR', label: 'SAR (\u20C1)' });
    expect(getCurrencySymbol('sar')).toBe('\u20C1');
  });

  it('contains AED with the UAE dirham symbol', () => {
    expect(SUPPORTED_CURRENCIES.find((c) => c.code === 'AED')).toEqual({ code: 'AED', label: 'AED (د.إ)' });
    expect(getCurrencySymbol('aed')).toBe('د.إ');
  });

  it('has 36 entries', () => {
    expect(SUPPORTED_CURRENCIES).toHaveLength(36);
  });
});

describe('riyal sign font (#3845)', () => {
  // Most system fonts have no U+20C1 yet; the app ships the glyph itself.
  const read = (rel: string) => readFileSync(resolve(__dirname, '../../..', rel), 'utf8');

  it('is served under Inter for U+20C1 only', () => {
    const css = read('src/index.css');
    expect(css).toMatch(/src: url\('\/fonts\/riyal-sign\.woff'\) format\('woff'\);\s*unicode-range: U\+20C1;/);
    expect(existsSync(resolve(__dirname, '../../../public/fonts/riyal-sign.woff'))).toBe(true);
    expect(existsSync(resolve(__dirname, '../../../public/fonts/OFL-NotoNaskhArabic.txt'))).toBe(true);
  });

  it('is cached for offline use', () => {
    expect(read('public/sw.js')).toContain("'/fonts/riyal-sign.woff'");
  });
});
