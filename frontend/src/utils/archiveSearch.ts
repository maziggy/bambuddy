import type { Archive } from '../api/client';

type SearchableArchive = Pick<
  Archive,
  'print_name' | 'filename' | 'tags' | 'notes' | 'designer' | 'filament_type' | 'project_name'
>;

/** Lower case without accents, so "pokemon" finds "Pokémon". */
function fold(text: string): string {
  return text.toLowerCase().normalize('NFKD').replace(/\p{M}/gu, '');
}

/** Words of a query. "_" and "-" separate words too, as they do in file names. */
export function archiveSearchWords(query: string): string[] {
  return fold(query).split(/[\s_-]+/).filter(Boolean);
}

// Folding 10,000 archives takes about 100 ms and the page filters on every
// render, so each archive's text is kept for as long as its object is.
const searchTexts = new WeakMap<SearchableArchive, string>();

function searchText(archive: SearchableArchive): string {
  let text = searchTexts.get(archive);
  if (text === undefined) {
    text = fold(
      [
        archive.print_name,
        archive.filename,
        archive.tags,
        archive.notes,
        archive.designer,
        archive.filament_type,
        archive.project_name,
      ]
        .filter(Boolean)
        .join('\n')
    );
    searchTexts.set(archive, text);
  }
  return text;
}

/**
 * True when every word appears somewhere in the archive's text, in any order
 * and in any field: those the /archives/search API covers, and the project name.
 */
export function archiveMatchesWords(archive: SearchableArchive, words: string[]): boolean {
  return words.length === 0 || words.every((word) => searchText(archive).includes(word));
}
