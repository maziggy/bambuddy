import { describe, expect, it } from 'vitest';
import { ORDINARY_SAMPLE_NAMES, globMatches, serializeHiddenPatterns } from '../../utils/hiddenFiles';

describe('hidden file patterns (#3142)', () => {
  it('names the same samples as the backend', () => {
    expect(ORDINARY_SAMPLE_NAMES).toEqual(['model.3mf', 'part.stl', 'Folder']);
  });

  it.each([
    ['old_*', 'old_versions', true],
    ['old_*', 'bold_part.stl', false],
    ['draft', 'drafts', false],
    ['*.BAK', 'model.3mf.bak', true],
    ['$RECYCLE.BIN', '$Recycle.Bin', true],
    ['v[0-9]', 'v1', true],
    ['v[0-9]', 'vx', false],
    ['a?c', 'abc', true],
    ['broken[', 'broken[', true],
    ['[!x]y', 'zy', true],
    ['[!x]y', 'xy', false],
    ['[]]', ']', true],
    ['[!]', '[!]', true],
    ['[z-a]', 'z', false],
    ['[!z-a]', 'q', true],
  ])('matches like the scan: %s on %s', (glob, name, expected) => {
    expect(globMatches(glob, name)).toBe(expected);
  });

  // The same table as backend/tests/unit/utils/test_hidden_files.py: a pattern
  // is refused when it hides two or more of ORDINARY_SAMPLE_NAMES.
  it.each([
    ['*', true],
    ['**', true],
    ['?*', true],
    ['*.*', true],
    ['[!.]*', true],
    ['*[a-z]', true],
    ['*L*', true],
    ['*.bak', false],
    ['*.3mf', false],
    ['F*', false],
    ['?', false],
    ['??', false],
    ['a*', false],
    ['*?.3mf', false],
    ['[mp]*', true],
    ['[!mp]*', false],
    ['[z-a]*', false],
    ['[!z-a]*', true],
    ['[', false],
    ['[!]', false],
  ])('refuses %s when it hides ordinary files: %s', (pattern, refused) => {
    const result = serializeHiddenPatterns(pattern);
    if (refused) {
      expect(result).toEqual({ error: { key: 'patternMatchesAll', pattern, max: 255 } });
    } else {
      expect(result).toEqual({ value: JSON.stringify([pattern]) });
    }
  });

  it.each(['old\u0000.stl', 'old\t.stl', 'a\u001fb', 'old\u007f.stl'])(
    'refuses a pattern with a control character: %j',
    (pattern) => {
      expect(serializeHiddenPatterns(pattern)).toEqual({
        error: { key: 'patternHasControlCharacter', pattern, max: 255 },
      });
    },
  );
});
