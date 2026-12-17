// Shared shape + class mapping for the AI failure-detection surfaces
// (the printer card badge and the detail modal), so the two cannot disagree
// about what a given backend class means.

import type { LiveviewCamera } from '../api/client';

export type AiDetectionClass = 'failure' | 'warning' | 'safe' | 'error' | 'unknown' | 'idle';

export const OCTOEVERYWHERE_USAGE_LIMIT = 'OE_FREE_USAGE_LIMIT_REACHED';

// Detection waits while the other camera of a two-camera printer is live
// (#3870). Sent to every viewer: the frontend words it, not the backend.
export const CAMERA_NOT_LIVE = 'camera_not_live';

interface AiDetectionState {
  class: string;
  frame_count: number;
  // Why the most recent poll produced no verdict. null when the last poll
  // succeeded, and also when the viewer lacks settings:read — the backend
  // withholds the reason (it can name configured URLs) but still sends the
  // 'error' class, because "your print is not being watched" is not
  // configuration.
  error?: string | null;
  error_code?: string | null;
}

// Provider measurements have different scales: Obico returns a failure score,
// while OctoEverywhere returns print quality from 1 (worst) to 10 (best).
export type AiDetection = AiDetectionState & ({ score: number } | { print_quality: number | null });

/**
 * Canonical display class for a printer's detection state.
 *
 * `undefined` means the printer has no monitored print right now -> 'idle'.
 *
 * Anything unrecognised falls back to 'unknown', deliberately NOT to 'safe'.
 * Collapsing every non-failure/warning class into a green "Safe" badge is
 * exactly what made a printer whose detection had never once succeeded look
 * identical to a healthy one (#2952).
 */
export function aiDetectionClass(detection?: AiDetection): AiDetectionClass {
  if (!detection) return 'idle';
  switch (detection.class) {
    case 'failure':
    case 'warning':
    case 'safe':
    case 'error':
      return detection.class;
    default:
      return 'unknown';
  }
}

/** True when the class represents an actual verdict, so score/frames mean something. */
export function hasVerdict(cls: AiDetectionClass): boolean {
  return cls === 'failure' || cls === 'warning' || cls === 'safe';
}

/** True while detection is paused because the printer's other camera is live (#3870). */
export function isPausedForCamera(detection?: AiDetection): boolean {
  return aiDetectionClass(detection) === 'error' && detection?.error_code === CAMERA_NOT_LIVE;
}

/**
 * The key under printers.aiDetection for the state's label. A pause for the
 * camera is a choice the user made, not a fault: "Paused", not "Not checking".
 */
export function aiDetectionLabel(detection?: AiDetection): AiDetectionClass | 'paused' {
  return isPausedForCamera(detection) ? 'paused' : aiDetectionClass(detection);
}

/** The camera detection reads on a printer (null = chamber), and the other one. */
export function detectionCameras(detectionCamera?: LiveviewCamera | null): { wanted: LiveviewCamera; other: LiveviewCamera } {
  const wanted = detectionCamera ?? 'chamber';
  return { wanted, other: wanted === 'chamber' ? 'birdseye' : 'chamber' };
}
