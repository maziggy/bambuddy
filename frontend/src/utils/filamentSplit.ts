import type { FilamentParts } from '../api/client';
import { formatWeight } from './weight';

// Where a print's filament goes (#3781). Each part has a colour and a glyph of
// its own, and its name, so the split reads without telling colours apart:
// hues from the Okabe-Ito palette (blue, yellow, reddish purple, orange,
// bluish green) and
// a neutral grey, with the glyph drawn dark on the colour.
export const FILAMENT_PART_STYLES: Record<keyof FilamentParts, { color: string; glyph: string }> = {
  model: { color: '#0072B2', glyph: '■' },
  support: { color: '#F0E442', glyph: '▲' },
  prime_tower: { color: '#CC79A7', glyph: '◆' },
  purges: { color: '#E69F00', glyph: '●' },
  brim_skirt: { color: '#009E73', glyph: '▼' },
  prime_line: { color: '#A3A3A3', glyph: '★' },
};

export const PART_ORDER: (keyof FilamentParts)[] = [
  'model',
  'support',
  'prime_tower',
  'purges',
  'brim_skirt',
  'prime_line',
];

/** Grams to one decimal below a kilogram, as the rest of the archive shows them. */
export function formatGrams(grams: number): string {
  return grams >= 1000 ? formatWeight(grams) : `${grams.toFixed(1)} g`;
}

export function formatShare(part: number, total: number): string {
  return (total > 0 ? part / total : 0).toLocaleString(undefined, { style: 'percent', maximumFractionDigits: 0 });
}
