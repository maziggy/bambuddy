/**
 * Numbers for people to read: costs, weights, energy, percentages (#4189).
 *
 * The format comes from Settings > General > Number format. Layout and
 * SpoolBuddyLayout pass the setting in with setNumberFormat while rendering,
 * so every page below them uses it without being handed it.
 *
 * Only for display. Inputs, CSV exports, the API and technical values
 * (K values, nozzle sizes, temperatures, scores) keep plain numbers.
 */

export type NumberFormat = 'system' | 'dot' | 'comma' | 'space';

export const NUMBER_FORMATS: NumberFormat[] = ['system', 'dot', 'comma', 'space'];

// A locale that writes each format: 1,234.56 / 1.234,56 / 1 234,56.
// undefined = the browser's own locale.
const LOCALES: Record<NumberFormat, string | undefined> = {
  system: undefined,
  dot: 'en-US',
  comma: 'de-DE',
  space: 'fr-FR',
};

let current: NumberFormat = 'system';
const formatters = new Map<string, Intl.NumberFormat>();

export function setNumberFormat(format: string | null | undefined): void {
  const next = NUMBER_FORMATS.includes(format as NumberFormat) ? (format as NumberFormat) : 'system';
  if (next !== current) {
    current = next;
    formatters.clear();
  }
}

function formatter(minDigits: number, maxDigits: number): Intl.NumberFormat {
  const key = `${minDigits}:${maxDigits}`;
  let f = formatters.get(key);
  if (!f) {
    f = new Intl.NumberFormat(LOCALES[current], {
      minimumFractionDigits: minDigits,
      maximumFractionDigits: maxDigits,
    });
    formatters.set(key, f);
  }
  return f;
}

// -0 would print as "-0".
const plain = (value: number) => (Object.is(value, -0) ? 0 : value);

/** Like value.toFixed(digits), in the chosen number format. */
export function formatNumber(value: number, digits = 0): string {
  return formatter(digits, digits).format(plain(value));
}

/** Up to maxDigits decimals, without trailing zeros: 1.5 and 2, not 1.50 and 2.00. */
export function formatDecimal(value: number, maxDigits = 1): string {
  return formatter(0, maxDigits).format(plain(value));
}

/** The locale behind the chosen format, for an Intl formatter of its own (a currency style). */
export function getNumberLocale(): string | undefined {
  return LOCALES[current];
}
