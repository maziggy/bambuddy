/**
 * The recipe of a mixed filament (#3901): which physical filaments it is
 * printed from, labelled as their rows are, with whole percentages, or the
 * first component's range for a gradient.
 */
import { beforeAll, describe, expect, it } from 'vitest';
import type { MixedFilament } from '../../types/plates';
import { getColorName } from '../../utils/colors';
import { loadMixRecipes } from '../../utils/filamentMixer';
import { blendHex, describeMix, mixSwatch } from '../../utils/mixedFilaments';

const filaments = [
  { slot_id: 1, color: '#FFFFFF' },
  { slot_id: 2, color: '#0090DA' },
  { slot_id: 3, color: '#E24585' },
  { slot_id: 5, color: '#000000' },
];
const labels = ['White', 'Cyan', 'Magenta', 'Black'];
const slotLabel = (n: number) => `Slot ${n}`;

const mix = (overrides: Partial<MixedFilament>): MixedFilament => ({
  slot_id: 9,
  type: 'PLA',
  color: '#373737',
  components: [1, 5],
  ratios: [0.1, 0.9],
  gradient: null,
  ...overrides,
});

describe('describeMix', () => {
  it('ratio mix', () => {
    expect(describeMix(mix({}), filaments, labels, slotLabel)).toEqual({
      parts: [
        { slotId: 1, color: '#FFFFFF', label: 'White', percent: 10 },
        { slotId: 5, color: '#000000', label: 'Black', percent: 90 },
      ],
      gradient: null,
    });
  });

  it('gradient mix', () => {
    const recipe = describeMix(
      mix({ slot_id: 6, components: [2, 3], ratios: [0.5, 0.5], gradient: { start: 0.9, end: 0.1 } }),
      filaments,
      labels,
      slotLabel,
    );

    expect(recipe.parts.map((p) => p.label)).toEqual(['Cyan', 'Magenta']);
    expect(recipe.parts.map((p) => p.percent)).toEqual([null, null]);
    expect(recipe.gradient).toEqual({ start: 90, end: 10 });
  });

  it('missing component', () => {
    const recipe = describeMix(mix({ components: [2, 4], ratios: [0.5, 0.5] }), filaments, labels, slotLabel);

    expect(recipe.parts[1]).toEqual({ slotId: 4, color: null, label: 'Slot 4', percent: 50 });
  });

  it("ratios that don't fit", () => {
    const recipe = describeMix(mix({ ratios: [] }), filaments, labels, slotLabel);

    expect(recipe.parts.map((p) => p.percent)).toEqual([null, null]);
  });

  it('no labels', () => {
    const recipe = describeMix(mix({}), filaments, undefined, slotLabel);

    expect(recipe.parts.map((p) => p.label)).toEqual([getColorName('#FFFFFF'), getColorName('#000000')]);
  });

  it('same label twice', () => {
    const recipe = describeMix(
      mix({ components: [1, 2], ratios: [0.5, 0.5] }),
      [
        { slot_id: 1, color: '#FFFFFF' },
        { slot_id: 2, color: '#fafafa' },
      ],
      ['White', 'White'],
      slotLabel,
    );

    expect(recipe.parts.map((p) => p.label)).toEqual(['White (#FFFFFF)', 'White (#FAFAFA)']);
  });
});

describe('mixSwatch', () => {
  beforeAll(async () => {
    await loadMixRecipes();
  });

  // Bambu Studio's mixing model (#3919), so these are pigment blends, not RGB averages.
  it('blends two colors by the first one\'s share', () => {
    expect(blendHex('#FFFFFF', '#000000', 0.8)).toBe('#A3A7AA');
    expect(blendHex('#0090DA', '#E24585', 0.5)).toBe('#6F517D');
    expect(blendHex('not a color', '#000000', 0.5)).toBeNull();
  });

  it('a gradient runs left to right, the way its recipe reads, between the blends at each end', () => {
    const m = mix({ components: [1, 5], gradient: { start: 0.8, end: 0.2 } });
    const recipe = describeMix(m, filaments, labels, slotLabel);

    expect(mixSwatch(m, recipe)).toBe('linear-gradient(to right, #A3A7AA, #424446)');
  });

  it('a ratio mix is its own color', () => {
    const m = mix({ color: '#373737' });

    expect(mixSwatch(m, describeMix(m, filaments, labels, slotLabel))).toBe('#373737');
  });

  it('a gradient with a part the plate does not list falls back to gray', () => {
    const m = mix({ components: [1, 4], gradient: { start: 0.9, end: 0.1 } });

    expect(mixSwatch(m, describeMix(m, filaments, labels, slotLabel))).toBe(
      'linear-gradient(to right, #FFFFFF, #808080)',
    );
  });
});
