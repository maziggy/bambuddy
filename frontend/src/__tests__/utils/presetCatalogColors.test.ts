import { describe, it, expect } from 'vitest';
import type { ColorCatalogEntry } from '../../api/client';
import { catalogColorsForPreset } from '../../utils/presetCatalogColors';

let nextId = 1;
function entry(manufacturer: string, material: string | null, color_name: string, hex_color = '#101820'): ColorCatalogEntry {
  return { id: nextId++, manufacturer, material, color_name, hex_color, is_default: true };
}

// The catalogue as seeded since #3850: the hand-kept list files Bambu's 95A HF
// colours under "TPU 95A", and Bambu Studio's colours add "TPU 95A HF" beside them.
const catalog = [
  entry('Bambu Lab', 'TPU 95A', 'Black'),
  entry('Bambu Lab', 'TPU 95A', 'White', '#FFFFFF'),
  entry('Bambu Lab', 'TPU 95A HF', 'Black'),
  entry('Bambu Lab', 'TPU 95A HF', 'White', '#FFFFFF'),
  entry('Bambu Lab', 'PLA Silk', 'Gold', '#F4A925'),
  entry('Bambu Lab', 'PLA Silk+', 'Gold', '#F4A925'),
  entry('Bambu Lab', 'PLA Basic', 'Jade White', '#FFFFFF'),
  entry('Polymaker', 'PLA', 'Black', '#000000'),
  entry('Polymaker', 'PETG', 'Black', '#000000'),
];

const names = (entries: ColorCatalogEntry[]) => entries.map(e => `${e.material}/${e.color_name}`);

describe('catalogColorsForPreset', () => {
  it('lists one row per colour when the preset names a catalogue material exactly', () => {
    expect(names(catalogColorsForPreset(catalog, 'Bambu TPU 95A HF', 'Bambu'))).toEqual([
      'TPU 95A HF/Black',
      'TPU 95A HF/White',
    ]);
    expect(names(catalogColorsForPreset(catalog, 'Bambu TPU 95A', 'Bambu'))).toEqual([
      'TPU 95A/Black',
      'TPU 95A/White',
    ]);
    expect(names(catalogColorsForPreset(catalog, 'Bambu PLA Silk+', 'Bambu'))).toEqual(['PLA Silk+/Gold']);
    expect(names(catalogColorsForPreset(catalog, 'Bambu PLA Silk', 'Bambu'))).toEqual(['PLA Silk/Gold']);
  });

  it('ignores case when matching the material exactly', () => {
    expect(names(catalogColorsForPreset(catalog, 'Bambu tpu 95a hf', 'Bambu'))).toEqual([
      'TPU 95A HF/Black',
      'TPU 95A HF/White',
    ]);
  });

  it('falls back to the loose material match when no material matches exactly', () => {
    // "Polymaker PLA Pro" names no catalogue material; "PLA" is the nearest.
    expect(names(catalogColorsForPreset(catalog, 'Polymaker PLA Pro', 'Polymaker'))).toEqual(['PLA/Black']);
  });

  it('only counts an exact match from the preset brand', () => {
    // Polymaker has "PLA" exactly, but the preset is Bambu's, so Bambu's
    // loose matches still apply.
    expect(names(catalogColorsForPreset(catalog, 'Bambu PLA', 'Bambu'))).toEqual([
      'PLA Silk/Gold',
      'PLA Silk+/Gold',
      'PLA Basic/Jade White',
    ]);
  });

  it('keeps a colour saved without a material, with or without an exact match', () => {
    const withUnset = [...catalog, entry('Bambu Lab', null, 'My Teal', '#008080')];
    expect(names(catalogColorsForPreset(withUnset, 'Bambu PLA Silk+', 'Bambu'))).toEqual([
      'PLA Silk+/Gold',
      'null/My Teal',
    ]);
    expect(names(catalogColorsForPreset(withUnset, 'Bambu PLA Pro', 'Bambu'))).toContain('null/My Teal');
  });

  it('matches any manufacturer when the preset has no brand', () => {
    expect(names(catalogColorsForPreset(catalog, 'PETG', ''))).toEqual(['PETG/Black']);
  });
});
