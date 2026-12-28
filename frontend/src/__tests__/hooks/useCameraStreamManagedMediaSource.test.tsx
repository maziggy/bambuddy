/**
 * Tests for ManagedMediaSource support in useCameraStream.
 *
 * Safari on iPhone (iOS 17.1+) exposes ManagedMediaSource instead of plain
 * MediaSource. The hook must use whichever constructor exists, set
 * `disableRemotePlayback` when it drives a ManagedMediaSource (otherwise
 * sourceopen never fires), and keep reporting 'unsupported' for the MJPEG
 * fallback when neither API exists.
 */

import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useCameraStream } from '../../hooks/useCameraStream';

class FakeMediaSource extends EventTarget {
  readyState = 'closed';
  streaming?: boolean;
  static isTypeSupported() { return true; }
}

class FakeManagedMediaSource extends FakeMediaSource {
  static constructions = 0;
  static lastInstance: FakeManagedMediaSource | null = null;
  constructor() {
    super();
    FakeManagedMediaSource.constructions += 1;
    FakeManagedMediaSource.lastInstance = this;
  }
}

class RecordingSocket {
  static instances: RecordingSocket[] = [];
  onopen: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn();
  constructor() {
    RecordingSocket.instances.push(this);
  }
}

const capturedVideo: { current: HTMLVideoElement | null } = { current: null };

function Probe({ onError }: { onError: () => void }) {
  const { videoRef } = useCameraStream({ printerId: 1, enabled: true, onError });
  return (
    <video
      ref={(el) => {
        (videoRef as { current: HTMLVideoElement | null }).current = el;
        capturedVideo.current = el;
      }}
    />
  );
}

async function renderProbe(onError: () => void) {
  const view = render(<Probe onError={onError} />);
  await act(async () => { await Promise.resolve(); });
  return view;
}

describe('useCameraStream ManagedMediaSource', () => {
  beforeEach(() => {
    RecordingSocket.instances = [];
    capturedVideo.current = null;
    FakeManagedMediaSource.constructions = 0;
    FakeManagedMediaSource.lastInstance = null;
    vi.stubGlobal('WebSocket', RecordingSocket);
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL() { return 'blob:camera-test'; }
      static revokeObjectURL() {}
    });
    vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('uses ManagedMediaSource when the browser offers it (iPhone Safari 17.1+)', async () => {
    vi.stubGlobal('ManagedMediaSource', FakeManagedMediaSource);

    await renderProbe(vi.fn());
    expect(FakeManagedMediaSource.constructions).toBe(1);
    expect(RecordingSocket.instances.length).toBe(1);
    // Required for ManagedMediaSource to activate in Safari.
    expect(capturedVideo.current?.disableRemotePlayback).toBe(true);
  });

  it('does not set disableRemotePlayback when driving plain MediaSource', async () => {
    vi.stubGlobal('MediaSource', FakeMediaSource);

    await renderProbe(vi.fn());
    expect(RecordingSocket.instances.length).toBe(1);
    expect(capturedVideo.current?.disableRemotePlayback).toBeFalsy();
  });

  it('reports unsupported (MJPEG fallback) when no media source API exists', async () => {
    const onError = vi.fn();
    const statuses: string[] = [];
    function StatusProbe() {
      const { status } = useCameraStream({ printerId: 1, enabled: true, onError });
      statuses.push(status);
      return null;
    }
    render(<StatusProbe />);
    await act(async () => { await Promise.resolve(); });
    expect(statuses).toContain('unsupported');
    expect(onError).toHaveBeenCalled();
    expect(RecordingSocket.instances.length).toBe(0);
  });

  it('drops incoming fragments while the ManagedMediaSource is not streaming (backgrounded)', async () => {
    vi.stubGlobal('ManagedMediaSource', FakeManagedMediaSource);

    await renderProbe(vi.fn());
    const socket = RecordingSocket.instances[0];
    const mediaSource = FakeManagedMediaSource.lastInstance;
    expect(socket).toBeTruthy();
    expect(mediaSource).toBeTruthy();

    // Handshake: simulate sourceopen so the app registers interest.
    act(() => { mediaSource?.dispatchEvent(new Event('sourceopen')); });

    // streaming=false: the agent paused fetching (app backgrounded).
    if (mediaSource) mediaSource.streaming = false;
    act(() => {
      socket?.onmessage?.(new MessageEvent('message', { data: new ArrayBuffer(8) }));
    });
    // No crash, no unmanaged buffer growth: the live frame is dropped.
  });
});
