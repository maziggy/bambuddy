import { useEffect, useState } from 'react';
import type { PreheatNote, QueuePreheat } from '../api/client';
import { parseUTCDate } from './date';

type Translate = (key: string, options?: Record<string, unknown>) => string;

// A queue job heating its printer before it is sent (#3839): the printer card,
// the queue row and the Cam Wall all read the stage from the printer status.

/** Seconds of heat soak left, ticking each second; null outside the soak. */
export function useSoakSecondsLeft(
  preheat: Pick<QueuePreheat, 'stage' | 'soak_ends_at'> | null | undefined,
): number | null {
  const endsAt = preheat?.stage === 'soak' && preheat.soak_ends_at ? parseUTCDate(preheat.soak_ends_at)?.getTime() ?? null : null;
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (endsAt == null) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [endsAt]);
  if (endsAt == null) return null;
  return Math.max(0, Math.round((endsAt - now) / 1000));
}

/** 3:12 / 1:02:05 */
export function formatCountdown(seconds: number): string {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

export function preheatStageLabel(preheat: QueuePreheat, t: Translate): string {
  return preheat.stage === 'soak' ? t('printers.status.heatSoak') : t('printers.status.preheating');
}

/**
 * How far the stage has come, 0-100: the soak by its time, the heating by the
 * temperature it waits for (the chamber where it has a sensor, else the bed).
 */
export function preheatProgress(
  preheat: QueuePreheat,
  temperatures: { bed?: number; chamber?: number } | null | undefined,
  soakLeft: number | null,
): number {
  if (preheat.stage === 'soak') {
    if (soakLeft == null || preheat.soak_seconds <= 0) return 100;
    return Math.min(100, Math.max(0, 100 * (1 - soakLeft / preheat.soak_seconds)));
  }
  const byChamber = preheat.chamber_measured && preheat.chamber_target > 0;
  const now = byChamber ? temperatures?.chamber : temperatures?.bed;
  const target = byChamber ? preheat.chamber_target : preheat.bed_target;
  if (now == null || target <= 0) return 0;
  return Math.min(100, Math.max(0, (100 * now) / target));
}

// What fell short when the wait ran out: the scheduler's tolerance is 2 °C.
const TOLERANCE_C = 2;

/** The chamber, when it was measured and missed its target; otherwise the bed. */
function chamberFellShort(chamber: number | null | undefined, chamberTarget: number): chamber is number {
  return chamber != null && chamberTarget > 0 && chamber < chamberTarget - TOLERANCE_C;
}

/** "Chamber reached 41 of 45 °C, starting anyway" once the wait ran out. */
export function preheatTimedOutText(preheat: QueuePreheat, t: Translate): string | null {
  if (!preheat.timed_out) return null;
  if (chamberFellShort(preheat.chamber_reached, preheat.chamber_target)) {
    return t('printers.queuePreheat.timedOut', {
      reached: Math.round(preheat.chamber_reached),
      target: preheat.chamber_target,
    });
  }
  return t('printers.queuePreheat.timedOutBed', {
    reached: Math.round(preheat.bed_reached ?? 0),
    target: preheat.bed_target,
  });
}

/** The note a job keeps when its preheat ran out of time. */
export function preheatNoteText(note: PreheatNote | null | undefined, t: Translate): string | null {
  if (!note || note.kind !== 'max_wait') return null;
  const minutes = Math.round(note.waited_seconds / 60);
  if (chamberFellShort(note.chamber, note.chamber_target)) {
    return t('queue.preheat.noteMaxWait', { minutes, reached: Math.round(note.chamber), target: note.chamber_target });
  }
  return t('queue.preheat.noteMaxWaitBed', { minutes, reached: Math.round(note.bed), target: note.bed_target });
}

/** The time now, ticking every ``ms`` while ``active`` (a preheating row's ETA). */
export function useTickingNow(active: boolean, ms: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(id);
  }, [active, ms]);
  return now;
}
