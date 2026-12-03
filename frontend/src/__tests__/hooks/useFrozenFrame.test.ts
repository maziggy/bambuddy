import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useFrozenFrame } from '../../hooks/useFrozenFrame';

describe('useFrozenFrame', () => {
  beforeEach(() => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(
      () => ({ drawImage: vi.fn() }) as unknown as CanvasRenderingContext2D,
    );
  });
  afterEach(() => vi.restoreAllMocks());

  // The stream is closed right after the freeze, while React has not rendered
  // yet: a paint in between flashed the empty img on every renewal (#3837).
  it('shows the frame before the next render', () => {
    const { result } = renderHook(() => useFrozenFrame());
    const canvas = document.createElement('canvas');
    canvas.hidden = true;
    result.current.canvasRef.current = canvas;
    const img = document.createElement('img');
    Object.defineProperty(img, 'naturalWidth', { value: 1280 });
    Object.defineProperty(img, 'naturalHeight', { value: 720 });

    act(() => {
      result.current.freeze(img);
      expect(canvas.hidden).toBe(false);
    });
    expect(result.current.frozen).toBe(true);
  });
});
