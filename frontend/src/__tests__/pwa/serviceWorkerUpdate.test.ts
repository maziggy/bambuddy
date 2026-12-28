import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { describe, expect, it, vi } from 'vitest';

const publicRoot = path.resolve(process.cwd(), 'public');

describe('service worker update contract', () => {
  it('checks the worker script without the HTTP cache', () => {
    const source = fs.readFileSync(path.join(publicRoot, 'sw-register.js'), 'utf8');

    expect(source).toContain(
      "navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' })",
    );
  });

  it('uses the current cache generation for runtime and static assets', () => {
    const source = fs.readFileSync(path.join(publicRoot, 'sw.js'), 'utf8');

    expect(source).toContain("const CACHE_NAME = 'printops-v5';");
    expect(source).toContain("const STATIC_CACHE = 'printops-static-v4';");
  });

  it('serves versioned assets from cache, and keeps HTML errors out of that cache', async () => {
    const source = fs.readFileSync(path.join(publicRoot, 'sw.js'), 'utf8');
    const origin = 'http://localhost';
    const contents = new Map<string, Response>();
    const routes = new Map<string, (event: unknown) => void>();
    let networkRequests = 0;
    const url = (request: Request | string) => typeof request === 'string' ? new URL(request, origin).href : request.url;
    const cache = {
      match: async (request: Request | string) => contents.get(url(request))?.clone(),
      put: async (request: Request | string, response: Response) => { contents.set(url(request), response); },
    };
    vm.runInNewContext(source, {
      URL,
      Response,
      caches: { match: cache.match, open: async () => cache },
      self: {
        location: { origin },
        addEventListener: (type: string, handler: (event: unknown) => void) => routes.set(type, handler),
      },
      fetch: async (request: Request) => {
        networkRequests++;
        return request.url.includes('OldPage')
          ? new Response('<html>stale module</html>', { headers: { 'content-type': 'text/html' } })
          : new Response('export default 42;', { headers: { 'content-type': 'text/javascript' } });
      },
    });

    async function requestAsset(pathname: string, headers?: HeadersInit) {
      let response: Promise<Response> | undefined;
      let completion: Promise<void> | undefined;
      routes.get('fetch')!({
        request: new Request(new URL(pathname, origin), { headers }),
        respondWith: (value: Promise<Response>) => { response = value; },
        waitUntil: (value: Promise<void>) => { completion = value; },
      });
      await completion;
      return response;
    }

    const current = '/assets/QueuePage-A1b2C3d4.js';
    const missing = '/assets/OldPage-B2c3D4e5.js';
    expect(await (await requestAsset(current))?.text()).toBe('export default 42;');
    expect(await (await requestAsset(current))?.text()).toBe('export default 42;');
    expect(await (await requestAsset(missing))?.text()).toBe('<html>stale module</html>');
    expect(await (await requestAsset(missing))?.text()).toBe('<html>stale module</html>');
    expect(networkRequests).toBe(3);
    expect(await requestAsset('/health')).toBeUndefined();
    expect(await requestAsset(current, { Range: 'bytes=0-4' })).toBeUndefined();
  });

  it('leaves OIDC redirect navigation and its login status request to the browser', () => {
    const source = fs.readFileSync(path.join(publicRoot, 'sw.js'), 'utf8');
    const origin = 'http://localhost';
    const handlers = new Map<string, (event: unknown) => void>();
    vm.runInNewContext(source, {
      URL,
      Response,
      caches: { open: async () => ({ put: async () => {} }) },
      fetch: async () => new Response(null),
      self: {
        location: { origin },
        addEventListener: (type: string, handler: (event: unknown) => void) => handlers.set(type, handler),
      },
    });

    const intercept = (pathname: string, mode: string, referrer = origin) => {
      const respondWith = vi.fn();
      handlers.get('fetch')!({
        request: { url: new URL(pathname, origin).href, mode, referrer, method: 'GET', headers: new Headers() },
        respondWith,
        waitUntil: vi.fn(),
      });
      return respondWith;
    };

    for (const pathname of [
      '/api/v1/auth/oidc/callback?code=fixture&state=fixture',
      '/api/v1/auth/oidc/callback/?error=access_denied',
      '/login#oidc_token=fixture',
      '/login/?oidc_error=oidc_provider_error',
    ]) {
      expect(intercept(pathname, 'navigate')).not.toHaveBeenCalled();
    }
    expect(intercept('/api/v1/auth/advanced-auth/status', 'cors', origin + '/login/')).not.toHaveBeenCalled();
    expect(intercept('/api/v1/auth/advanced-auth/status', 'cors', origin + '/settings')).toHaveBeenCalledOnce();
    expect(intercept('/api/v1/auth/status', 'cors', origin + '/login')).toHaveBeenCalledOnce();
  });

  it('precaches every generated locale chunk for offline language switching', () => {
    const workerSource = fs.readFileSync(path.join(publicRoot, 'sw.js'), 'utf8');
    const viteSource = fs.readFileSync(path.resolve(process.cwd(), 'vite.config.ts'), 'utf8');

    expect(viteSource).toContain("fileName: 'locale-assets.json'");
    expect(workerSource).toContain("fetch('/locale-assets.json'");
    expect(workerSource).toContain('cache.addAll(localeAssets)');
  });
});

