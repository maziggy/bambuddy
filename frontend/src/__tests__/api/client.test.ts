/**
 * Tests for the API client auth token handling.
 */

import { describe, it, expect, afterEach, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { setAuthToken, getAuthToken, setBrowserSession, api, setStreamToken, setMediaToken, withMediaToken } from '../../api/client';

// Mock sessionStorage (H-5: tokens are stored in sessionStorage, not localStorage)
const sessionStorageMock = {
  store: {} as Record<string, string>,
  getItem: vi.fn((key: string) => sessionStorageMock.store[key] || null),
  setItem: vi.fn((key: string, value: string) => {
    sessionStorageMock.store[key] = value;
  }),
  removeItem: vi.fn((key: string) => {
    delete sessionStorageMock.store[key];
  }),
  clear: vi.fn(() => {
    sessionStorageMock.store = {};
  }),
};

Object.defineProperty(window, 'sessionStorage', {
  value: sessionStorageMock,
});

// Create MSW server
const server = setupServer();

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }));
afterEach(() => {
  server.resetHandlers();
  sessionStorageMock.clear();
  vi.mocked(localStorage.setItem).mockClear();
  vi.mocked(localStorage.removeItem).mockClear();
  setAuthToken(null);
});
afterAll(() => server.close());

describe('Browser credential handling', () => {
  it('uses explicit bearer credentials only in memory', () => {
    sessionStorageMock.setItem.mockClear();
    setAuthToken('test-token');
    expect(getAuthToken()).toBe('test-token');
    expect(sessionStorageMock.setItem).not.toHaveBeenCalled();
    expect(localStorage.setItem).not.toHaveBeenCalledWith('auth_token', expect.any(String));
    setAuthToken(null);
    expect(getAuthToken()).toBeNull();
  });

  it.each(['legacy-jwt', 'bb_legacy_kiosk'])('discards legacy credential %s on startup', async token => {
    sessionStorageMock.store.auth_token = token;
    sessionStorageMock.removeItem.mockClear();
    vi.mocked(localStorage.removeItem).mockClear();
    vi.resetModules();
    const core = await import('../../api/client/core');
    expect(core.getAuthToken()).toBeNull();
    expect(sessionStorageMock.removeItem).toHaveBeenCalledWith('auth_token');
    expect(localStorage.removeItem).toHaveBeenCalledWith('auth_token');
    expect(sessionStorageMock.store.auth_token).toBeUndefined();
  });

  it('uses cookie-session metadata without adding a bearer header', async () => {
    const capture = vi.fn(({ request }: { request: Request }) => {
      expect(request.credentials).toBe('include');
      expect(request.headers.get('Authorization')).toBeNull();
      return HttpResponse.json({ spoolman_enabled: 'false' });
    });
    server.use(http.get('/api/v1/settings/spoolman', capture));
    setBrowserSession(Math.floor(Date.now() / 1000) + 3600);
    await api.getSpoolmanSettings();
    expect(capture).toHaveBeenCalledOnce();
    expect(getAuthToken()).toBeNull();
  });
});

