import type { MixedFilament } from '../types/plates';
import { mixColor } from './filamentMixer';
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

/**
 * `a` and `b` (#RRGGBB) mixed with `shareA` of `a`, as #RRGGBB, the way Bambu
 * Studio colors a gradient's bands (#3919); null for anything else.
 */
export function blendHex(a: string, b: string, shareA: number): string | null {
  if (!/^#[0-9a-f]{6}$/i.test(a) || !/^#[0-9a-f]{6}$/i.test(b)) return null;
  return mixColor([a, b], [shareA, 1 - shareA]);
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

/**
 * A mix's color as Bambu Studio recomputes it from its components' colors
 * (`recompute_mixed_slot_colors`, src/slic3r/GUI/FilamentBitmapUtils.cpp,
 * v02.09.02.62): a gradient is its first and last components at 50/50 whatever
 * its range, any other mix its components at `ratios` (the mix's own, as
 * Studio reads them, by default). Null when a component has no usable color.
 */
export function studioMixColor(
  mix: MixedFilament,
  colorOf: (slotId: number) => string | null | undefined,
  ratios?: number[],
): string | null {
  const gradient = mix.gradient !== null && mix.components.length >= 2;
  const ids = gradient ? [mix.components[0], mix.components[mix.components.length - 1]] : mix.components;
  const weights = gradient ? [0.5, 0.5] : (ratios ?? studioRatios(mix));
  if (ids.length === 0 || weights.length !== ids.length) return null;
  const colors = ids.map((id) => colorOf(id) ?? '');
  if (colors.some((c) => !/^#[0-9a-f]{6}/i.test(c))) return null;
  return mixColor(colors, weights);
}

/**
 * A mix's shares as Bambu Studio reads them (`parse_mixed_ratios`,
 * src/libslic3r/FilamentMixer.cpp): non-positive values dropped, a list that
 * doesn't match the components taken as equal shares, any other normalized
 * to a sum of 1.
 */
export function studioRatios(mix: MixedFilament): number[] {
  const n = mix.components.length;
  const positive = mix.ratios.filter((r) => r > 0);
  if (n === 0) return [];
  if (positive.length !== n) return mix.components.map(() => 1 / n);
  const sum = positive.reduce((a, b) => a + b, 0);
  return Math.abs(sum - 1) > 1e-6 ? positive.map((r) => r / sum) : positive;
}
