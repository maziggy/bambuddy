/**
 * Whether a slice prints gradient mixes with sublayers (#3919): the switch the
 * user set here, else the project's own value when it is taken (ticked), else
 * the picked preset's, else off. The Slice dialog makes an unticked project
 * value explicit, since the slicer CLI would otherwise keep it.
 */

import { describe, expect, it } from 'vitest';
import { effectiveSublayer, sublayerOverride } from '../../utils/mixedSublayer';

const TAKEN = new Set(['enable_mixed_color_sublayer']);
const NONE = new Set<string>();

const fileSays = (value: unknown) => [
  { key: 'enable_mixed_color_sublayer', value, printer_coupled: false, preset_defining: false },
];

describe('effectiveSublayer', () => {
  it('the switch set here wins', () => {
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '1' }, fileSays('0'), { enable_mixed_color_sublayer: '0' }, TAKEN)).toBe(true);
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '0' }, fileSays('1'), { enable_mixed_color_sublayer: '1' }, TAKEN)).toBe(false);
  });

  it('then the project, when its value is taken', () => {
    expect(effectiveSublayer({}, fileSays('1'), { enable_mixed_color_sublayer: '0' }, TAKEN)).toBe(true);
    expect(effectiveSublayer({}, fileSays('0'), { enable_mixed_color_sublayer: '1' }, TAKEN)).toBe(false);
    expect(effectiveSublayer({}, fileSays('1'), { enable_mixed_color_sublayer: '0' }, NONE)).toBe(false);
  });

  it('then the preset', () => {
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: '1' }, NONE)).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: true }, NONE)).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: 1 }, NONE)).toBe(true);
    expect(effectiveSublayer({}, [], { enable_mixed_color_sublayer: '0' }, NONE)).toBe(false);
  });

  it('else off', () => {
    expect(effectiveSublayer({}, [], {}, NONE)).toBe(false);
    expect(effectiveSublayer({}, [], undefined, NONE)).toBe(false);
  });

  it('an emptied field is not a value', () => {
    expect(effectiveSublayer({ enable_mixed_color_sublayer: '' }, [], { enable_mixed_color_sublayer: '1' }, NONE)).toBe(true);
  });
});

describe('sublayerOverride', () => {
  it("sends the preset's value for an unticked project value", () => {
    expect(sublayerOverride({}, fileSays('1'), { enable_mixed_color_sublayer: '0' }, NONE)).toBe('0');
    expect(sublayerOverride({}, fileSays('0'), { enable_mixed_color_sublayer: '1' }, NONE)).toBe('1');
  });

  it('sends nothing when the value is taken, typed, or not in the project', () => {
    expect(sublayerOverride({}, fileSays('1'), {}, TAKEN)).toBeNull();
    expect(sublayerOverride({ enable_mixed_color_sublayer: '1' }, fileSays('1'), {}, NONE)).toBeNull();
    expect(sublayerOverride({}, [], { enable_mixed_color_sublayer: '0' }, NONE)).toBeNull();
  });
});