describe('API Client Auth Header', () => {
  it('includes Authorization header when token is set', async () => {
    let capturedHeaders: Headers | null = null;

    server.use(
      http.get('/api/v1/settings/spoolman', ({ request }) => {
        capturedHeaders = request.headers;
        return HttpResponse.json({
          spoolman_enabled: 'false',
          spoolman_url: '',
          spoolman_sync_mode: 'auto',
        });
      })
    );

    setAuthToken('test-jwt-token');
    await api.getSpoolmanSettings();

    expect(capturedHeaders).not.toBeNull();
    expect(capturedHeaders!.get('Authorization')).toBe('Bearer test-jwt-token');
  });

  it('does not include Authorization header when token is not set', async () => {
    let capturedHeaders: Headers | null = null;

    server.use(
      http.get('/api/v1/settings/spoolman', ({ request }) => {
        capturedHeaders = request.headers;
        return HttpResponse.json({
          spoolman_enabled: 'false',
          spoolman_url: '',
          spoolman_sync_mode: 'auto',
        });
      })
    );

    setAuthToken(null);
    await api.getSpoolmanSettings();

    expect(capturedHeaders).not.toBeNull();
    expect(capturedHeaders!.get('Authorization')).toBeNull();
  });

  it('clears token on 401 with invalid token message', async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () => {
        return HttpResponse.json(
          { detail: 'Could not validate credentials' },
          { status: 401 }
        );
      })
    );

    setAuthToken('expired-token');
    expect(getAuthToken()).toBe('expired-token');

    try {
      await api.getSpoolmanSettings();
    } catch {
      // Expected to throw
    }

    expect(getAuthToken()).toBeNull();
  });

  it('keeps a replacement session when an older request returns an invalid-token response', async () => {
    setAuthToken('previous-session');
    let started!: () => void;
    let release!: () => void;
    const requestStarted = new Promise<void>(resolve => { started = resolve; });
    const responseReady = new Promise<void>(resolve => { release = resolve; });
    server.use(http.get('/api/v1/settings/spoolman', async () => {
      started();
      await responseReady;
      return HttpResponse.json({ detail: 'Could not validate credentials' }, { status: 401 });
    }));

    const pending = expect(api.getSpoolmanSettings()).rejects.toMatchObject({ status: 401 });
    await requestStarted;
    setAuthToken('replacement-session');
    release();
    await pending;
    expect(getAuthToken()).toBe('replacement-session');
  });

  it('does not clear token on 401 with generic auth error', async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () => {
        return HttpResponse.json(
          { detail: 'Authentication required' },
          { status: 401 }
        );
      })
    );

    setAuthToken('valid-token');
    expect(getAuthToken()).toBe('valid-token');

    try {
      await api.getSpoolmanSettings();
    } catch {
      // Expected to throw
    }

    // Token should NOT be cleared for generic auth errors (might be timing issue)
    expect(getAuthToken()).toBe('valid-token');
  });

  it("dispatches 'auth:expired' event on 401 with invalid token message (#1698)", async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () => {
        return HttpResponse.json(
          { detail: 'Token has expired' },
          { status: 401 }
        );
      })
    );

    setAuthToken('expired-token');
    const listener = vi.fn();
    window.addEventListener('auth:expired', listener);

    try {
      await api.getSpoolmanSettings();
    } catch {
      // Expected to throw
    }

    expect(listener).toHaveBeenCalledTimes(1);
    window.removeEventListener('auth:expired', listener);
  });

  it("does not dispatch 'auth:expired' on 401 with generic auth error (#1698)", async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () => {
        return HttpResponse.json(
          { detail: 'Authentication required' },
          { status: 401 }
        );
      })
    );

    setAuthToken('valid-token');
    const listener = vi.fn();
    window.addEventListener('auth:expired', listener);

    try {
      await api.getSpoolmanSettings();
    } catch {
      // Expected to throw
    }

    // Generic 401s might be timing issues, not real expiries — must NOT redirect.
    expect(listener).not.toHaveBeenCalled();
    window.removeEventListener('auth:expired', listener);
  });
});

