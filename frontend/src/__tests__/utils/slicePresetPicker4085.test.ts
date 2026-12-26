/**
 * A file prepared for another printer keeps its process quality (#4085).
 *
 * The 3MF names "0.16mm High Quality @BBL X1C", which does not fit an H3C;
 * the dialog then took the preset nearest 0.20 mm, "0.20mm Standard @BBL H3C",
 * although the H3C's own 0.16mm High Quality was there.
 */
import { describe, expect, it } from 'vitest';

import type { UnifiedPreset, UnifiedPresetsBySlot, UnifiedPresetsResponse } from '../../api/client';
import { pickProcessDefault } from '../../utils/slicePresetPicker';
import { buildCompatibilityIndex } from '../../utils/slicerPrinterMatch';

const index = buildCompatibilityIndex({
  'Bambu Lab X1 Carbon': 'X1C',
  'Bambu Lab H3C': 'H3C',
});

const X1C = 'Bambu Lab X1 Carbon 0.4 nozzle';
const H3C = 'Bambu Lab H3C 0.4 nozzle';

function empty(): UnifiedPresetsBySlot {
  return { printer: [], process: [], filament: [] };
}

function processes(entries: Array<[string, string]>, tier: 'standard' | 'local' = 'standard'): UnifiedPresetsResponse {
  const list = entries.map(([name, printer]) => ({
    id: name,
    name,
    source: tier,
    compatible_printers: [printer],
  })) as UnifiedPreset[];
  return {
    orca_cloud: empty(),
    cloud: empty(),
    local: empty(),
    standard: empty(),
    cloud_status: 'ok',
    orca_cloud_status: 'ok',
    [tier]: { ...empty(), process: list },
  };
}

const BUNDLE: Array<[string, string]> = [
  ['0.08mm Extra Fine @BBL H3C', H3C],
  ['0.12mm Fine @BBL H3C', H3C],
  ['0.16mm High Quality @BBL H3C', H3C],
  ['0.16mm Optimal @BBL H3C', H3C],
  ['0.20mm Standard @BBL H3C', H3C],
  ['0.24mm Draft @BBL H3C', H3C],
  ['0.16mm High Quality @BBL X1C', X1C],
  ['0.20mm Standard @BBL X1C', X1C],
];

describe('pickProcessDefault for a file prepared for another printer (#4085)', () => {
  it('the report: the same process for the selected printer', () => {
    const pick = pickProcessDefault(processes(BUNDLE), H3C, index, '0.16mm High Quality @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm High Quality @BBL H3C' });
  });

  it('the name decides between presets of the same layer height', () => {
    // "Optimal" sorts after "High Quality", so the height alone took the wrong one.
    const pick = pickProcessDefault(processes(BUNDLE), H3C, index, '0.16mm Optimal @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm Optimal @BBL H3C' });
  });

  it('a process named for a nozzle size matches its name for this printer', () => {
    const presets = processes([
      ['0.20mm Standard @BBL H3C', H3C],
      ['0.20mm Strength @BBL H3C', H3C],
    ]);
    const pick = pickProcessDefault(presets, H3C, index, '0.20mm Strength @BBL X1C 0.6 nozzle');
    expect(pick).toEqual({ source: 'standard', id: '0.20mm Strength @BBL H3C' });
  });

  it('without the same name, the preset nearest the file layer height', () => {
    const presets = processes([
      ['0.12mm Fine @BBL H3C', H3C],
      ['0.16mm Optimal @BBL H3C', H3C],
      ['0.20mm Standard @BBL H3C', H3C],
    ]);
    const pick = pickProcessDefault(presets, H3C, index, '0.16mm High Quality @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm Optimal @BBL H3C' });
  });

  it('a file process that fits the printer is kept', () => {
    const pick = pickProcessDefault(processes(BUNDLE), X1C, index, '0.16mm High Quality @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm High Quality @BBL X1C' });
  });

  it('a file without a process still gets the preset nearest 0.20 mm', () => {
    expect(pickProcessDefault(processes(BUNDLE), H3C, index, null)).toEqual({
      source: 'standard',
      id: '0.20mm Standard @BBL H3C',
    });
  });

  it('a process the bundle does not list is matched by its name too', () => {
    // A user preset in the file: no exact entry, its base name is still there.
    const presets = processes(BUNDLE.filter(([name]) => !name.endsWith('X1C')));
    const pick = pickProcessDefault(presets, H3C, index, '0.16mm High Quality @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm High Quality @BBL H3C' });
  });

  it('a compatible preset of the same name is never traded for an unknown one', () => {
    const presets = processes(BUNDLE);
    presets.local.process = [
      { id: 'mine', name: '0.16mm High Quality @Mine', source: 'local' } as UnifiedPreset,
    ];
    const pick = pickProcessDefault(presets, H3C, index, '0.16mm High Quality @BBL X1C');
    expect(pick).toEqual({ source: 'standard', id: '0.16mm High Quality @BBL H3C' });
  });
});
