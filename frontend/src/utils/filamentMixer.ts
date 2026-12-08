/**
 * The color of a mixed filament, computed the way Bambu Studio does (#3919).
 *
 * A port of `blend_color_multi` (src/libslic3r/FilamentMixer.cpp) and
 * `lookup_measured_blend_color` (src/libslic3r/ColorDecomposeRecipe.cpp) from
 * Bambu Studio v02.09.02.62, which is AGPL-3.0: first the measured blends of
 * resources/filament_mixing/standard_color_recipes.json (exact ratio, else
 * interpolated in Lab), then the FilamentMixer polynomial model
 * (FilamentMixerModel.hpp, MIT, see filamentMixerModel.ts), blending the
 * components pairwise in order. Studio stores this color as a mix's
 * `filament_colour`, so an edited mix shows what Studio would show.
 *
 * The recipe table is loaded on first use (`loadMixRecipes`), out of the main
 * bundle; until it is, `mixColor` uses the polynomial model only.
 */

import { useEffect, useState } from 'react';
import { COEF, INTERCEPT, POWERS } from './filamentMixerModel';

interface Lab {
  l: number;
  a: number;
  b: number;
}

interface Anchor {
  ratios: number[];
  lab: Lab;
  hex: string;
}

interface RecipeFile {
  entries: Array<{ c: string[]; r: number[]; lab: [number, number, number]; hex: string }>;
}

let index: Map<string, Anchor[]> | null = null;
let loading: Promise<void> | null = null;

/** Load Studio's measured blends; resolves once `mixColor` can use them. */
export function loadMixRecipes(): Promise<void> {
  if (!loading) {
    loading = import('../data/mixRecipes.json').then((mod) => {
      const file = ((mod as { default?: RecipeFile }).default ?? mod) as RecipeFile;
      const built = new Map<string, Anchor[]>();
      for (const entry of file.entries) {
        const canon = canonicalize(entry.c, entry.r);
        if (!canon) continue;
        const list = built.get(canon.key) ?? [];
        list.push({ ratios: canon.ratios, lab: { l: entry.lab[0], a: entry.lab[1], b: entry.lab[2] }, hex: entry.hex });
        built.set(canon.key, list);
      }
      index = built;
    });
  }
  return loading;
}

/** Whether the measured blends are loaded. */
export function mixRecipesLoaded(): boolean {
  return index !== null;
}

/**
 * Loads the measured blends and re-renders the caller once they are in, so a
 * swatch drawn before then is redrawn with Studio's measured color.
 */
