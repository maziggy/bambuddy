/**
 * A mix's color, computed the way Bambu Studio v02.09.02.62 does (#3919).
 *
 * Every expected value was produced by Studio's own code (blend_color_multi
 * and lookup_measured_blend_color, compiled against its recipe table), with
 * weights scaled to ratio * 10000 as its mixed-filament dialog does.
 */

import { beforeAll, describe, expect, it } from 'vitest';
import { loadMixRecipes, mixColor } from '../../utils/filamentMixer';

describe('mixColor', () => {
  beforeAll(async () => {
    await loadMixRecipes();
  });

  it.each([
    // A measured blend from Studio's recipe table.
    [['#0086D6', '#EC008C'], [0.2, 0.8], '#965E9E'],
    // Between two measured ratios, interpolated in Lab; past the last one, extrapolated.
    [['#0086D6', '#EC008C'], [0.14, 0.86], '#985D9D'],
    // Three measured components, inverse-distance weighted.
    [['#0086D6', '#EC008C', '#F4EE2A'], [0.25, 0.25, 0.5], '#86865C'],
    // The yacht's mixes, matching the colors Studio saved in the file.
    [['#0090DA', '#E24585'], [0.5, 0.5], '#6F517D'],
    [['#E24585', '#FCE300'], [0.5, 0.5], '#D26251'],
    [['#FCE300', '#0090DA'], [0.5, 0.5], '#519E57'],
    [['#FFFFFF', '#000000'], [0.1, 0.9], '#373737'],
    // Edited ratios, and pairs the table does not have: the polynomial model.
    [['#0090DA', '#E24585'], [0.4, 0.6], '#7B4D77'],
    [['#FF8000', '#00A0FF'], [0.3, 0.7], '#38A873'],
    [['#0090DA', '#E24585', '#FCE300'], [0.3333, 0.3333, 0.3334], '#7E5E5E'],
  ])('%j at %j is %s', (colors, weights, expected) => {
    expect(mixColor(colors, weights)).toBe(expected);
  });

  it('is one color for one component and black for none', () => {
    expect(mixColor(['#12abef'], [1])).toBe('#12ABEF');
    expect(mixColor([], [])).toBe('#000000');
  });

  it('looks a component with no weight up with the others, as Studio does', () => {
    expect(mixColor(['#0090DA', '#E24585', '#FCE300'], [0.5, 0.5, 0])).toBe('#7F5562');
  });
});
