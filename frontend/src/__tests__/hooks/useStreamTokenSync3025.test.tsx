/**
 * Tests for the two-token split in useStreamTokenSync (#3025).
 *
 * Thumbnails, plate previews, timelapses, cover images and link icons used to
 * ride on the camera stream token, so a user without camera:view saw broken
 * images everywhere and got a 403 from the camera mint on every page load.
 * The hook now fetches a media token for everyone and asks for a camera token
 * only when the user can actually have one.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { renderHook, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { useStreamTokenSync } from '../../hooks/useCameraStreamToken';
import { getMediaToken, getStreamToken, setMediaToken, setStreamToken } from '../../api/client';

const auth = {
  authEnabled: true,
  user: { id: 7 } as { id: number } | null,
  loading: false,
  granted: ['library:read_own'] as string[],
};

vi.mock('../../contexts/AuthContext', () => ({
  useAuth: () => ({
    authEnabled: auth.authEnabled,
    user: auth.user,
    loading: auth.loading,
    hasPermission: (p: string) => auth.granted.includes(p),
  }),
}));

function wrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
}

let mediaMints = 0;
let cameraMints = 0;

beforeEach(() => {
  mediaMints = 0;
  cameraMints = 0;
  auth.authEnabled = true;
  auth.user = { id: 7 };
  auth.loading = false;
  auth.granted = ['library:read_own'];
  server.use(
    http.post('*/api/v1/auth/media-token', () => {
      mediaMints += 1;
      return HttpResponse.json({ token: 'media-tok' });
    }),
    http.post('*/api/v1/printers/camera/stream-token', () => {
      cameraMints += 1;
      return HttpResponse.json({ token: 'camera-tok' });
    })
  );
});

afterEach(() => {
  cleanup();
  setMediaToken(null);
  setStreamToken(null);
});

describe('useStreamTokenSync token split (#3025)', () => {
  it('gives a user without camera:view a media token', async () => {
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await waitFor(() => expect(getMediaToken()).toBe('media-tok'));
  });

  it('does not ask the camera mint for a user without camera:view', async () => {
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await waitFor(() => expect(mediaMints).toBe(1));
    // The 403 this used to produce on every page load was the reporter's only
    // clue that thumbnails were gated on the camera at all.
    expect(cameraMints).toBe(0);
    expect(getStreamToken()).toBeNull();
  });

  it('fetches both tokens for a user who does have camera:view', async () => {
    auth.granted = ['library:read_own', 'camera:view'];
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await waitFor(() => expect(getMediaToken()).toBe('media-tok'));
    await waitFor(() => expect(getStreamToken()).toBe('camera-tok'));
  });

  it('fetches a camera token for a user with camera:view_own only (#3854)', async () => {
    // The stream and snapshot then check that the printer runs their own print.
    auth.granted = ['library:read_own', 'camera:view_own'];
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await waitFor(() => expect(getStreamToken()).toBe('camera-tok'));
  });

  it.each([
    [false, 1],
    [true, 2],
  ])(
    'with camera:view_own only, re-mints after a failed camera image only while the print is theirs (allowed=%s)',
    async (allowed, mints) => {
      // A refused own-print stream is a 403 with a good token: a new token
      // would be refused the same way, every 5 s (#3854).
      server.use(http.get('*/api/v1/printers/:id/camera/access', () => HttpResponse.json({ allowed })));
      auth.granted = ['library:read_own', 'camera:view_own'];
      renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
      await waitFor(() => expect(getStreamToken()).toBe('camera-tok'));

      const img = document.createElement('img');
      img.setAttribute('src', '/api/v1/printers/4/camera/stream?token=camera-tok');
      document.body.appendChild(img);
      img.dispatchEvent(new Event('error'));

      await new Promise((r) => setTimeout(r, 100));
      img.remove();
      expect(cameraMints).toBe(mints);
    }
  );

  it('fetches nothing while auth is still bootstrapping', async () => {
    auth.loading = true;
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await new Promise((r) => setTimeout(r, 20));
    expect(mediaMints).toBe(0);
    expect(cameraMints).toBe(0);
  });

  it('fetches nothing when auth is enabled and nobody is signed in', async () => {
    auth.user = null;
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await new Promise((r) => setTimeout(r, 20));
    expect(mediaMints).toBe(0);
    expect(cameraMints).toBe(0);
  });

  it('fetches both when auth is disabled, where neither mint is gated', async () => {
    auth.authEnabled = false;
    auth.user = null;
    auth.granted = [];
    renderHook(() => useStreamTokenSync(), { wrapper: wrapper() });
    await waitFor(() => expect(getMediaToken()).toBe('media-tok'));
    await waitFor(() => expect(getStreamToken()).toBe('camera-tok'));
  });
});
