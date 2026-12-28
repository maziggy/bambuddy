import { describe, it, expect } from 'vitest';
import { archiveMatchesWords, archiveSearchWords } from '../../utils/archiveSearch';

const archive = {
  print_name: 'Desk_Cable_Clip',
  filename: 'plate_1.gcode.3mf',
  tags: 'office, gift',
  notes: 'Printed for Sam',
  designer: 'MakerJane',
  filament_type: 'PETG',
  project_name: 'Voron Build',
};
const matches = (query: string, print_name = archive.print_name) =>
  archiveMatchesWords({ ...archive, print_name }, archiveSearchWords(query));

describe('archive search (#4073)', () => {
  it.each(['cable clip', 'clip desk', 'cab', '  clip  ', 'Desk_Cable_Clip', 'cable-clip', 'clip_desk'])('matches the name for "%s"', (query) =>
    expect(matches(query)).toBe(true)
  );

  it.each([
    ['filename', 'gcode.3mf'],
    ['tags', 'gift'],
    ['notes', 'sam'],
    ['designer', 'makerjane'],
    ['material', 'petg'],
    ['project', 'voron'],
  ])('matches a word found only in the %s', (_field, query) => expect(matches(query)).toBe(true));

  it('matches words spread over several fields', () => {
    expect(matches('petg clip office')).toBe(true);
  });

  it.each([
    ['pokemon', 'Pokémon Ball'],
    ['pokémon', 'Pokemon Ball'],
    ['POKÉMON', 'Poke\u0301mon Ball'],
    ['احمد', 'أحمد'],
  ])('ignores accents: "%s" finds "%s"', (query, name) => expect(matches(query, name)).toBe(true));

  it('needs every word', () => {
    expect(matches('cable tray')).toBe(false);
  });

  it('ignores case', () => {
    expect(matches('CLIP desk PeTg')).toBe(true);
  });

  it('does not match a word across two fields', () => {
    expect(matches('clipplate')).toBe(false);
  });

  it.each(['', '   ', '-'])('matches everything for "%s"', (query) => expect(matches(query)).toBe(true));

  it('handles missing fields', () => {
    const bare = {
      filename: 'benchy.3mf',
      print_name: null,
      tags: null,
      notes: null,
      designer: null,
      filament_type: null,
      project_name: null,
    };
    expect(archiveMatchesWords(bare, ['benchy'])).toBe(true);
    expect(archiveMatchesWords(bare, ['null'])).toBe(false);
  });
});
