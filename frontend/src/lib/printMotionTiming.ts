// The printer's planner and speed overrides are private to the firmware. This
// small junction-deviation estimate keeps adjacent moves continuous while
// allowing the G-code's acceleration limits to slow down short, sharp moves.
const JUNCTION_DEVIATION_MM = 0.04;
const MOVE_STRIDE = 6;

function moveLength(moves: Float32Array, move: number): number {
  const i = move * MOVE_STRIDE;
  return Math.hypot(moves[i + 3] - moves[i], moves[i + 4] - moves[i + 1], moves[i + 5] - moves[i + 2]);
}

/**
 * Fill cumulative motion seconds using the requested feed rates in mm/s and
 * acceleration in mm/s². A zero acceleration means the file never supplied it.
 * The optional stop indices refer to the junction before each move.
 */
export function applyMotionTiming(
  moves: Float32Array,
  feeds: Float32Array,
  accelerations: Float32Array,
  seconds: Float64Array,
  stops?: ReadonlySet<number>,
): Uint32Array {
  const count = seconds.length - 1;
  const profiles = new Uint32Array(count);
  let priorLength = count ? moveLength(moves, 0) : 0;
  seconds[0] = 0;
  seconds[count] = 0;

  // Reuse the cumulative-time array as scratch space for junction speeds.
  for (let move = 1; move < count; move++) {
    const length = moveLength(moves, move);
    const offset = move * MOVE_STRIDE;
    const prior = offset - MOVE_STRIDE;
    const a = accelerations[move] || accelerations[move - 1];
    const priorA = accelerations[move - 1] || a;
    let speed = Math.min(feeds[move - 1], feeds[move]);
    if (stops?.has(move)) {
      speed = 0;
    } else if (a > 0 && priorLength > 0 && length > 0) {
      const dot =
        (moves[prior + 3] - moves[prior]) * (moves[offset + 3] - moves[offset]) +
        (moves[prior + 4] - moves[prior + 1]) * (moves[offset + 4] - moves[offset + 1]) +
        (moves[prior + 5] - moves[prior + 2]) * (moves[offset + 5] - moves[offset + 2]);
      const cosine = Math.max(-1, Math.min(1, dot / (priorLength * length)));
      const halfAngle = Math.sqrt((1 + cosine) / 2);
      if (halfAngle < 1) {
        speed = Math.min(speed, Math.sqrt(Math.min(priorA, a) * JUNCTION_DEVIATION_MM * halfAngle / (1 - halfAngle)));
      }
    }
    seconds[move] = speed;
    priorLength = length;
  }

  // Limit junction speeds to what the preceding or following move can reach.
  for (let move = 0; move < count - 1; move++) {
    const a = accelerations[move];
    if (a > 0) {
      seconds[move + 1] = Math.min(seconds[move + 1], Math.sqrt(seconds[move] ** 2 + 2 * a * moveLength(moves, move)));
    }
  }
  for (let move = count - 1; move > 0; move--) {
    const a = accelerations[move];
    if (a > 0) {
      seconds[move] = Math.min(seconds[move], Math.sqrt(seconds[move + 1] ** 2 + 2 * a * moveLength(moves, move)));
    }
  }

  let elapsed = 0;
  let entry = 0;
  for (let move = 0; move < count; move++) {
    const exit = seconds[move + 1];
    const length = moveLength(moves, move);
    const a = accelerations[move];
    let duration = length / feeds[move];
    if (a > 0 && length > 0) {
      const peak = Math.min(feeds[move], Math.sqrt(a * length + (entry ** 2 + exit ** 2) / 2));
      const up = Math.max(0, peak - entry) / a;
      const down = Math.max(0, peak - exit) / a;
      const cruise = Math.max(0, length - (entry + peak) * up / 2 - (exit + peak) * down / 2) / peak;
      duration = up + cruise + down;
      if (up > 0 || down > 0) {
        const accelFraction = Math.round(up / duration * 255);
        const decelFraction = Math.min(255 - accelFraction, Math.round(down / duration * 255));
        const entryFraction = Math.min(255, Math.round(entry / peak * 255));
        const exitFraction = Math.min(255, Math.round(exit / peak * 255));
        // Four normalized byte values avoid retaining planner arrays during rendering.
        profiles[move] = (accelFraction << 24) | (decelFraction << 16) | (entryFraction << 8) | exitFraction;
      }
    }
    entry = exit;
    elapsed += Math.max(0.00001, duration);
    seconds[move + 1] = elapsed;
  }
  return profiles;
}

/** Integrate a piecewise linear velocity profile into a distance fraction. */
export function motionProgress(fraction: number, profile: number): number {
  if (!profile || fraction <= 0 || fraction >= 1) return fraction;
  const accel = (profile >>> 24) / 255;
  const decel = ((profile >>> 16) & 255) / 255;
  const start = ((profile >>> 8) & 255) / 255;
  const end = (profile & 255) / 255;
  const accelLoss = accel * (1 - start) / 2;
  const area = 1 - accelLoss - decel * (1 - end) / 2;
  if (fraction < accel) return (start * fraction + (1 - start) * fraction ** 2 / (2 * accel)) / area;
  if (fraction > 1 - decel) {
    const remaining = 1 - fraction;
    return 1 - (end * remaining + (1 - end) * remaining ** 2 / (2 * decel)) / area;
  }
  return (fraction - accelLoss) / area;
}
