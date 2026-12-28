import type { WLEDSpoolSearchConfig, WLEDSpoolShelfConfig } from '../api/client';

export const MAX_WLED_SPOOL_SHELVES = 4;
export const MAX_LEDS_PER_WLED_SPOOL_SHELF = 300;

export function emptyWledSpoolSearchConfig(): WLEDSpoolSearchConfig {
  return {
    enabled: false,
    location_format: '{shelf} Row {row} Col {col}',
    brightness: 100,
    color: '#00E676',
    pulse: true,
    spool_color: false,
    shelves: [],
  };
}

export function newWledSpoolShelf(): WLEDSpoolShelfConfig {
  return {
    name: '',
    enabled: false,
    url: null,
    segment_id: 0,
    rows: 4,
    cols: 5,
    pixels_per_spool: 2,
  };
}

/** Mirrors the backend rule: {shelf}, {row} and {col} exactly once each. */
export function validWledLocationFormat(format: string): boolean {
  const counts = { shelf: 0, row: 0, col: 0 };
  let i = 0;
  while (i < format.length) {
    const char = format[i];
    if (char === '{') {
      const end = format.indexOf('}', i + 1);
      if (end === -1) return false;
      const name = format.slice(i + 1, end);
      if (name !== 'shelf' && name !== 'row' && name !== 'col') return false;
      counts[name] += 1;
      i = end + 1;
    } else if (char === '}') {
      return false;
    } else {
      i += 1;
    }
  }
  return format.trim().length > 0 && counts.shelf === 1 && counts.row === 1 && counts.col === 1;
}

/** Returns an i18n key for the first validation problem, or null. */
export function validateWledSpoolSearchConfig(config: WLEDSpoolSearchConfig): string | null {
  if (!validWledLocationFormat(config.location_format)) return 'wled.spoolSearch.formatInvalid';
  const names = new Set<string>();
  for (const shelf of config.shelves) {
    const name = shelf.name.trim();
    if (!name) return 'wled.spoolSearch.nameRequired';
    const key = name.toLocaleLowerCase();
    if (names.has(key)) return 'wled.spoolSearch.nameDuplicate';
    names.add(key);
    if (shelf.enabled && !shelf.url?.trim()) return 'wled.spoolSearch.urlRequired';
    if (shelf.rows * shelf.cols * shelf.pixels_per_spool > MAX_LEDS_PER_WLED_SPOOL_SHELF) {
      return 'wled.spoolSearch.tooManyLeds';
    }
  }
  return null;
}
