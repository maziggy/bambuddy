/**
 * The flow a nozzle type or a calibration nozzle id names, as Bambu Studio
 * reads the second letter (`_str2_nozzle_flow_type`).
 */

import { describe, it, expect } from 'vitest';

import { flowApplies, flowLabel, flowNozzleIdPrefix, normaliseFlow, volumeTypeFlow } from '../../utils/nozzleFlow';

describe('normaliseFlow', () => {
  it('reads Standard and High Flow from a nozzle id, a type and the bare code', () => {
    expect(normaliseFlow('HS00-0.4')).toBe('HS');
    expect(normaliseFlow('HH01')).toBe('HH');
    expect(normaliseFlow('hh')).toBe('HH');
  });

  it('reads Standard and High Flow by their first two letters alone, as before', () => {
    expect(normaliseFlow('HH0')).toBe('HH');
    expect(normaliseFlow('HSX')).toBe('HS');
  });

  it('reads the TPU and E3D nozzles as flows of their own', () => {
    expect(normaliseFlow('HT01')).toBe('HT');
    expect(normaliseFlow('HU00-0.4')).toBe('HU');
    expect(normaliseFlow('HB01')).toBe('HB');
  });

  it('leaves the letters Studio folds into Standard and High Flow unknown', () => {
    expect(normaliseFlow('HA01')).toBeNull();
    expect(normaliseFlow('HX01')).toBeNull();
    expect(normaliseFlow('HE01')).toBeNull();
  });

  it('reads no flow from a material name, an unknown letter or nothing', () => {
    expect(normaliseFlow('hardened_steel')).toBeNull();
    expect(normaliseFlow('HZ01')).toBeNull();
    expect(normaliseFlow('')).toBeNull();
    expect(normaliseFlow(null)).toBeNull();
  });
});

describe('flow labels and ids', () => {
  it('labels each flow and builds its calibration prefix', () => {
    expect(flowLabel('HT')).toBe('TPU 2.85');
    expect(flowLabel('HU')).toBe('TPU HF');
    expect(flowLabel(null)).toBeNull();
    expect(flowNozzleIdPrefix('HT')).toBe('HT00');
  });
});

describe('flowApplies', () => {
  it('keeps a Standard profile off a TPU 2.85 mm nozzle of the same size', () => {
    expect(flowApplies('HS00-0.4', 'HT01')).toBe(false);
    expect(flowApplies('HT00-0.4', 'HT01')).toBe(true);
  });

  it('still matches when either side names no flow', () => {
    expect(flowApplies('', 'HT01')).toBe(true);
    expect(flowApplies('HS00-0.4', 'hardened_steel')).toBe(true);
  });
});

describe('volumeTypeFlow (#3883)', () => {
  it('reads the flow names a slice writes', () => {
    expect(volumeTypeFlow('High Flow')).toBe('HH');
    expect(volumeTypeFlow(' standard ')).toBe('HS');
    expect(volumeTypeFlow('TPU High Flow')).toBe('HU');
    // The H3C rack's other two hotends, as the rack slicing writes them (#3987).
    expect(volumeTypeFlow('TPU285')).toBe('HT');
    expect(volumeTypeFlow('E3D High Flow')).toBe('HB');
  });

  it('leaves any other name unknown', () => {
    expect(volumeTypeFlow('Hybrid')).toBeNull();
    expect(volumeTypeFlow('')).toBeNull();
    expect(volumeTypeFlow(undefined)).toBeNull();
  });
});
