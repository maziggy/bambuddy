// Hidden system files of external folders (#3142). Both settings are JSON
// arrays in a string; limits mirror backend/app/utils/hidden_files.py.
const MAX_PATTERNS = 100;
const MAX_PATTERN_LENGTH = 255;
// A pattern that hides two or more of these ordinary names would hide most of
// a library ('*', '*.*', '[!.]*'). Same names as ORDINARY_SAMPLE_NAMES in the
// backend, tried with the same matcher.
export const ORDINARY_SAMPLE_NAMES = ['model.3mf', 'part.stl', 'Folder'];

function escapeRegex(text: string): string {
  return text.replace(/[\\^$.*+?()[\]{}|/-]/g, '\\$&');
}

// The character class of a glob, from Python's fnmatch.translate: empty
// ranges such as z-a are dropped, and an empty class never matches.
function translateClass(pattern: string, start: number, end: number): string {
  let i = start;
  const chunks: string[] = [];
  let k = pattern[i] === '!' ? i + 2 : i + 1;
  for (;;) {
    k = pattern.indexOf('-', k);
    if (k < 0 || k >= end) break;
    chunks.push(pattern.slice(i, k));
    i = k + 1;
    k = k + 3;
  }
  const chunk = pattern.slice(i, end);
  if (chunk) chunks.push(chunk);
  else chunks[chunks.length - 1] += '-';
  for (let c = chunks.length - 1; c > 0; c--) {
    if (chunks[c - 1].slice(-1) > chunks[c][0]) {
      chunks[c - 1] = chunks[c - 1].slice(0, -1) + chunks[c].slice(1);
      chunks.splice(c, 1);
    }
  }
  let stuff = chunks.map((part) => part.replace(/\\/g, '\\\\').replace(/-/g, '\\-')).join('-');
  stuff = stuff.replace(/([&~|[\]])/g, '\\$1');
  if (!stuff) return '(?!)';
  if (stuff === '!') return '.';
  if (stuff[0] === '!') stuff = `^${stuff.slice(1)}`;
  else if (stuff[0] === '^') stuff = `\\${stuff}`;
  return `[${stuff}]`;
}

/** Whether a hidden-file glob matches a name: Python's fnmatch, ignoring case, as the scan does. */
export function globMatches(glob: string, name: string): boolean {
  const pattern = glob.toLowerCase();
  let regex = '';
  let i = 0;
  while (i < pattern.length) {
    const c = pattern[i++];
    if (c === '*') {
      while (pattern[i] === '*') i++;
      regex += '.*';
    } else if (c === '?') {
      regex += '.';
    } else if (c === '[') {
      let j = i;
      if (pattern[j] === '!') j++;
      if (pattern[j] === ']') j++;
      while (j < pattern.length && pattern[j] !== ']') j++;
      if (j >= pattern.length) {
        regex += '\\[';
      } else {
        regex += translateClass(pattern, i, j);
        i = j + 1;
      }
    } else {
      regex += escapeRegex(c);
    }
  }
  return new RegExp(`^(?:${regex})$`, 's').test(name.toLowerCase());
}

function hidesOrdinaryNames(pattern: string): boolean {
  return ORDINARY_SAMPLE_NAMES.filter((name) => globMatches(pattern, name)).length >= 2;
}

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
  | {
      key: 'patternHasControlCharacter' | 'patternHasSlash' | 'patternMatchesAll' | 'patternTooLong';
      pattern: string;
      max: number;
    }
  | { key: 'tooManyPatterns'; max: number };

// U+0000-U+001F and U+007F, refused by the backend too: a NUL cannot be bound
// as text on PostgreSQL, and no file name the user types holds one.
function hasControlCharacter(pattern: string): boolean {
  return [...pattern].some((char) => {
    const code = char.charCodeAt(0);
    return code <= 0x1f || code === 0x7f;
  });
}

/** The textarea as its stored form, or why the backend would refuse it. */
export function serializeHiddenPatterns(text: string): { value: string } | { error: HiddenPatternsError } {
  const patterns = [...new Set(text.split('\n').map((line) => line.trim()).filter(Boolean))];
  for (const pattern of patterns) {
    if (hasControlCharacter(pattern)) {
      return { error: { key: 'patternHasControlCharacter', pattern, max: MAX_PATTERN_LENGTH } };
    }
    if (pattern.includes('/')) return { error: { key: 'patternHasSlash', pattern, max: MAX_PATTERN_LENGTH } };
    if (hidesOrdinaryNames(pattern)) return { error: { key: 'patternMatchesAll', pattern, max: MAX_PATTERN_LENGTH } };
    // Code points, as the backend counts.
    if ([...pattern].length > MAX_PATTERN_LENGTH) {
      return { error: { key: 'patternTooLong', pattern: `${pattern.slice(0, 40)}…`, max: MAX_PATTERN_LENGTH } };
    }
  }
  if (patterns.length > MAX_PATTERNS) return { error: { key: 'tooManyPatterns', max: MAX_PATTERNS } };
  return { value: patterns.length > 0 ? JSON.stringify(patterns) : '' };
}
