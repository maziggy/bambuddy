/**
 * Whether a slice prints gradient mixes with sublayers (#3919): the switch the
 * user set here, else the project's own value (the slicer CLI keeps a process
 * key the project changed), else the picked preset's, else off.
 */

import { describe, expect, it } from 'vitest';
import { effectiveSublayer } from '../../utils/mixedSublayer';

const fileSays = (value: unknown) => [
  { key: 'enable_mixed_color_sublayer', value, printer_coupled: false, preset_defining: false },
];

describe('effectiveSublayer', () => {
  it('the switch set here wins', () => {
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '1' }, fileSays('0'), { enable_mixed_color_sublayer: '0' })).toBe(true);
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '0' }, fileSays('1'), { enable_mixed_color_sublayer: '1' })).toBe(false);
  });

  it('then the project, ticked or not', () => {
    expect(effectiveSublayer({}, fileSays('1'), { enable_mixed_color_sublayer: '0' })).toBe(true);
    expect(effectiveSublayer({}, fileSays('0'), { enable_mixed_color_sublayer: '1' })).toBe(false);
  });

  it('then the preset', () => {
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: '1' })).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: true })).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: 1 })).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: '0' })).toBe(false);
  });

  it('else off', () => {
    expect(effectiveSublayer({}, [], {})).toBe(false);
    expect(effectiveSublayer({}, [], undefined)).toBe(false);
  });

  it('an emptied field is not a value', () => {
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '' }, [], { enable_mixed_color_sublayer: '1' })).toBe(true);
  });
});
