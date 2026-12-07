import type { MixedFilament } from '../types/plates';
import { getColorName } from './colors';

/** One physical filament a mix is printed from. `color` is null when the plate
 *  does not list that slot. `percent` is its whole-percent share, or null when
 *  the file gives none (and always for a gradient, whose share changes). */
export interface MixPart {
  slotId: number;
  color: string | null;
  label: string;
  percent: number | null;
}

/** How a mixed filament (#3901) is printed: its parts and, for a Z gradient,
 *  the first part's share at the bottom and the top, in whole percent. */
export interface MixRecipe {
  parts: MixPart[];
  gradient: { start: number; end: number } | null;
}

/**
 * Describe a mix in terms of the plate's physical filaments.
 *
 * `labels` is index-aligned with `filaments`: the color label each physical row
 * already shows, so "Cyan" in a recipe is the "Cyan" row above it. Without it,
 * the label is the color's name. Two parts that would read the same get their
 * hex, since a recipe of "White + White" says nothing.
 */
export function describeMix(
  mix: MixedFilament,
  filaments: ReadonlyArray<{ slot_id: number; color: string }>,
  labels: ReadonlyArray<string> | undefined,
  slotLabel: (n: number) => string,
): MixRecipe {
  const withRatios = mix.gradient === null && mix.ratios.length === mix.components.length;
  const parts: MixPart[] = mix.components.map((slotId, i) => {
    const index = filaments.findIndex((f) => f.slot_id === slotId);
    const percent = withRatios ? Math.round(mix.ratios[i] * 100) : null;
    if (index < 0) return { slotId, color: null, label: slotLabel(slotId), percent };
    const color = filaments[index].color;
    return { slotId, color, label: labels?.[index] || getColorName(color), percent };
  });

  const seen = new Map<string, number>();
  for (const part of parts) seen.set(part.label, (seen.get(part.label) ?? 0) + 1);
  for (const part of parts) {
    if ((seen.get(part.label) ?? 0) > 1 && part.color) part.label = `${part.label} (${part.color.toUpperCase()})`;
  }

  return {
    parts,
    gradient: mix.gradient
      ? { start: Math.round(mix.gradient.start * 100), end: Math.round(mix.gradient.end * 100) }
      : null,
  };
}

const FALLBACK = '#808080';

/** `a` and `b` (#RRGGBB) mixed with `shareA` of `a`, as #RRGGBB; null for anything else. */
export function blendHex(a: string, b: string, shareA: number): string | null {
  const rgb = (hex: string) => (/^#[0-9a-f]{6}$/i.test(hex) ? [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)) : null);
  const [ca, cb] = [rgb(a), rgb(b)];
  if (!ca || !cb) return null;
  const channel = (i: number) => Math.round(ca[i] * shareA + cb[i] * (1 - shareA));
  return `#${[0, 1, 2].map((i) => channel(i).toString(16).padStart(2, '0')).join('')}`.toUpperCase();
}

/**
 * The CSS background for a mix's swatch. A Z gradient fades from the blend at
 * its start ratio to the blend at its end ratio (a 90% → 10% Cyan → Magenta
 * fade never reaches pure Cyan or pure Magenta), left to right, the way its
 * recipe reads beside it; a vertical swatch read top down looked reversed.
 */
export function mixSwatch(mix: MixedFilament, recipe: MixRecipe): string {
  if (!mix.gradient) return mix.color || FALLBACK;
  const [first, second] = recipe.parts;
  if (recipe.parts.length === 2 && first.color && second.color) {
    const start = blendHex(first.color, second.color, mix.gradient.start);
    const end = blendHex(first.color, second.color, mix.gradient.end);
    if (start && end) return `linear-gradient(to right, ${start}, ${end})`;
  }
  return `linear-gradient(to right, ${recipe.parts.map((p) => p.color ?? FALLBACK).join(', ')})`;
}
