export const MIB = 1024 * 1024;
export const PRINT_PLAYBACK_LIMITS = [
  { id: 'standard', mib: 24, moves: 1_000_000 },
  { id: 'extended', mib: 64, moves: 2_000_000 },
  { id: 'high', mib: 96, moves: 3_000_000 },
] as const;

const STORAGE_KEY = 'print-playback-limit';
type PrintPlaybackLimit = (typeof PRINT_PLAYBACK_LIMITS)[number];

export function getPrintPlaybackLimit(id = localStorage.getItem(STORAGE_KEY)): PrintPlaybackLimit {
  return PRINT_PLAYBACK_LIMITS.find((limit) => limit.id === id) ?? PRINT_PLAYBACK_LIMITS[0];
}

export function savePrintPlaybackLimit(limit: PrintPlaybackLimit) {
  localStorage.setItem(STORAGE_KEY, limit.id);
}