describe('Slicer download URLs', () => {
  it('keeps library slicer URLs ending in .3mf when the display name has no extension', () => {
    const path = api.getLibrarySlicerDownloadUrl(12, 'token-abc', 'Mecha Mewtwo No AMS Multi Color Parted Statue');

    expect(path).toBe(
      '/api/v1/library/files/12/dl/token-abc/Mecha%20Mewtwo%20No%20AMS%20Multi%20Color%20Parted%20Statue.3mf'
    );
  });

  it('sanitizes library slicer URL filenames before encoding them', () => {
    const path = api.getLibrarySlicerDownloadUrl(12, 'token-abc', 'folder/model?bad#name.3mf');

    expect(path).toBe('/api/v1/library/files/12/dl/token-abc/folder_model_bad_name.3mf');
  });
  it.each([
    ['bracket.stl', 'stl', 'bracket.stl'],
    ['bracket.stl', undefined, 'bracket.stl'],
    ['Housing.STEP', 'step', 'Housing.STEP'],
    ['Housing.stp', 'step', 'Housing.stp'],
    ['Bracket v2', 'stl', 'Bracket%20v2.stl'],
    ['Fixture', 'step', 'Fixture.step'],
    ['Statue', 'gcode.3mf', 'Statue.3mf'],
    ['model.gcode.3mf', '3mf', 'model.gcode.3mf'],
  ])('uses the supported extension for %s (%s)', (name, type, expected) => {
    expect(api.getLibrarySlicerDownloadUrl(12, 'token-abc', name, type)).toBe(
      `/api/v1/library/files/12/dl/token-abc/${expected}`,
    );
  });
});

describe('FormData requests include auth header', () => {
  it('importProjectFile includes Authorization header', async () => {
    // Mock fetch directly for FormData requests (MSW can be flaky with multipart in some environments)
    const originalFetch = global.fetch;
    let capturedHeaders: Headers | null = null;

    global.fetch = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes('/projects/import/file')) {
        capturedHeaders = new Headers(init?.headers);
        return Promise.resolve(new Response(JSON.stringify({
          id: 1,
          name: 'Test Project',
          description: '',
          total_cost: 0,
          total_print_time_seconds: 0,
          total_prints: 0,
          total_quantity: 0,
          status: 'active',
          due_date: null,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          archives: [],
          bom_items: [],
        }), { status: 200 }));
      }
      return originalFetch(url, init);
    });

    try {
      setAuthToken('test-token');
      const file = new File(['test content'], 'test.zip', { type: 'application/zip' });
      await api.importProjectFile(file);

      expect(capturedHeaders).not.toBeNull();
      expect(capturedHeaders!.get('Authorization')).toBe('Bearer test-token');
    } finally {
      global.fetch = originalFetch;
    }
  });

  it('exportProjectZip includes Authorization header', async () => {
    let capturedHeaders: Headers | null = null;

    server.use(
      http.get('/api/v1/projects/:projectId/export', ({ request }) => {
        capturedHeaders = request.headers;
        const zipContent = new Uint8Array([0x50, 0x4b, 0x03, 0x04]); // ZIP magic bytes
        return new HttpResponse(zipContent, {
          status: 200,
          headers: {
            'Content-Type': 'application/zip',
            'Content-Disposition': 'attachment; filename="project.zip"',
          },
        });
      })
    );

    setAuthToken('test-token');
    await api.exportProjectZip(1);

    expect(capturedHeaders).not.toBeNull();
    expect(capturedHeaders!.get('Authorization')).toBe('Bearer test-token');
  });
});

describe('Printer control endpoints', () => {
  it('refreshPrinterStatus POSTs to /printers/:id/refresh-status', async () => {
    let calledUrl: string | null = null;
    let calledMethod: string | null = null;
    server.use(
      http.post('/api/v1/printers/:id/refresh-status', ({ request, params }) => {
        calledUrl = `/printers/${params.id}/refresh-status`;
        calledMethod = request.method;
        return HttpResponse.json({ status: 'ok' });
      }),
    );

    const result = await api.refreshPrinterStatus(7);
    expect(calledMethod).toBe('POST');
    expect(calledUrl).toBe('/printers/7/refresh-status');
    expect(result).toEqual({ status: 'ok' });
  });

  it('setAirductMode passes mode in query string', async () => {
    let capturedUrl = '';
    server.use(
      http.post('/api/v1/printers/:id/airduct-mode', ({ request }) => {
        capturedUrl = request.url;
        return HttpResponse.json({ success: true, message: 'ok' });
      }),
    );

    await api.setAirductMode(3, 'cooling');
    expect(capturedUrl).toContain('mode=cooling');

    await api.setAirductMode(3, 'heating');
    expect(capturedUrl).toContain('mode=heating');
  });
});

