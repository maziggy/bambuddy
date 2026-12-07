import { describe, expect, it } from 'vitest';
import { applyMotionTiming, motionProgress } from '../../lib/printMotionTiming';

function horizontal(points: number[], acceleration: number, stops?: ReadonlySet<number>) {
  const count = points.length - 1;
  const moves = new Float32Array(count * 6);
  for (let move = 0; move < count; move++) {
    moves[move * 6] = points[move];
    moves[move * 6 + 3] = points[move + 1];
  }
  const seconds = new Float64Array(count + 1);
  const feeds = new Float32Array(count).fill(10);
  const accelerations = new Float32Array(count).fill(acceleration);
  const profiles = applyMotionTiming(moves, feeds, accelerations, seconds, stops);
  return { seconds: Array.from(seconds), profiles };
}

describe('print motion timing', () => {
  it('uses a triangular speed profile when a short move cannot reach the requested feed', () => {
    const { seconds, profiles } = horizontal([0, 5], 10);
    expect(seconds[1]).toBeCloseTo(Math.sqrt(2));
    expect(motionProgress(0, profiles[0])).toBe(0);
    expect(motionProgress(0.25, profiles[0])).toBeCloseTo(0.125);
    expect(motionProgress(0.50, profiles[0])).toBeCloseTo(0.5);
    expect(motionProgress(0.75, profiles[0])).toBeCloseTo(0.875);
    expect(motionProgress(1, profiles[0])).toBe(1);
  });

  it('accelerates, cruises at the requested feed and decelerates on a long move', () => {
    const { seconds, profiles } = horizontal([0, 20], 10);
    expect(seconds).toEqual([0, 3]);
    expect(motionProgress(1 / 3, profiles[0])).toBeCloseTo(0.25);
    expect(motionProgress(2 / 3, profiles[0])).toBeCloseTo(0.75);
  });

  it('preserves momentum through an aligned junction but stops at a reversal or wait', () => {
    expect(horizontal([0, 10, 20], 10).seconds).toEqual([0, 1.5, 3]);
    expect(horizontal([0, 10, 0], 10).seconds).toEqual([0, 2, 4]);
    expect(horizontal([0, 10, 20], 10, new Set([1])).seconds).toEqual([0, 2, 4]);
  });

  it('keeps constant feed timing when the file has no acceleration', () => {
    const { seconds, profiles } = horizontal([0, 10, 20], 0);
    expect(seconds).toEqual([0, 1, 2]);
    expect(Array.from(profiles)).toEqual([0, 0]);
    expect(motionProgress(0.25, profiles[0])).toBe(0.25);
  });
});
