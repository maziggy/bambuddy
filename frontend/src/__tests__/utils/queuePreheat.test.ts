/** The preheat stage helpers behind the card, the row and the tile (#3839). */

import { describe, it, expect } from 'vitest';
import i18n from '../../i18n';
import type { QueuePreheat } from '../../api/client';
import { formatCountdown, preheatNoteText, preheatProgress, preheatTimedOutText } from '../../utils/queuePreheat';

const t = i18n.t.bind(i18n) as unknown as (key: string, options?: Record<string, unknown>) => string;

const stage: QueuePreheat = {
  queue_item_id: 1,
  job_name: null,
  stage: 'preheat',
  bed_target: 90,
  chamber_target: 45,
  chamber_measured: true,
  started_at: '2026-12-02T12:00:00Z',
  wait_ends_at: null,
  soak_seconds: 300,
  soak_ends_at: null,
  timed_out: false,
  bed_reached: null,
  chamber_reached: null,
};

describe('queue preheat helpers', () => {
  it('formats the countdown', () => {
    expect(formatCountdown(192)).toBe('3:12');
    expect(formatCountdown(5)).toBe('0:05');
    expect(formatCountdown(3725)).toBe('1:02:05');
  });

  it('measures the heating by the chamber where it has a sensor, else the bed', () => {
    expect(preheatProgress(stage, { bed: 90, chamber: 36 }, null)).toBe(80);
    expect(preheatProgress({ ...stage, chamber_measured: false }, { bed: 45, chamber: 36 }, null)).toBe(50);
    expect(preheatProgress({ ...stage, chamber_target: 0 }, { bed: 90 }, null)).toBe(100);
  });

  it('measures the soak by its time', () => {
    expect(preheatProgress({ ...stage, stage: 'soak' }, { bed: 90 }, 75)).toBe(75);
  });

  it('names what fell short when the wait ran out', () => {
    expect(preheatTimedOutText(stage, t)).toBeNull();
    expect(preheatTimedOutText({ ...stage, timed_out: true, chamber_reached: 41.4, bed_reached: 90 }, t)).toBe(
      'Chamber reached 41 of 45 °C, starting anyway',
    );
    expect(
      preheatTimedOutText({ ...stage, timed_out: true, chamber_target: 0, chamber_reached: null, bed_reached: 84.6 }, t),
    ).toBe('Bed reached 85 of 90 °C, starting anyway');
  });

  it('names the bed when the chamber made it and the bed did not', () => {
    expect(preheatTimedOutText({ ...stage, bed_target: 110, timed_out: true, chamber_reached: 45, bed_reached: 104 }, t)).toBe(
      'Bed reached 104 of 110 °C, starting anyway',
    );
    expect(
      preheatNoteText({ kind: 'max_wait', waited_seconds: 900, bed: 104, bed_target: 110, chamber: 44, chamber_target: 45 }, t),
    ).toBe('Preheat stopped waiting after 15 min: bed 104 of 110 °C, sent anyway');
  });

  it('words the note a job keeps', () => {
    expect(preheatNoteText(null, t)).toBeNull();
    expect(
      preheatNoteText({ kind: 'max_wait', waited_seconds: 900, bed: 84.6, bed_target: 90, chamber: null, chamber_target: 0 }, t),
    ).toBe('Preheat stopped waiting after 15 min: bed 85 of 90 °C, sent anyway');
    expect(
      preheatNoteText({ kind: 'max_wait', waited_seconds: 900, bed: 90, bed_target: 90, chamber: 41, chamber_target: 45 }, t),
    ).toBe('Preheat stopped waiting after 15 min: chamber 41 of 45 °C, sent anyway');
  });
});
