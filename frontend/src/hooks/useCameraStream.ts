import { useEffect, useRef, useState, useCallback } from 'react';
import { getStreamToken } from '../api/client';

// go2rtc's own reference player (www/video-rtc.js) tries these, in order,
// via MediaSource.isTypeSupported() and sends whichever match as the `value`
// of the MSE handshake. Bambu cameras are video-only (no mic), so this list
// only needs video codecs — go2rtc negotiates down to whichever the printer's
// H.264 stream actually is.
const CANDIDATE_CODECS = [
  'avc1.640029', // H.264 High 4.1
  'avc1.64002A', // H.264 High 4.2
  'avc1.640033', // H.264 High 5.1
  'avc1.4D4029', // H.264 Main 4.1 (some P1/A1-adjacent firmware)
  'hvc1.1.6.L153.B0', // H.265 main 5.1
];

export type CameraStreamStatus = 'idle' | 'connecting' | 'playing' | 'error' | 'unsupported';

// Safari on iPhone exposes ManagedMediaSource instead of MediaSource (WebKit
// shipped it with iOS 17.1; iPad/Mac got it in Safari 17.0). It manages its
// own buffer eviction and asks the page to pause fetching via the streaming
// property while the app is backgrounded — better for battery than plain
// MSE, and without it iPhones get no MSE camera path at all. Plain
// MediaSource stays the constructor everywhere else. Feature detection only:
// the JS syntax baseline remains Safari 16.0.
interface MediaSourceFactory {
  new (): MediaSource & { streaming?: boolean };
  isTypeSupported(type: string): boolean;
}

function getMediaSourceCtor(): MediaSourceFactory | null {
  const w = window as unknown as { ManagedMediaSource?: MediaSourceFactory; MediaSource?: MediaSourceFactory };
  return w.ManagedMediaSource ?? w.MediaSource ?? null;
}

function isManagedMediaSourceCtor(ctor: MediaSourceFactory): boolean {
  const w = window as unknown as { ManagedMediaSource?: MediaSourceFactory };
  return w.ManagedMediaSource === ctor;
}

// A dropped socket is usually transient (Wi-Fi ↔ LTE handover, standby
// resume, proxy hiccup), so retry with backoff before reporting an error —
// the viewer treats 'error' as "fall back to MJPEG permanently", and one
// network blip must not cost the session the efficient H.264 path.
const RETRY_DELAYS_MS = [2000, 4000, 8000];

interface UseCameraStreamOptions {
  printerId: number;
  enabled: boolean;
  onError?: () => void;
  onPlaying?: () => void;
}

interface UseCameraStreamResult {
  videoRef: React.RefObject<HTMLVideoElement | null>;
  status: CameraStreamStatus;
  reconnect: () => void;
}

/**
 * MSE (fMP4-over-WebSocket) camera player, speaking go2rtc's own protocol
 * directly against PrintOps's `/camera/mse` proxy — see
 * backend/app/api/routes/camera.py::camera_mse_stream for the wire format
 * (JSON handshake, then binary fMP4 fragments) and why it's proxied rather
 * than pointed at go2rtc.
 *
 * This is the primary player; callers should fall back to the existing
 * MJPEG `<img>` path when `status` settles on 'unsupported' or 'error' —
 * see EmbeddedCameraViewer.tsx. Kept intentionally minimal (no WebRTC/HLS
 * negotiation, no audio) since Bambu cameras are video-only and this is
 * meant to sit behind an existing, working fallback rather than replace it
 * outright.
 */
