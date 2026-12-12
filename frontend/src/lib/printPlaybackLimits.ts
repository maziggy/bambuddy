export const MIB = 1024 * 1024;
export type PrintPlaybackLimit = { mib: number; moves: number };
export const DEFAULT_PLAYBACK_LIMIT: PrintPlaybackLimit = { mib: 24, moves: 1_000_000 };
const LEGACY_LIMITS = {
  extended: { mib: 64, moves: 2_000_000 },
  high: { mib: 96, moves: 3_000_000 },
};

export function getPrintPlaybackLimit(): PrintPlaybackLimit {
  const previous = localStorage.getItem('print-playback-limit');
  const fallback = previous === 'extended' || previous === 'high' ? LEGACY_LIMITS[previous] : DEFAULT_PLAYBACK_LIMIT;
  return {
    mib: readPlaybackLimit(localStorage.getItem('print-playback-limit-mib')) ?? fallback.mib,
    moves: readPlaybackLimit(localStorage.getItem('print-playback-limit-moves')) ?? fallback.moves,
  };
}

export function readPlaybackLimit(value: string | null): number | undefined {
  if (!value?.trim()) return undefined;
  const number = Number(value);
  return Number.isSafeInteger(number) && number >= 0 ? number : undefined;
}

export function savePrintPlaybackLimit(limit: PrintPlaybackLimit) {
  localStorage.setItem('print-playback-limit-mib', String(limit.mib));
  localStorage.setItem('print-playback-limit-moves', String(limit.moves));
}
