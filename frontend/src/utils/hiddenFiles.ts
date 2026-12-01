// Hidden system files of external folders (#3142). Both settings are JSON
// arrays in a string; limits mirror backend/app/utils/hidden_files.py.
const MAX_PATTERNS = 100;
const MAX_PATTERN_LENGTH = 255;
// Only wildcards with at least one '*' ('*', '?*', '**'): matches every name.
const MATCH_ALL = /^[*?]*\*[*?]*$/;

function parseList(raw: string | undefined): string[] | null {
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string') : null;
  } catch {
    return null;
  }
}

/** The custom patterns of the stored setting; none when empty. */
export function parseHiddenPatterns(raw: string | undefined): string[] {
  return parseList(raw) ?? [];
}

/** The enabled presets of the stored setting; empty means all of them. */
export function parseHiddenPresets(raw: string | undefined, allIds: string[]): string[] {
  const ids = parseList(raw);
  return ids === null ? allIds : allIds.filter((id) => ids.includes(id));
}

/** Stored form of the enabled presets: all of them is '', so a preset added later is on. */
export function serializeHiddenPresets(ids: string[], allIds: string[]): string {
  return allIds.every((id) => ids.includes(id)) ? '' : JSON.stringify(allIds.filter((id) => ids.includes(id)));
}

/** Whether two stored values hold the same list (the server formats the JSON differently). */
export function sameHiddenList(a: string | undefined, b: string | undefined): boolean {
  return JSON.stringify(parseList(a)) === JSON.stringify(parseList(b));
}

export type HiddenPatternsError =
  | { key: 'patternHasSlash' | 'patternMatchesAll' | 'patternTooLong'; pattern: string; max: number }
  | { key: 'tooManyPatterns'; max: number };

/** The textarea as its stored form, or why the backend would refuse it. */
export function serializeHiddenPatterns(text: string): { value: string } | { error: HiddenPatternsError } {
  const patterns = [...new Set(text.split('\n').map((line) => line.trim()).filter(Boolean))];
  for (const pattern of patterns) {
    if (pattern.includes('/')) return { error: { key: 'patternHasSlash', pattern, max: MAX_PATTERN_LENGTH } };
    if (MATCH_ALL.test(pattern)) return { error: { key: 'patternMatchesAll', pattern, max: MAX_PATTERN_LENGTH } };
    // Code points, as the backend counts.
    if ([...pattern].length > MAX_PATTERN_LENGTH) {
      return { error: { key: 'patternTooLong', pattern: `${pattern.slice(0, 40)}…`, max: MAX_PATTERN_LENGTH } };
    }
  }
  if (patterns.length > MAX_PATTERNS) return { error: { key: 'tooManyPatterns', max: MAX_PATTERNS } };
  return { value: patterns.length > 0 ? JSON.stringify(patterns) : '' };
}
