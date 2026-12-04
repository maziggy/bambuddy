import type { QueryClient } from '@tanstack/react-query';

// What a deleted library file changes on screen: the listing, the folder
// counts, the storage stats and the trash badge. One list for every delete path
// (#3628) so a new one cannot forget a query.
export function invalidateAfterLibraryDelete(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: ['library-files'] });
  queryClient.invalidateQueries({ queryKey: ['library-folders'] });
  queryClient.invalidateQueries({ queryKey: ['library-stats'] });
  queryClient.invalidateQueries({ queryKey: ['library-trash-count'] });
}

// Everything that lists library entries the server filters by the hidden
// file settings and a linked folder's show-hidden flag (#3142): the tree, the
// file lists, the stats, a folder's README and the folders and files shown on
// project and archive pages. Refetched when either changes, or a scan adds
// entries.
export function invalidateLibraryListings(queryClient: QueryClient): void {
  for (const key of [
    'library-folders',
    'library-files',
    'library-stats',
    'folder-readme',
    'project-folders',
    'project-files',
    'archive-folders',
  ]) {
    queryClient.invalidateQueries({ queryKey: [key] });
  }
}
