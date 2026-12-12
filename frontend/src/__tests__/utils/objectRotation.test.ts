import { describe, expect, it } from 'vitest';
import {
  anglesFromViewerQuaternion,
  hasRotation,
  normalizeAngle,
  printerRotationMatrix,
  viewerQuaternion,
} from '../../utils/objectRotation';

describe('objectRotation', () => {
  it('converts combined printer rotations through viewer space without changing their meaning', () => {
    const original = { x: 30, y: -45, z: 60 };
    const roundTrip = anglesFromViewerQuaternion(viewerQuaternion(original));
    expect(roundTrip.x).toBeCloseTo(original.x, 6);
    expect(roundTrip.y).toBeCloseTo(original.y, 6);
    expect(roundTrip.z).toBeCloseTo(original.z, 6);
  });

  it.each([
    { x: 90, y: 0, z: 0 },
    { x: 0, y: 90, z: 0 },
    { x: 0, y: 0, z: 90 },
    { x: -20, y: 35, z: -75 },
  ])('round-trips $x / $y / $z', (rotation) => {
    const actual = anglesFromViewerQuaternion(viewerQuaternion(rotation));
    expect(actual.x).toBeCloseTo(rotation.x, 6);
    expect(actual.y).toBeCloseTo(rotation.y, 6);
    expect(actual.z).toBeCloseTo(rotation.z, 6);
  });

  it('uses printer X then Y then Z order', () => {
    const xyz = printerRotationMatrix({ x: 90, y: 0, z: 90 }).elements;
    const expected = printerRotationMatrix({ x: 0, y: 0, z: 90 })
      .multiply(printerRotationMatrix({ x: 90, y: 0, z: 0 })).elements;
    xyz.forEach((value, index) => expect(value).toBeCloseTo(expected[index], 10));
  });

  it('normalizes quick-turn values and detects meaningful edits', () => {
    expect(normalizeAngle(270)).toBe(-90);
    expect(normalizeAngle(-450)).toBe(-90);
    expect(normalizeAngle(Number.NaN)).toBe(0);
    expect(hasRotation({ x: 0, y: 0, z: 0 })).toBe(false);
    expect(hasRotation({ x: 0, y: 0.01, z: 0 })).toBe(true);
  });
});
