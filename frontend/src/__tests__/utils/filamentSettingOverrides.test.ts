import { describe, it, expect } from 'vitest';
import {
  FILAMENT_SETTINGS,
  designFilamentSettingKeysPayload,
  filamentSettingError,
  filamentSettingOverridesPayload,
  hasFilamentSettingErrors,
  slotFilamentSettings,
} from '../../utils/filamentSettingOverrides';

const spec = (key: string) => FILAMENT_SETTINGS.find((s) => s.key === key)!;

describe('filamentSettingError (#3878)', () => {
  // The backend's ranges (FILAMENT_SETTING_KEYS): a value it would refuse
  // with a 422 is caught on its field instead.
  it.each([
    ['nozzle_temperature', '165', null],
    ['nozzle_temperature', '360', null],
    ['nozzle_temperature', '164', 'outOfRange'],
    ['nozzle_temperature', '361', 'outOfRange'],
    ['nozzle_temperature', '2_20', 'notNumber'],
    ['nozzle_temperature', '260.5', 'notWhole'],
    ['nozzle_temperature', '260.0', null],
    ['filament_flow_ratio', '0', 'outOfRange'],
    ['filament_flow_ratio', '0.01', null],
    ['filament_flow_ratio', '2', null],
    ['filament_flow_ratio', '2.01', 'outOfRange'],
    ['filament_retraction_length', '0', null],
    ['filament_retraction_length', '20', null],
    ['filament_retraction_length', '-1', 'outOfRange'],
    ['filament_max_volumetric_speed', '0', 'outOfRange'],
    ['filament_max_volumetric_speed', '200', null],
    ['filament_max_volumetric_speed', '1e2', null],
    ['filament_max_volumetric_speed', '0x10', 'notNumber'],
    ['filament_max_volumetric_speed', 'Infinity', 'notNumber'],
    ['filament_max_volumetric_speed', 'fast', 'notNumber'],
    ['filament_max_volumetric_speed', '', null],
    ['filament_max_volumetric_speed', '  ', null],
  ])('%s = %j -> %s', (key, raw, expected) => {
    expect(filamentSettingError(spec(key), raw)).toBe(expected);
  });

  it('flags any slot with a bad field', () => {
    expect(hasFilamentSettingErrors([{}, { nozzle_temperature: '260' }])).toBe(false);
    expect(hasFilamentSettingErrors([{}, { filament_flow_ratio: '9' }])).toBe(true);
  });
});

describe('slotFilamentSettings (#3878)', () => {
  const file = { nozzle_temperature: '260', filament_flow_ratio: '0.58' };

  it('takes only the ticked file values', () => {
    expect(slotFilamentSettings(file, ['filament_flow_ratio'], {})).toEqual({ filament_flow_ratio: '0.58' });
    expect(slotFilamentSettings(file, [], {})).toEqual({});
  });

  it('a typed value wins over the file', () => {
    expect(
      slotFilamentSettings(file, ['nozzle_temperature', 'filament_flow_ratio'], { nozzle_temperature: ' 245 ' }),
    ).toEqual({ nozzle_temperature: '245', filament_flow_ratio: '0.58' });
  });

  it('an emptied field falls back to the file value it is ticked for', () => {
    expect(slotFilamentSettings(file, ['nozzle_temperature'], { nozzle_temperature: '' })).toEqual({
      nozzle_temperature: '260',
    });
  });
});

describe('filamentSettingOverridesPayload (#3878)', () => {
  it('is null when no slot sets anything', () => {
    expect(filamentSettingOverridesPayload([])).toBeNull();
    expect(filamentSettingOverridesPayload([{}, {}])).toBeNull();
  });

  it('keeps slot positions and drops the empty tail', () => {
    expect(filamentSettingOverridesPayload([{}, { nozzle_temperature: '260' }, {}])).toEqual([
      {},
      { nozzle_temperature: '260' },
    ]);
  });
});

describe('designFilamentSettingKeysPayload (#3878)', () => {
  it('is null when nothing is ticked, and drops the empty tail', () => {
    expect(designFilamentSettingKeysPayload([[], []])).toBeNull();
    expect(designFilamentSettingKeysPayload([[], ['nozzle_temperature'], []])).toEqual([[], ['nozzle_temperature']]);
  });
});
