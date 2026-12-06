import { useCallback, useState } from 'react';
import { api } from '../api/client';
import { useAuth } from '../contexts/AuthContext';

/**
 * A camera viewer opened on camera:view_own (#3854): the user may watch only
 * while the printer runs a queue job of theirs, and the server ends the stream
 * when that print ends or another starts. Before a viewer reconnects after its
 * stream stopped, `stillWatching()` asks whether it may; once the answer is no,
 * `printOver` is true and the viewer says so instead of reconnecting.
 *
 * `ownOnly` is false for anyone with camera:view (or with auth off), for whom
 * nothing changes.
 */
export function useOwnPrintCamera(printerId: number) {
  const { hasPermission } = useAuth();
  const ownOnly = !hasPermission('camera:view') && hasPermission('camera:view_own');
  const [printOver, setPrintOver] = useState(false);

  const stillWatching = useCallback(async (): Promise<boolean> => {
    if (!ownOnly) return true;
    try {
      const { allowed } = await api.getCameraAccess(printerId);
      if (allowed) return true;
    } catch {
      // Unknown (the server briefly away): the usual reconnect decides.
      return true;
    }
    setPrintOver(true);
    return false;
  }, [ownOnly, printerId]);

  return { ownOnly, printOver, stillWatching };
}