describe('sw-register update flow (interactive vs unattended routes)', () => {
  const source = () => fs.readFileSync(path.join(publicRoot, 'sw-register.js'), 'utf8');

  interface Harness {
    fireWindow: (name: string) => void;
    fireDocument: (name: string) => void;
    fireControllerChange: () => void;
    reload: ReturnType<typeof vi.fn>;
    events: string[];
    registration: { waiting: unknown; update: ReturnType<typeof vi.fn> };
  }

  function runRegister(pathname: string, hadController: boolean): Harness {
    const windowListeners = new Map<string, () => void>();
    const documentListeners = new Map<string, () => void>();
    const swListeners = new Map<string, () => void>();
    const events: string[] = [];
    const reload = vi.fn();
    const registration = { waiting: null as unknown, update: vi.fn(async () => {}) };

    class FakeCustomEvent {
      type: string;
      constructor(type: string) { this.type = type; }
    }

    vm.runInNewContext(source(), {
      location: { pathname, protocol: 'https:', host: 'localhost', reload },
      navigator: {
        serviceWorker: {
          controller: hadController ? {} : null,
          register: vi.fn(async () => registration),
          addEventListener: (name: string, cb: () => void) => swListeners.set(name, cb),
        },
      },
      window: {
        addEventListener: (name: string, cb: () => void) => windowListeners.set(name, cb),
        dispatchEvent: (event: { type: string }) => { events.push(event.type); },
        location: { reload },
      },
      document: {
        addEventListener: (name: string, cb: () => void) => documentListeners.set(name, cb),
        visibilityState: 'visible',
      },
      console: { log: vi.fn() },
      CustomEvent: FakeCustomEvent,
    });

    return {
      fireWindow: (name) => windowListeners.get(name)?.(),
      fireDocument: (name) => documentListeners.get(name)?.(),
      fireControllerChange: () => swListeners.get('controllerchange')?.(),
      reload,
      events,
      registration,
    };
  }

  it('keeps the automatic deploy-pickup reload on unattended display routes', () => {
    for (const pathname of ['/camwall', '/overlay/3', '/camwall/']) {
      const harness = runRegister(pathname, true);
      harness.fireControllerChange();
      expect(harness.reload).toHaveBeenCalled();
    }
  });

  it('does not hard-reload an interactive page; it notifies the app instead', () => {
    const harness = runRegister('/queue', true);
    harness.fireControllerChange();
    expect(harness.reload).not.toHaveBeenCalled();
    expect(harness.events).toContain('printops:update-ready');
  });

  it('ignores controllerchange on a first install (no prior controller)', () => {
    const harness = runRegister('/queue', false);
    harness.fireControllerChange();
    expect(harness.reload).not.toHaveBeenCalled();
    expect(harness.events).toEqual([]);
  });

  it('reports a waiting worker found when the app becomes visible again', async () => {
    const harness = runRegister('/printers', true);
    harness.fireWindow('load');
    await Promise.resolve();
    // A worker that downloaded while the app was backgrounded.
    harness.registration.waiting = {};
    harness.fireDocument('visibilitychange');
    await Promise.resolve();
    await Promise.resolve();
    expect(harness.events).toContain('printops:update-ready');

    // No waiting worker → no event.
    const quiet = runRegister('/printers', true);
    quiet.fireWindow('load');
    await Promise.resolve();
    quiet.fireDocument('visibilitychange');
    await Promise.resolve();
    await Promise.resolve();
    expect(quiet.events).toEqual([]);
  });
});