export function useCameraStream({ printerId, enabled, onError, onPlaying }: UseCameraStreamOptions): UseCameraStreamResult {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [status, setStatus] = useState<CameraStreamStatus>('idle');
  const wsRef = useRef<WebSocket | null>(null);
  const mediaSourceRef = useRef<MediaSource | null>(null);
  const generationRef = useRef(0);
  const attemptsRef = useRef(0);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [retryKey, setRetryKey] = useState(0);

  const reconnect = useCallback(() => {
    // A user-triggered reconnect (refresh button) is a fresh start — don't
    // let earlier transient failures eat into the backoff budget.
    attemptsRef.current = 0;
    setRetryKey((k) => k + 1);
  }, []);

  // Retries carry across retryKey bumps (they drive those bumps), but a new
  // printer or a disabled period starts fresh.
  useEffect(() => {
    attemptsRef.current = 0;
  }, [printerId, enabled]);

  useEffect(() => {
    if (!enabled) {
      setStatus('idle');
      return;
    }

    if (!('MediaSource' in window) && !('ManagedMediaSource' in window)) {
      setStatus('unsupported');
      onError?.();
      return;
    }

    const MediaSourceCtor = getMediaSourceCtor();
    if (!MediaSourceCtor) {
      setStatus('unsupported');
      onError?.();
      return;
    }
    const managed = isManagedMediaSourceCtor(MediaSourceCtor);

    const generation = ++generationRef.current;
    const video = videoRef.current;
    if (!video) {
      setStatus('error');
      return;
    }

    setStatus('connecting');

    const ms = new MediaSourceCtor();
    mediaSourceRef.current = ms;
    // ManagedMediaSource only starts streaming when remote playback is
    // explicitly disabled (or an AirPlay alternative exists) — without this
    // sourceopen never fires on iOS.
    if (managed) video.disableRemotePlayback = true;
    const objectUrl = URL.createObjectURL(ms);
    video.src = objectUrl;
    // While the agent says it is not streaming (backgrounded app), drop live
    // fragments instead of buffering them — this is a live view.
    const canAppend = () => !managed || ms.streaming !== false;

    let sourceBuffer: SourceBuffer | null = null;
    // Chunks that arrive while the SourceBuffer is mid-append get queued
    // here and flushed on 'updateend' — appendBuffer() throws if called
    // while updating=true, and network frames don't wait for us.
    const pending: ArrayBuffer[] = [];

    const flushPending = () => {
      if (!sourceBuffer || sourceBuffer.updating || pending.length === 0) return;
      const chunk = pending.shift();
      if (chunk) {
        try {
          sourceBuffer.appendBuffer(chunk);
        } catch {
          // SourceBuffer in an unusable state (e.g. video element torn
          // down mid-append) — let the outer error handling take over.
        }
      }
    };

    const token = getStreamToken();
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const tokenParam = token ? `?token=${encodeURIComponent(token)}` : '';
    const ws = new WebSocket(`${proto}//${window.location.host}/api/v1/printers/${printerId}/camera/mse${tokenParam}`);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;

    // The first failure (error or close) drives the backoff; browsers often
    // fire both events for one dropped connection, and each must count once.
    let failureHandled = false;
    const handleFailure = () => {
      if (failureHandled) return;
      failureHandled = true;
      const delayIndex = attemptsRef.current;
      attemptsRef.current += 1;
      if (delayIndex >= RETRY_DELAYS_MS.length) {
        setStatus('error');
        onError?.();
        return;
      }
      setStatus('connecting');
      retryTimerRef.current = setTimeout(() => {
        retryTimerRef.current = null;
        setRetryKey((k) => k + 1);
      }, RETRY_DELAYS_MS[delayIndex]);
    };

    const supportedCodecs = CANDIDATE_CODECS.filter((c) =>
      MediaSourceCtor.isTypeSupported(`video/mp4; codecs="${c}"`)
    ).join();

    ws.onopen = () => {
      if (generationRef.current !== generation) return;
      // MediaSource might already be open by the time the socket connects;
      // if not, sourceopen (below) sends the handshake instead.
      if (ms.readyState === 'open') {
        ws.send(JSON.stringify({ type: 'mse', value: supportedCodecs }));
      }
    };

    ms.addEventListener('sourceopen', () => {
      if (generationRef.current !== generation) return;
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'mse', value: supportedCodecs }));
      }
    });

    ws.onmessage = (ev) => {
      if (generationRef.current !== generation) return;

      if (typeof ev.data === 'string') {
        let msg: { type?: string; value?: string };
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (msg.type === 'mse' && msg.value) {
          try {
            sourceBuffer = ms.addSourceBuffer(msg.value);
            sourceBuffer.mode = 'segments';
            sourceBuffer.addEventListener('updateend', () => {
              flushPending();
              // Trim the buffered window so memory doesn't grow unbounded
              // on a live stream that's never seeked backward.
              if (sourceBuffer && !sourceBuffer.updating && sourceBuffer.buffered.length) {
                const end = sourceBuffer.buffered.end(sourceBuffer.buffered.length - 1);
                const start = sourceBuffer.buffered.start(0);
                if (end - start > 10) {
                  try {
                    sourceBuffer.remove(start, end - 5);
                  } catch {
                    // Ignore — not fatal, just means the buffer keeps growing.
                  }
                }
              }
            });
            video.play().catch(() => {
              // Autoplay can be blocked before user interaction; the
              // viewer's own play button (if any) / user gesture recovers
              // this. Not a stream error.
            });
            setStatus('playing');
            attemptsRef.current = 0;
            onPlaying?.();
          } catch {
            setStatus('error');
            onError?.();
          }
        } else if (msg.type === 'error') {
          setStatus('error');
          onError?.();
        }
        return;
      }

      // Binary frame: an fMP4 init segment or media fragment.
      const chunk = ev.data as ArrayBuffer;
      if (!canAppend()) {
        // ManagedMediaSource paused fetching (e.g. backgrounded iOS app).
        return;
      }
      if (!sourceBuffer) {
        // Handshake reply hasn't landed yet (shouldn't normally happen —
        // go2rtc replies before sending data) — drop rather than crash.
        return;
      }
      if (sourceBuffer.updating || pending.length > 0) {
        pending.push(chunk);
      } else {
        try {
          sourceBuffer.appendBuffer(chunk);
        } catch {
          pending.push(chunk);
        }
      }
    };

    ws.onerror = () => {
      if (generationRef.current !== generation) return;
      handleFailure();
    };

    ws.onclose = () => {
      // A deliberate close (unmount, reconnect(), dep change) bumps
      // generationRef in the cleanup below *before* the browser fires this
      // event, so reaching here means the socket dropped unexpectedly.
      if (generationRef.current !== generation) return;
      handleFailure();
    };

    return () => {
      generationRef.current += 1;
      try {
        ws.close();
      } catch {
        // Already closed.
      }
      if (retryTimerRef.current) {
        clearTimeout(retryTimerRef.current);
        retryTimerRef.current = null;
      }
      wsRef.current = null;
      if (ms.readyState === 'open') {
        try {
          ms.endOfStream();
        } catch {
          // MediaSource already detached from the video element.
        }
      }
      mediaSourceRef.current = null;
      URL.revokeObjectURL(objectUrl);
      if (video) {
        video.removeAttribute('src');
        video.load();
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [printerId, enabled, retryKey]);

  return { videoRef, status, reconnect };
}
