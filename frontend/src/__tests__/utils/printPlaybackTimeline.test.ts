import { describe, expect, it } from 'vitest';
import { createPrintPlaybackTimeline, type LivePrintPlayback } from '../../lib/printPlaybackTimeline';

const path = {
  seconds: Float64Array.of(0, 5, 10, 20, 30, 40),
  layers: Uint32Array.of(0, 2, 4, 5),
};

const markedPath = {
  ...path,
  progress: [
    { percent: 20, move: 1 },
    { percent: 30, move: 2 },
    { percent: 40, move: 3 },
    { percent: 70, move: 4 },
  ],
};

function reading(layer: number, receivedAt: number, state: LivePrintPlayback['state'] = 'running'): LivePrintPlayback {
  return { layer, receivedAt, state, total: 3, remainingMinutes: null };
}

describe('print playback timeline', () => {
  it('reveals only the reported layer and snaps to the next confirmed boundary', () => {
    const timeline = createPrintPlaybackTimeline(path);
    const first = reading(1, 1_000);
    expect(timeline.live(first, 0.1, 1_000)).toMatchObject({ position: 0, layer: 1, animate: true });
    expect(timeline.live(first, 15, 16_000)).toMatchObject({ position: 9.95, layer: 1, animate: false });
    expect(timeline.live(reading(2, 18_000), 0.1, 18_000)).toMatchObject({ position: 10, layer: 2, animate: true });
  });

  it('holds its position on pause, stale telemetry and out-of-order readings', () => {
    const timeline = createPrintPlaybackTimeline(path);
    const first = reading(1, 1_000);
    timeline.live(first, 0, 1_000);
    expect(timeline.live(first, 2, 3_000).position).toBe(2);
    expect(timeline.live(reading(1, 3_000, 'paused'), 3, 6_000)).toMatchObject({ position: 2, animate: false });
    expect(timeline.live(first, 1, 6_000)).toMatchObject({ position: 2, animate: false });
    expect(timeline.live(reading(1, 5_000), 5, 50_000)).toMatchObject({ position: 2, animate: false });
    expect(timeline.live(reading(1, 50_000), 1, 51_000)).toMatchObject({ position: 3, animate: true });
  });

  it('learns from the interval between consecutive observed layers, excluding pauses', () => {
    const timeline = createPrintPlaybackTimeline(path);
    timeline.live(reading(0, 1_000, 'waiting'), 0, 1_000);
    timeline.live(reading(1, 2_000), 0, 2_000);
    timeline.live(reading(1, 7_000, 'paused'), 0, 7_000);
    timeline.live(reading(1, 17_000), 0, 17_000);
    const next = reading(2, 32_000);
    expect(timeline.live(next, 0, 32_000).position).toBe(10);
    expect(timeline.live(next, 3, 35_000).position).toBeCloseTo(12);
  });

  it('waits for matching layer metadata and keeps a terminal result', () => {
    const timeline = createPrintPlaybackTimeline(path);
    expect(timeline.live({ ...reading(1, 1_000), total: 5 }, 1, 2_000)).toMatchObject({ position: 0, animate: false });
    expect(timeline.live(reading(3, 3_000), 0, 3_000)).toMatchObject({ position: 30, layer: 3 });
    expect(timeline.live(reading(3, 5_000, 'finished'), 0, 5_000)).toMatchObject({ position: 40, animate: false });
    expect(timeline.live(reading(1, 6_000), 4, 10_000)).toMatchObject({ position: 40, animate: false });
  });

  it('continues past the next percentage checkpoint while the layer stays confirmed', () => {
    const timeline = createPrintPlaybackTimeline(markedPath);
    const current = { ...reading(2, 1_000), progress: 40 };
    expect(timeline.live(current, 0, 1_000)).toMatchObject({ position: 20, layer: 2, animate: true });
    expect(timeline.live(current, 15, 16_000)).toMatchObject({ position: 29.95, layer: 2, animate: false });

    const earlier = { ...reading(2, 1_000), progress: 30 };
    const second = createPrintPlaybackTimeline(markedPath);
    second.live(earlier, 0, 1_000);
    expect(second.live(earlier, 15, 16_000)).toMatchObject({ position: 25, layer: 2, animate: true });
    expect(second.live({ ...earlier, receivedAt: 16_000, progress: 101 }, 1, 17_000).position).toBe(26);
    expect(second.live(earlier, 15, 16_000)).toMatchObject({ position: 26, layer: 2, animate: false });
  });

  it('starts a new reported layer at the checkpoint already reached in that layer', () => {
    const timeline = createPrintPlaybackTimeline(markedPath);
    timeline.live({ ...reading(1, 1_000), progress: 20 }, 0, 1_000);
    expect(timeline.live({ ...reading(2, 4_000), progress: 40 }, 0, 4_000))
      .toMatchObject({ position: 20, layer: 2, animate: true });
  });

  it('catches up to a confirmed checkpoint when printing resumes and ignores regressions', () => {
    const timeline = createPrintPlaybackTimeline(markedPath);
    timeline.live({ ...reading(2, 1_000), progress: 30 }, 0, 1_000);
    const paused = { ...reading(2, 2_000, 'paused'), progress: 40 };
    expect(timeline.live(paused, 1, 3_000)).toMatchObject({ position: 10, animate: false });

    const running = { ...reading(2, 3_000), progress: 40 };
    const resumed = timeline.live(running, 0.1, 3_100);
    expect(resumed.position).toBeCloseTo(20.1);
    expect(timeline.live({ ...running, receivedAt: 2_000 }, 10, 3_100).position).toBe(resumed.position);
    expect(timeline.live({ ...reading(2, 4_000), progress: 30 }, 2, 6_000).position).toBeGreaterThan(20);
  });

  it('falls back to the layer when a newer percentage has no checkpoint inside that layer', () => {
    const timeline = createPrintPlaybackTimeline(markedPath);
    expect(timeline.live({ ...reading(2, 1_000), progress: 20 }, 0, 1_000).position).toBe(10);
    timeline.live({ ...reading(2, 2_000), progress: 30 }, 0, 2_000);
    expect(timeline.live({ ...reading(2, 3_000), progress: 70 }, 15, 18_000)).toMatchObject({ position: 25, layer: 2 });
  });

  it('uses the print speed as a prior and normalizes layer timing across speed changes', () => {
    const timeline = createPrintPlaybackTimeline(path);
    timeline.live(reading(0, 1_000, 'waiting'), 0, 1_000);
    const silent = { ...reading(1, 2_000), speedLevel: 1 };
    timeline.live(silent, 0, 2_000);
    expect(timeline.live(silent, 4, 6_000).position).toBe(2);

    const sport = { ...reading(2, 22_000), speedLevel: 3 };
    expect(timeline.live(sport, 0, 22_000).position).toBe(10);
    expect(timeline.live(sport, 2, 24_000).position).toBeCloseTo(12.48);
  });

  it('uses G-code seconds for archive playback, allowing paused and end seeks', () => {
    const timeline = createPrintPlaybackTimeline(path);
    expect(timeline.replay({ playing: true, speed: 5 }, 1)).toMatchObject({ position: 5, animate: true });
    timeline.seek(0.5);
    expect(timeline.replay({ playing: false, speed: 5 }, 2)).toMatchObject({ position: 20, animate: false });
    timeline.seek(Number.NaN);
    expect(timeline.replay({ playing: true, speed: 10 }, 1).position).toBe(30);
    timeline.seek(2);
    expect(timeline.replay({ playing: true, speed: 1 }, 0)).toEqual({ position: 40, layer: 0, animate: false, completed: true });
    timeline.seek(-0.2);
    expect(timeline.replay({ playing: true, speed: 1 }, 0).position).toBe(0);
  });
});
