import { useCallback, useEffect, useRef, useState } from 'react';

// Never shown longer than this: a stale picture must not pass for live video
// when a new stream's first frame never arrives (or fires no load event).
const FROZEN_FRAME_MAX_MS = 10_000;

/**
 * Bridges the gap of a stream renewal (#3837): the camera img's last frame is
 * drawn to a canvas laid over it before the old stream is closed, and hidden
 * again at the new stream's first frame. The canvas is a copy, so the old
 * connection still closes first (a USB camera serves one reader).
 */
export function useFrozenFrame() {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [frozen, setFrozen] = useState(false);
  const maxTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Hidden is not enough: the canvas would keep a full-size frame (8 MB at
  // 1080p) on every tile for as long as it is open. A zero width frees it.
  const drop = useCallback(() => {
    setFrozen(false);
    if (canvasRef.current) canvasRef.current.width = 0;
  }, []);

  const release = useCallback(() => {
    if (maxTimer.current !== null) {
      clearTimeout(maxTimer.current);
      maxTimer.current = null;
    }
    drop();
  }, [drop]);

  const freeze = useCallback(
    (img: HTMLImageElement | null) => {
      const canvas = canvasRef.current;
      // No frame yet (naturalWidth 0): nothing to keep, the gap stays.
      if (!img || !canvas || !img.naturalWidth || !img.naturalHeight) return;
      try {
        const ctx = canvas.getContext('2d');
        if (!ctx) return;
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        ctx.drawImage(img, 0, 0);
      } catch {
        return;
      }
      // Shown now, not at the next render: the caller closes the stream right
      // after this, and a paint in between would flash the empty img (#3837).
      canvas.hidden = false;
      setFrozen(true);
      if (maxTimer.current !== null) clearTimeout(maxTimer.current);
      maxTimer.current = setTimeout(() => {
        maxTimer.current = null;
        drop();
      }, FROZEN_FRAME_MAX_MS);
    },
    [drop],
  );

  useEffect(
    () => () => {
      if (maxTimer.current !== null) clearTimeout(maxTimer.current);
    },
    [],
  );

  return { canvasRef, frozen, freeze, release };
}
