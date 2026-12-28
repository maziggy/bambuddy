import { useEffect } from 'react';

// Module-level counter so nested consumers (ui/Modal on top of the compact
// drawer, an auto-opened modal while the drawer is out) cannot unlock each
// other: whoever captured the overflow first gets it restored last.
let lockCount = 0;
let previousOverflow = '';

/**
 * Locks body scroll for as long as the component is mounted with `locked`.
 * Fixes iOS scroll chaining and rubber-banding behind fixed overlays.
 */
export function useBodyScrollLock(locked: boolean): void {
  useEffect(() => {
    if (!locked) return undefined;
    if (lockCount === 0) {
      previousOverflow = document.body.style.overflow;
    }
    lockCount += 1;
    document.body.style.overflow = 'hidden';
    return () => {
      lockCount -= 1;
      if (lockCount === 0) {
        document.body.style.overflow = previousOverflow;
      }
    };
  }, [locked]);
}