export function useMixRecipes(): boolean {
  const [loaded, setLoaded] = useState(mixRecipesLoaded);
  useEffect(() => {
    if (loaded) return;
    let live = true;
    loadMixRecipes().then(
      () => live && setLoaded(true),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [loaded]);
  return loaded;
}

type Rgb = [number, number, number];

function parseHex(hex: string): Rgb | null {
  const m = /^#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})/.exec(hex);
  return m ? [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)] : null;
}

function toHex([r, g, b]: Rgb): string {
  return `#${[r, g, b].map((v) => v.toString(16).toUpperCase().padStart(2, '0')).join('')}`;
}

/** C++ `std::lround`: half away from zero. */
function lround(x: number): number {
  return x < 0 ? -Math.round(-x) : Math.round(x);
}

// Pairs of (normalized hex, ratio) sorted as std::sort sorts std::pair: by hex
// (ASCII), then ratio. The key, the concatenated hexes, encodes the count.
function canonicalize(hexes: string[], ratios: number[]): { key: string; ratios: number[] } | null {
  if (hexes.length === 0 || hexes.length !== ratios.length) return null;
  const pairs: Array<[string, number]> = [];
  for (let i = 0; i < hexes.length; i++) {
    const rgb = parseHex(hexes[i]);
    if (!rgb) return null;
    pairs.push([toHex(rgb), ratios[i]]);
  }
  pairs.sort((x, y) => (x[0] < y[0] ? -1 : x[0] > y[0] ? 1 : x[1] - y[1]));
  return { key: pairs.map((p) => p[0]).join(''), ratios: pairs.map((p) => p[1]) };
}

function labToHex(lab: Lab): string {
  const fInv = (t: number) => {
    const eps = 216.0 / 24389.0;
    const kappa = 24389.0 / 27.0;
    const t3 = t * t * t;
    return t3 > eps ? t3 : (t * 116.0 - 16.0) / kappa;
  };
  const fy = (lab.l + 16.0) / 116.0;
  const fx = lab.a / 500.0 + fy;
  const fz = fy - lab.b / 200.0;
  const X = 0.95047 * fInv(fx);
  const Y = 1.0 * fInv(fy);
  const Z = 1.08883 * fInv(fz);
  const r = 3.2406 * X - 1.5372 * Y - 0.4986 * Z;
  const g = -0.9689 * X + 1.8758 * Y + 0.0415 * Z;
  const b = 0.0557 * X - 0.204 * Y + 1.057 * Z;
  const gamma = (c: number) => {
    const v = Math.max(0.0, Math.min(1.0, c));
    return v <= 0.0031308 ? 12.92 * v : 1.055 * Math.pow(v, 1.0 / 2.4) - 0.055;
  };
  const u8 = (c: number) => Math.max(0, Math.min(255, lround(gamma(c) * 255.0)));
  return toHex([u8(r), u8(g), u8(b)]);
}

function lookupMeasured(hexes: string[], weights: number[]): string | null {
  if (!index || hexes.length < 2 || hexes.length !== weights.length) return null;
  const canon = canonicalize(hexes, weights);
  if (!canon) return null;
  const ratios = canon.ratios;

  // Normalize to a sum of 100; the rounding remainder goes to the largest.
  const sum = ratios.reduce((s, r) => s + r, 0);
  if (sum > 0 && sum !== 100) {
    let newSum = 0;
    for (let i = 0; i < ratios.length; i++) {
      ratios[i] = lround((ratios[i] * 100.0) / sum);
      newSum += ratios[i];
    }
    if (newSum !== 100) {
      let max = 0;
      for (let i = 1; i < ratios.length; i++) if (ratios[i] > ratios[max]) max = i;
      ratios[max] += 100 - newSum;
    }
  }

  const anchors = index.get(canon.key);
  if (!anchors) return null;
  for (const a of anchors) {
    if (a.ratios.length === ratios.length && a.ratios.every((r, i) => r === ratios[i])) return a.hex;
  }
  if (anchors.length < 2) return null;

  if (hexes.length === 2) {
    // Linear in Lab along the first ratio; past the ends, the end segment extended.
    const byRatio = [...anchors].sort((a, b) => a.ratios[0] - b.ratios[0]);
    const x = ratios[0];
    let lo = 0;
    while (lo + 2 < byRatio.length && byRatio[lo + 1].ratios[0] <= x) lo++;
    const a0 = byRatio[lo];
    const a1 = byRatio[lo + 1];
    const span = a1.ratios[0] - a0.ratios[0];
    const t = span > 0 ? (x - a0.ratios[0]) / span : 0.0;
    return labToHex({
      l: a0.lab.l + t * (a1.lab.l - a0.lab.l),
      a: a0.lab.a + t * (a1.lab.a - a0.lab.a),
      b: a0.lab.b + t * (a1.lab.b - a0.lab.b),
    });
  }

  // Three or more: inverse-distance weighting (p = 2) over the three nearest
  // anchors in the plane of the first two ratios.
  const ra = ratios[0];
  const rb = ratios[1];
  const dists: Array<[number, Anchor]> = [];
  for (const a of anchors) {
    const d = Math.sqrt(Math.pow(ra - a.ratios[0], 2.0) + Math.pow(rb - a.ratios[1], 2.0));
    if (d === 0.0) return a.hex;
    dists.push([d, a]);
  }
  const k = Math.min(3, dists.length);
  partialSort(dists, k, (x, y) => x[0] < y[0]);
  let numL = 0.0;
  let numA = 0.0;
  let numB = 0.0;
  let den = 0.0;
  for (let j = 0; j < k; j++) {
    const w = 1.0 / (dists[j][0] * dists[j][0]);
    numL += w * dists[j][1].lab.l;
    numA += w * dists[j][1].lab.a;
    numB += w * dists[j][1].lab.b;
    den += w;
  }
  return labToHex({ l: numL / den, a: numA / den, b: numB / den });
}

/**
 * libstdc++'s `std::partial_sort` (a heap select, then a heap sort of the
 * first `k`), so anchors at exactly the same distance are picked as Studio
 * picks them: a stable sort keeps a different one of a tie.
 */
function partialSort<T>(items: T[], k: number, less: (a: T, b: T) => boolean): void {
  const adjustHeap = (hole: number, len: number, value: T) => {
    const top = hole;
    let child = hole;
    while (child < Math.floor((len - 1) / 2)) {
      child = 2 * (child + 1);
      if (less(items[child], items[child - 1])) child--;
      items[hole] = items[child];
      hole = child;
    }
    if ((len & 1) === 0 && child === Math.floor((len - 2) / 2)) {
      child = 2 * (child + 1);
      items[hole] = items[child - 1];
      hole = child - 1;
    }
    let parent = Math.floor((hole - 1) / 2);
    while (hole > top && less(items[parent], value)) {
      items[hole] = items[parent];
      hole = parent;
      parent = Math.floor((hole - 1) / 2);
    }
    items[hole] = value;
  };
  const popHeap = (last: number, result: number) => {
    const value = items[result];
    items[result] = items[0];
    adjustHeap(0, last, value);
  };
  if (k >= 2) {
    for (let parent = Math.floor((k - 2) / 2); parent >= 0; parent--) adjustHeap(parent, k, items[parent]);
  }
  for (let i = k; i < items.length; i++) if (less(items[i], items[0])) popHeap(k, i);
  for (let last = k; last > 1; last--) popHeap(last - 1, last - 1);
}

/** FilamentMixer's `lerp`: `t` is single precision, as Studio passes it. */
function lerp(c1: Rgb, c2: Rgb, t: number): Rgb {
  if (t <= 0.0) return c1;
  if (t >= 1.0) return c2;
  const x = [c1[0], c1[1], c1[2], c2[0], c2[1], c2[2], t];
  const features = new Array<number>(POWERS.length);
  for (let i = 0; i < POWERS.length; i++) {
    let val = 1.0;
    for (let j = 0; j < 7; j++) {
      const exp = POWERS[i][j];
      if (exp !== 0) {
        let p = 1.0;
        for (let e = 0; e < exp; e++) p *= x[j];
        val *= p;
      }
    }
    features[i] = val;
  }
  const out: Rgb = [0, 0, 0];
  for (let c = 0; c < 3; c++) {
    let sum = INTERCEPT[c];
    for (let i = 0; i < POWERS.length; i++) sum += features[i] * COEF[i][c];
    out[c] = Math.max(0, Math.min(255, Math.trunc(sum)));
  }
  return out;
}

/**
 * The color of a mix of `colors` in proportion to `weights` (any scale), as
 * `#RRGGBB`. Weights are scaled to integers as Studio's dialog does
 * (ratio * 10000).
 */
export function mixColor(colors: string[], weights: number[]): string {
  const ints = weights.map((w) => lround(w * 10000));
  if (colors.length >= 2 && colors.length === ints.length) {
    const measured = lookupMeasured(colors, ints);
    if (measured) return measured;
  }
  if (colors.length === 0) return '#000000';
  if (colors.length === 1) return toHex(parseHex(colors[0]) ?? [128, 128, 128]);

  let rgb: Rgb = [128, 128, 128];
  let accumulated = 0;
  for (let i = 0; i < colors.length && i < ints.length; i++) {
    if (ints[i] <= 0) continue;
    const c = parseHex(colors[i]) ?? [128, 128, 128];
    if (accumulated === 0) {
      rgb = c;
      accumulated = ints[i];
    } else {
      const total = accumulated + ints[i];
      rgb = lerp(rgb, c, Math.fround(Math.fround(ints[i]) / Math.fround(total)));
      accumulated = total;
    }
  }
  return accumulated === 0 ? '#000000' : toHex(rgb);
}
