import { liveLayerBounds, type PrintPlayback } from './printPlayback';

export interface LivePrintPlayback {
  state: 'running' | 'paused' | 'waiting' | 'finished' | 'ended';
  layer: number;
  total: number;
  remainingMinutes: number | null;
  progress?: number | null;
  speedLevel?: number;
  receivedAt: number;
}

export const LIVE_TELEMETRY_TIMEOUT_MS = 45_000;

export function isLiveTelemetryFresh({ receivedAt }: LivePrintPlayback, now: number): boolean {
  return receivedAt > 0 && now >= receivedAt && now - receivedAt < LIVE_TELEMETRY_TIMEOUT_MS;
}

interface PlaybackFrame {
  position: number;
  layer: number;
  animate: boolean;
  completed: boolean;
}

type TimedToolpath = Pick<PrintPlayback, 'seconds' | 'layers'> & {
  progress?: readonly { percent: number; move: number }[];
};

const SPEED_MULTIPLIERS: Readonly<Partial<Record<number, number>>> = { 1: 0.5, 2: 1, 3: 1.24, 4: 1.66 };

export function createPrintPlaybackTimeline(path: TimedToolpath) {
  const end = path.seconds[path.seconds.length - 1];
  const checkpoints = new Map<number, readonly [number, number]>();
  path.progress?.forEach(({ percent, move }, index, markers) => {
    const next = markers[index + 1];
    checkpoints.set(percent, [path.seconds[move], next ? path.seconds[next.move] : end]);
  });
  let position = 0;
  let layer = 0;
  let lastReading: LivePrintPlayback | undefined;
  let terminal = false;
  let observedLayerStart = false;
  let observedStandardSeconds = 0;
  let previousLayerRate: number | undefined;
  let confirmedPercent = -1;
  let progressStart = 0;
  let progressEnd = end;

  function live(telemetry: LivePrintPlayback, elapsed: number, now: number): PlaybackFrame {
    let animate = false;
    if (terminal || !isLiveTelemetryFresh(telemetry, now) || (lastReading && telemetry.receivedAt < lastReading.receivedAt)) {
      return { position, layer, animate, completed: false };
    }

    const previous = lastReading;
    lastReading = telemetry;
    if (telemetry.state === 'finished' || telemetry.state === 'ended') {
      terminal = true;
      if (telemetry.state === 'finished') position = end;
      return { position, layer, animate, completed: false };
    }

    const range = liveLayerBounds(path, telemetry.layer, telemetry.total);
    if (!range || telemetry.layer < layer) return { position, layer, animate, completed: false };

    if (previous?.layer === layer && observedLayerStart) {
      if (!isLiveTelemetryFresh(previous, telemetry.receivedAt)) observedLayerStart = false;
      else if (previous.state === 'running') {
        const previousSpeed = SPEED_MULTIPLIERS[previous.speedLevel ?? 2] ?? 1;
        observedStandardSeconds += (telemetry.receivedAt - previous.receivedAt) / 1000 * previousSpeed;
      }
    }

    const [start, finish] = range;
    const firstLayerReading = layer === 0;
    const enteredLayer = telemetry.layer > layer;
    if (enteredLayer) {
      if (telemetry.layer === layer + 1 && observedLayerStart && observedStandardSeconds >= 1) {
        const nominalDuration = start - path.seconds[path.layers[layer - 1]];
        const sample = nominalDuration / observedStandardSeconds;
        if (sample >= 0.1 && sample <= 3) {
          previousLayerRate = previousLayerRate == null ? sample : (previousLayerRate + sample) / 2;
        }
      }
      observedLayerStart = previous?.layer === telemetry.layer - 1 && isLiveTelemetryFresh(previous, telemetry.receivedAt);
      observedStandardSeconds = 0;
      position = start;
      layer = telemetry.layer;
      progressStart = start;
      progressEnd = finish;
    }

    const percent = telemetry.progress;
    if (previous !== telemetry && percent != null && Number.isInteger(percent) &&
        percent >= Math.max(0, confirmedPercent) && percent <= 100) {
      // An advancing percentage without a matching checkpoint must not lock
      // playback in a previous interval. Keep the confirmed layer as the bound.
      if (percent > confirmedPercent) progressEnd = finish;
      const checkpoint = checkpoints.get(percent);
      if (checkpoint) {
        const lower = Math.max(start, checkpoint[0]);
        const upper = Math.min(finish, checkpoint[1]);
        if (lower < upper) {
          confirmedPercent = percent;
          progressStart = lower;
          progressEnd = upper;
          if (firstLayerReading) position = lower;
        }
      }
    }

    // Keep the head just before the next unconfirmed layer or percentage.
    const limit = progressEnd - Math.min(0.05, (progressEnd - progressStart) * 0.02);
    if (telemetry.state === 'running' && position < limit) {
      const remainingSeconds = (telemetry.remainingMinutes ?? 0) * 60;
      const configuredSpeed = SPEED_MULTIPLIERS[telemetry.speedLevel ?? 0];
      const etaRate = remainingSeconds > 0
        ? Math.min(2, Math.max(0.15, (end - position) / remainingSeconds))
        : configuredSpeed ?? 1;
      const calibratedRate = previousLayerRate == null ? configuredSpeed : previousLayerRate * (configuredSpeed ?? 1);
      const calibrationWeight = previousLayerRate == null ? 1 / 3 : 2 / 3;
      const rate = calibratedRate == null ? etaRate : etaRate + (calibratedRate - etaRate) * calibrationWeight;
      if (!enteredLayer) {
        const catchUp = position < progressStart ? (progressStart - position) * (1 - Math.exp(-elapsed / 0.6)) : 0;
        position = Math.min(limit, position + elapsed * rate + catchUp);
      }
      animate = position < limit;
    }
    return { position, layer, animate, completed: false };
  }

  function replay({ playing, speed }: { playing: boolean; speed: number }, elapsed: number): PlaybackFrame {
    if (playing) position = Math.min(end, position + elapsed * speed);
    return { position, layer: 0, animate: playing && position < end, completed: playing && position === end };
  }

  return {
    end,
    live,
    replay,
    seek(fraction: number) {
      if (Number.isFinite(fraction)) position = end * Math.max(0, Math.min(1, fraction));
    },
  };
}