// #1155 — `<img src>` can't carry an `Authorization: Bearer …` header, so the
// project cover-image URL must use the same media-token pattern as
// /archives/{id}/thumbnail. A regression where `withMediaToken` is removed
// would break the modal preview AND the card thumbnail when auth is enabled.
describe('Project cover image URL (#1155)', () => {
  afterEach(() => {
    setMediaToken(null);
  });

  it('appends the media token query string when one is set', () => {
    setMediaToken('abc123');
    const url = api.getProjectCoverImageUrl(42);
    expect(url).toContain('/projects/42/cover-image');
    expect(url).toContain('token=abc123');
  });

  it('returns the bare URL when no media token is set', () => {
    setMediaToken(null);
    const url = api.getProjectCoverImageUrl(42);
    expect(url).toContain('/projects/42/cover-image');
    expect(url).not.toContain('token=');
  });

  it('URL-encodes a token containing query-string-unsafe characters', () => {
    setMediaToken('a&b=c');
    const url = api.getProjectCoverImageUrl(7);
    // Decoded back, the token must round-trip exactly.
    const params = new URL(url, 'http://x').searchParams;
    expect(params.get('token')).toBe('a&b=c');
  });
});


describe('media URL boundary', () => {
  afterEach(() => { setMediaToken(null); setStreamToken(null); });

  it('does not expose media credentials to a foreign origin', () => {
    setMediaToken('private-media');
    expect(withMediaToken('https://cdn.example/api/v1/library/files/1/thumbnail')).toBe('https://cdn.example/api/v1/library/files/1/thumbnail');
  });

  it('uses media credentials for all resource URL builders and camera credentials for camera builders', () => {
    setMediaToken('MEDIA');
    setStreamToken('CAMERA');
    const urls = [
      api.getLibraryFileThumbnailUrl(1), api.getLibraryFilePlateThumbnail(1, 2),
      api.getArchiveThumbnail(1), api.getArchivePlateThumbnail(1, 2),
      api.getArchivePlatePreview(1), api.getArchiveTimelapse(1),
      api.getArchivePhotoUrl(1, 'photo.png'), api.getArchiveQRCodeUrl(1),
      api.getArchiveProjectImageUrl(1, 'image.png'), api.getPrintLogThumbnail(1),
      api.getProjectCoverImageUrl(1, 99), api.getExternalLinkIconUrl(1),
      api.getPrinterFilePlateThumbnail(1, 2, '/file.3mf'),
    ];
    for (const url of urls) expect(new URL(url, window.location.origin).searchParams.get('token')).toBe('MEDIA');
    for (const url of [api.getCameraStreamUrl(1), api.getCameraSnapshotUrl(1), api.getPlateReferenceThumbnailUrl(1, 2)]) {
      expect(new URL(url, window.location.origin).searchParams.get('token')).toBe('CAMERA');
    }
    expect(new URL(api.getProjectCoverImageUrl(1, 99), window.location.origin).searchParams.get('v')).toBe('99');
  });
});


it('sends the external camera URL in the JSON body', async () => {
  const cameraUrl = 'rtsp://user:fixture-password@camera.example.test/live';
  server.use(
    http.post('*/api/v1/printers/12/camera/external/test', async ({ request }) => {
      expect(new URL(request.url).search).toBe('');
      expect(await request.json()).toEqual({ url: cameraUrl, camera_type: 'rtsp' });
      return HttpResponse.json({ success: true });
    }),
  );

  await expect(api.testExternalCamera(12, cameraUrl, 'rtsp')).resolves.toEqual({ success: true });
});
