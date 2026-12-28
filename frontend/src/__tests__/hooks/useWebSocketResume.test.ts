/**
 * Tests for the background-return behavior of useWebSocket.
 *
 * iOS suspends timers when a home-screen web app is backgrounded, so a
 * dropped or half-open socket is only noticed when the page becomes visible
 * again. On visibilitychange/online/pageshow the hook must reconnect
 * immediately, and a still-open socket must prove liveness via ping/pong.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ToastProvider } from '../../contexts/ToastContext';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: {} }),
}));

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readyState = MockWebSocket.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;

  url: string;
  constructor(url: string) {
    this.url = url;
  }

  send = vi.fn();
  close = vi.fn(() => {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.(new CloseEvent('close'));
  });

  open() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.(new Event('open'));
  }

  simulateClose(code = 1000) {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.(new CloseEvent('close', { code }));
  }

  receive(data: unknown) {
    this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(data) }));
  }
}

class RecordingMockWebSocket extends MockWebSocket {
  constructor(url: string) {
    super(url);
    sockets.push(this);
  }
}

const sockets: MockWebSocket[] = [];
let originalWebSocket: typeof WebSocket;

function flush() {
  // Microtask-only flush (works under fake timers); the ws-token fetch in
  // connect() resolves over several microtask rounds.
  let p: Promise<unknown> = Promise.resolve();
  for (let i = 0; i < 12; i += 1) {
    p = p.then(() => undefined);
  }
  return p;
}

async function renderWebSocketHook() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const { useWebSocket } = await import('../../hooks/useWebSocket');
  const wrapper = function Wrapper({ children }: { children: React.ReactNode }) {
    return React.createElement(
      ToastProvider,
      {},
      React.createElement(QueryClientProvider, { client: queryClient }, children),
    );
  };
  const rendered = renderHook(() => useWebSocket(), { wrapper });
  await act(async () => { await flush(); await flush(); });
  return rendered;
}

async function currentSocket(): Promise<MockWebSocket> {
  await act(async () => { await flush(); await flush(); });
  const socket = sockets.at(-1);
  if (!socket) throw new Error('no socket constructed');
  return socket;
}

beforeEach(() => {
  vi.clearAllMocks();
  sockets.length = 0;
  originalWebSocket = globalThis.WebSocket;
  globalThis.WebSocket = RecordingMockWebSocket as unknown as typeof WebSocket;
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    status: 200,
    statusText: 'OK',
    headers: { get: () => null },
    json: async () => ({ token: 'test-ws-token' }),
  })));
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => { cb(0); return 0; });
});

afterEach(() => {
vi.restoreAllMocks();
vi.unstubAllGlobals();
globalThis.WebSocket = originalWebSocket;
});

describe('useWebSocket background-return', () => {
  it('reconnects immediately when the page becomes visible and the socket is closed', async () => {
    await renderWebSocketHook();
    const first = await currentSocket();
    act(() => { first.simulateClose(); });

    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(async () => { await flush(); });
    expect(sockets.length).toBe(2);
  });

  it('clears a pending reconnect timer on resume so no second socket races the immediate one', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await renderWebSocketHook();
      const first = await currentSocket();
      act(() => { first.simulateClose(); });
      // The onclose path scheduled a 3s reconnect; resume must cancel it
      // and reconnect right away instead of stacking connections.
      act(() => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      await act(async () => { await flush(); });
      expect(sockets.length).toBe(2);
      act(() => { vi.advanceTimersByTime(5000); });
      await act(async () => { await flush(); });
      expect(sockets.length).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('pings an open socket on resume instead of replacing it, and a pong keeps it open', async () => {
    await renderWebSocketHook();
    const socket = await currentSocket();
    act(() => { socket.open(); });

    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(sockets.length).toBe(1);
    expect(socket.send).toHaveBeenCalledWith(JSON.stringify({ type: 'ping' }));

    act(() => { socket.receive({ type: 'pong' }); });
    expect(socket.close).not.toHaveBeenCalled();
  });

  it('force-closes an open socket when no pong answers the resume ping (half-open after suspension)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await renderWebSocketHook();
      const socket = await currentSocket();
      act(() => { socket.open(); });

      act(() => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(socket.send).toHaveBeenCalledWith(JSON.stringify({ type: 'ping' }));

      act(() => { vi.advanceTimersByTime(10_000); });
      expect(socket.close).toHaveBeenCalled();
      // The normal onclose path reconnects (3s backoff), then connects.
      act(() => { vi.advanceTimersByTime(3_000); });
      await act(async () => { await flush(); });
      expect(sockets.length).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('reconnects on the online event when the socket is closed', async () => {
    await renderWebSocketHook();
    const first = await currentSocket();
    act(() => { first.simulateClose(); });

    act(() => {
      window.dispatchEvent(new Event('online'));
    });
    await act(async () => { await flush(); });
    expect(sockets.length).toBe(2);
  });

  it('does nothing on visibilitychange while the document is hidden', async () => {
    await renderWebSocketHook();
    const first = await currentSocket();
    act(() => { first.simulateClose(); });

    act(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    });
    expect(sockets.length).toBe(1);
  });
});
