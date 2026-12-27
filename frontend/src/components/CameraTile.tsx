import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import type { LiveviewCamera, QueuePreheat } from '../api/client';

/** What a tile needs of the preheat stage: the kiosk feed sends no job name. */
export type CameraTilePreheat = Pick<QueuePreheat, 'stage' | 'soak_seconds' | 'soak_ends_at'> & {
  job_name?: string | null;
};
import { formatCountdown, useSoakSecondsLeft } from '../utils/queuePreheat';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Box, Flame, RectangleHorizontal, VideoOff, WifiOff } from 'lucide-react';
import { getAuthToken, withStreamToken } from '../api/client';
import { formatDuration, formatETA, type TimeFormat } from '../utils/date';
import { useStreamImgRef } from '../hooks/useStreamImgRef';
import { useFrozenFrame } from '../hooks/useFrozenFrame';
import { useCameraViewerId } from '../hooks/useCameraViewerId';
import { isSideways, useSidewaysBox } from '../hooks/useSidewaysBox';
import { useCameraSwitching } from '../hooks/useLiveviewCamera';
import { CameraSwitchingOverlay, LiveCameraLabel } from './CameraSwitch';

export type CameraTileMode = 'live' | 'snapshot' | 'paused';
export type CameraTileStatusMode = 'off' | 'compact' | 'full';

/** The heater readings a tile shows in the full overlay (#3479). */
export interface CameraTileTemperatures {
  nozzle?: number;
  nozzle_2?: number;
  bed?: number;
  chamber?: number;
}

interface CameraTileProps {
  printerId: number;
  printerName: string;
  cameraRotation?: number;
  mode: CameraTileMode;
  snapshotIntervalMs: number;
  connected: boolean;
  onClick?: () => void;
  // Optional status overlay — wired by CameraWall from the shared
  // ['printerStatus', id] query. All optional so existing tests don't break.
  statusMode?: CameraTileStatusMode;
  printerState?: string | null;
  progress?: number | null;
  remainingMin?: number | null;
  layerNum?: number | null;
  totalLayers?: number | null;
  printName?: string | null;
  hmsErrorCount?: number;
  // A queue job heating the printer before it is sent (#3839).
  queuePreheat?: CameraTilePreheat | null;
  // Full overlay only (#3479): the heaters, on every connected tile, and the
  // finish time beside the time left while printing.
  temperatures?: CameraTileTemperatures | null;
  timeFormat?: TimeFormat;
  // Chamber / BirdsEye (#3870): which camera is live, named on the tile.
  cameras?: LiveviewCamera[];
  activeCamera?: LiveviewCamera | null;
  externalCamera?: boolean;
}

// Tiles render lighter than EmbeddedCameraViewer's full window: lower fps,
// no drag/resize/zoom shell, and snapshot fallback when off-cap. The server
// still does the MJPEG fan-out, so per-tile cost is one TLS pull on the wire.
const LIVE_FPS = 8;
const LIVE_RENEWAL_MS = 60_000;
// Between closing the old stream and opening the new one: a USB camera serves
// one reader, and the old ffmpeg must let go of the device first.
const RENEWAL_GAP_MS = 200;
// A renewal that failed is tried once more after this.
const RENEWAL_RETRY_MS = 5_000;
// A renewal with no frame by then has failed too: a snapshot camera that is
// down keeps its stream open without one, and the img fires no event at all.
const RENEWAL_FIRST_FRAME_MS = 15_000;
// After a camera switch the backend restarts the camera, and a snapshot asked
// for meanwhile can fail (503) for a moment: retried this often, this soon,
// with the last picture kept up meanwhile (#3870).
const SWITCH_SNAPSHOT_RETRIES = 3;
const SWITCH_SNAPSHOT_RETRY_MS = 1_500;

type StatusBucket = 'printing' | 'paused' | 'finished' | 'error' | 'idle' | 'preheating' | 'heatSoak';

function classifyState(
  state: string | null | undefined,
  hmsErrorCount: number,
  queuePreheat: CameraTilePreheat | null = null,
): StatusBucket {
  if (hmsErrorCount > 0) return 'error';
  // A queue job heating the printer for its upload (#3839), in place of the
  // finished print before it.
  if (queuePreheat && state !== 'RUNNING' && state !== 'PAUSE') {
    return queuePreheat.stage === 'soak' ? 'heatSoak' : 'preheating';
  }
  switch (state) {
    case 'RUNNING':
      return 'printing';
    case 'PAUSE':
      return 'paused';
    case 'FINISH':
    case 'FAILED':
      return 'finished';
    default:
      return 'idle';
  }
}

const BUCKET_CHIP_CLASS: Record<StatusBucket, string> = {
  printing: 'bg-bambu-green/85 text-black',
  paused: 'bg-amber-500/85 text-black',
  finished: 'bg-sky-500/80 text-white',
  error: 'bg-red-500/85 text-white',
  idle: 'bg-bambu-dark-tertiary/80 text-bambu-gray',
  preheating: 'bg-orange-500/85 text-black',
  heatSoak: 'bg-orange-500/85 text-black',
};

export function CameraTile({
  printerId,
  printerName,
  cameraRotation = 0,
  mode,
  snapshotIntervalMs,
  connected,
  onClick,
  statusMode = 'off',
  printerState = null,
  progress = null,
  remainingMin = null,
  layerNum = null,
  totalLayers = null,
  printName = null,
  hmsErrorCount = 0,
  queuePreheat = null,
  temperatures = null,
  timeFormat = 'system',
  cameras,
  activeCamera = null,
  externalCamera = false,
}: CameraTileProps) {
  const { t } = useTranslation();
  const [bust, setBust] = useState(0);
  const [errored, setErrored] = useState(false);
  // The old stream is closed and the new one not yet due: the img renders with
  // no src (removing it closes the connection), so no re-render reopens it early.
  const [reopening, setReopening] = useState(false);
  const lastModeRef = useRef<CameraTileMode>(mode);
  // Every img this tile drops (leaving live mode, a renewal, unmounting) has
  // its stream closed; the /camera/stop sent on leaving live mode is skipped
  // while a dropped img still holds it.
  const imgRef = useRef<HTMLImageElement | null>(null);
  // On its stream and its /camera/stop: the stop ends this tile's stream only.
  const viewerId = useCameraViewerId();
  // 'renewed': the current img is a renewal not yet showing a frame; 'retried':
  // it is the one retry of a renewal that failed.
  const renewalRef = useRef<'none' | 'renewed' | 'retried'>('none');
  // A failed snapshot is retried once at the next refresh: the server answers
  // 503 while a live view of this printer is still starting (it will not take
  // the camera from that viewer). Not more: each failed camera img re-mints the
  // page's stream token.
  const snapshotRetriedRef = useRef(false);
  // Quick retries left for the snapshots right after a camera switch (#3870).
  const switchRetriesRef = useRef(0);
  const switchRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // The current snapshot img failed: hidden, not a broken-image icon, until
  // one loads.
  const [snapshotBroken, setSnapshotBroken] = useState(false);
  const renewalTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const firstFrameTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // The last frame, shown over the tile while a renewal reopens the stream (#3837).
  const { canvasRef: frozenRef, frozen, freeze, release: releaseFrozen } = useFrozenFrame();

  // Tell the backend to release its MJPEG transcoder when this tile stops
  // being live — either by unmounting or by transitioning to snapshot/paused.
  // EmbeddedCameraViewer uses the same /camera/stop with keepalive on unmount.
  useEffect(() => {
    const wasLive = lastModeRef.current === 'live';
    const isLive = mode === 'live';
    lastModeRef.current = mode;
    if (wasLive && !isLive) {
      const headers: Record<string, string> = {};
      const token = getAuthToken();
      if (token) headers['Authorization'] = `Bearer ${token}`;
      fetch(`/api/v1/printers/${printerId}/camera/stop?viewer=${viewerId}`, {
        method: 'POST',
        keepalive: true,
        headers,
      }).catch(() => {});
    }
    setErrored(false);
    snapshotRetriedRef.current = false;
    switchRetriesRef.current = 0;
    setSnapshotBroken(false);
    setBust((b) => b + 1);
  }, [mode, printerId, viewerId]);

  useEffect(
    () => () => {
      if (switchRetryTimerRef.current !== null) clearTimeout(switchRetryTimerRef.current);
      switchRetryTimerRef.current = null;
    },
    [mode],
  );

  useEffect(() => {
    return () => {
      if (lastModeRef.current === 'live') {
        const headers: Record<string, string> = {};
        const token = getAuthToken();
        if (token) headers['Authorization'] = `Bearer ${token}`;
        fetch(`/api/v1/printers/${printerId}/camera/stop?viewer=${viewerId}`, {
          method: 'POST',
          keepalive: true,
          headers,
        }).catch(() => {});
      }
    };
  }, [printerId, viewerId]);

  useEffect(() => {
    if (mode !== 'snapshot') return;
    const interval = setInterval(() => setBust((b) => b + 1), snapshotIntervalMs);
    return () => clearInterval(interval);
  }, [mode, snapshotIntervalMs]);

  // A stream the server ended (its re-check, the camera dropping) fires no img
  // event: the tile would keep its last frame. Renew it, closing the old
  // connection first (a detached img keeps it open). No /camera/stop: other
  // viewers of the printer share the stream. Not in a hidden page, where the
  // stream token is not refreshed. A tile showing no signal is left alone:
  // each failed camera img makes the app re-mint the stream token and
  // reconnect every camera on the page.
  //
  // Built once: they only use refs and state setters, and call each other.
  const { clearFirstFrameTimer, streamFailed, reopenAfter } = useMemo(() => {
    const clearFirstFrameTimer = () => {
      if (firstFrameTimerRef.current !== null) clearTimeout(firstFrameTimerRef.current);
      firstFrameTimerRef.current = null;
    };

    // The stream failed (an error, or a renewal with no frame in time): a
    // renewal is retried once, anything else shows no signal.
    const streamFailed = () => {
      clearFirstFrameTimer();
      releaseFrozen();
      if (renewalRef.current === 'renewed') {
        renewalRef.current = 'retried';
        reopenAfter(RENEWAL_RETRY_MS);
        return;
      }
      renewalRef.current = 'none';
      setErrored(true);
    };

    const reopenAfter = (ms: number) => {
      // Closed now, not at the next render: React may batch this with the reopen.
      imgRef.current?.removeAttribute('src');
      setReopening(true);
      if (renewalTimerRef.current !== null) clearTimeout(renewalTimerRef.current);
      renewalTimerRef.current = setTimeout(() => {
        renewalTimerRef.current = null;
        setReopening(false);
        setBust((b) => b + 1);
        clearFirstFrameTimer();
        // A hidden page does not load a lazy img: that time does not count.
        const deadline = () => {
          if (document.hidden) {
            firstFrameTimerRef.current = setTimeout(deadline, RENEWAL_FIRST_FRAME_MS);
            return;
          }
          streamFailed();
        };
        firstFrameTimerRef.current = setTimeout(deadline, RENEWAL_FIRST_FRAME_MS);
      }, ms);
    };

    return { clearFirstFrameTimer, streamFailed, reopenAfter };
  }, [releaseFrozen]);

  useEffect(() => {
    renewalRef.current = 'none';
    if (mode !== 'live' || !connected) return;
    const interval = setInterval(() => {
      if (document.hidden || !imgRef.current || renewalTimerRef.current !== null) return;
      renewalRef.current = 'renewed';
      // Before the close: a closed img has no frame left to copy.
      freeze(imgRef.current);
      reopenAfter(RENEWAL_GAP_MS);
    }, LIVE_RENEWAL_MS);
    return () => {
      clearInterval(interval);
      if (renewalTimerRef.current !== null) clearTimeout(renewalTimerRef.current);
      renewalTimerRef.current = null;
      clearFirstFrameTimer();
      setReopening(false);
      releaseFrozen();
    };
  }, [mode, connected, reopenAfter, clearFirstFrameTimer, freeze, releaseFrozen]);

  // A confirmed camera switch (#3870): the backend restarted the stream with
  // the other camera. A live tile reopens it as a renewal would (no frame of
  // the old camera kept), so the new camera's first frame fires load; a
  // snapshot tile takes its next snapshot now.
  const { switchingTo, elsewhere, frameShown } = useCameraSwitching(printerId, activeCamera, () => {
    if (mode === 'live' && connected && !errored) {
      renewalRef.current = 'renewed';
      reopenAfter(RENEWAL_GAP_MS);
    } else if (mode === 'snapshot') {
      // The picture stays up until the new camera's snapshot loads.
      freeze(imgRef.current);
      switchRetriesRef.current = SWITCH_SNAPSHOT_RETRIES;
      setBust((b) => b + 1);
    }
    // A paused tile shows no video: nothing to say about a switch (#3870).
  }, mode !== 'paused', externalCamera);

  const liveUrl = withStreamToken(
    `/api/v1/printers/${printerId}/camera/stream?fps=${LIVE_FPS}&t=${bust}&viewer=${viewerId}`,
  );
  const snapshotUrl = withStreamToken(
    `/api/v1/printers/${printerId}/camera/snapshot?t=${bust}`,
  );
  // The img gets its src from here, at commit, never from a prop (#3431).
  const attachImg = useStreamImgRef(imgRef, reopening ? undefined : mode === 'live' ? liveUrl : snapshotUrl);

  // A kiosk wall passes no onClick — there is no pointer at a TV, and the page
  // is authenticated by a token that cannot open the single-camera view. Render
  // the tile as plain, non-focusable content rather than a button that looks
  // clickable and then does nothing.
  const interactive = onClick != null;

  // A sideways camera is laid out at the tile's sides swapped and centred, or
  // the rotated picture is cut off at the tile's top and bottom (#3362).
  // One ref for either root: the tile is a button when it can be clicked.
  const tileRef = useRef<HTMLDivElement & HTMLButtonElement>(null);
  const sideways = isSideways(cameraRotation);
  const tile = useSidewaysBox(tileRef, sideways);
  const imgStyle: CSSProperties | undefined =
    sideways && tile
      ? {
          position: 'absolute',
          left: '50%',
          top: '50%',
          width: tile.height,
          height: tile.width,
          maxWidth: 'none',
          transform: `translate(-50%, -50%) rotate(${cameraRotation}deg)`,
        }
      : cameraRotation
        ? { transform: `rotate(${cameraRotation}deg)` }
        : undefined;

  const bucket = classifyState(printerState, hmsErrorCount, queuePreheat);
  const isPreheat = bucket === 'preheating' || bucket === 'heatSoak';
  const soakLeft = useSoakSecondsLeft(isPreheat ? queuePreheat : null);
  // Hide chip for idle to keep cold walls clean; always show when something
  // is happening (printing/paused/finished/error).
  const showChip = connected && statusMode !== 'off' && bucket !== 'idle';
  const isPrintingOrPaused = bucket === 'printing' || bucket === 'paused';
  const showInfoStrip = connected && statusMode === 'full' && (isPrintingOrPaused || isPreheat);
  const fileLabel = isPreheat ? (queuePreheat?.job_name ?? null) : (printName ?? null);
  const progressPct = progress != null ? Math.round(progress) : null;
  const hasLayers = layerNum != null && totalLayers != null && totalLayers > 0;
  const hasRemaining = remainingMin != null && remainingMin > 0;
  // Heaters a printer has no sensor for are absent from its status, not 0.
  const showTemps = connected && statusMode === 'full' && temperatures != null;
  const nozzleTemps = [temperatures?.nozzle, temperatures?.nozzle_2].filter(
    (v): v is number => v != null,
  );

  const rootClass = `group relative aspect-video w-full overflow-hidden rounded-lg border border-bambu-dark-tertiary bg-black text-left ${
    interactive ? 'focus:outline-none focus:ring-2 focus:ring-bambu-green' : 'cursor-default'
  }`;

  const content = (
    <>
      {!connected || mode === 'paused' ? (
        <div className="absolute inset-0 flex items-center justify-center bg-bambu-dark/60">
          {connected ? (
            <VideoOff className="h-8 w-8 text-bambu-gray/70" aria-hidden="true" />
          ) : (
            <WifiOff className="h-8 w-8 text-bambu-gray/70" aria-hidden="true" />
          )}
        </div>
      ) : errored ? (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-1 bg-black/80 text-bambu-gray">
          <VideoOff className="h-7 w-7" aria-hidden="true" />
          <span className="text-xs">{t('printers.camWall.noSignal')}</span>
        </div>
      ) : (
        <>
        <img
          ref={attachImg}
          key={`${mode}-${bust}`}
          alt={printerName}
          draggable={false}
          loading="lazy"
          className={`h-full w-full select-none object-contain ${snapshotBroken ? 'opacity-0' : ''}`}
          style={imgStyle}
          onLoad={() => {
            frameShown();
            clearFirstFrameTimer();
            releaseFrozen();
            renewalRef.current = 'none';
            snapshotRetriedRef.current = false;
            switchRetriesRef.current = 0;
            setSnapshotBroken(false);
          }}
          onError={(e) => {
            // An img with an empty or missing src is closed, not failed.
            if (!e.currentTarget.getAttribute('src')) return;
            if (mode === 'snapshot' && switchRetriesRef.current > 0) {
              // The camera is restarting after a switch: again shortly.
              switchRetriesRef.current -= 1;
              setSnapshotBroken(true);
              if (switchRetryTimerRef.current !== null) clearTimeout(switchRetryTimerRef.current);
              switchRetryTimerRef.current = setTimeout(() => {
                switchRetryTimerRef.current = null;
                setBust((b) => b + 1);
              }, SWITCH_SNAPSHOT_RETRY_MS);
              return;
            }
            if (mode === 'snapshot' && !snapshotRetriedRef.current) {
              snapshotRetriedRef.current = true;
              setSnapshotBroken(true);
              return;
            }
            streamFailed();
          }}
        />
        <canvas
          ref={frozenRef}
          hidden={!frozen}
          aria-hidden="true"
          className="absolute inset-0 h-full w-full select-none object-contain"
          style={imgStyle}
        />
        {switchingTo && <CameraSwitchingOverlay camera={switchingTo} elsewhere={elsewhere} compact />}
        </>
      )}

      {/* Status chip and live camera (top-left) */}
      <div className="absolute left-2 top-2 flex items-center gap-1">
      {showChip && (
        <span
          className={`flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${BUCKET_CHIP_CLASS[bucket]}`}
        >
          {hmsErrorCount > 0 && (
            <AlertTriangle
              className="h-3 w-3"
              aria-hidden="true"
            />
          )}
          <span>{t(`printers.status.${bucket}`)}</span>
        </span>
      )}
      <LiveCameraLabel
        status={{ connected, cameras, active_camera: activeCamera }}
        externalCamera={externalCamera}
        className=""
      />
      </div>

      {/* Mode indicator (top-right) */}
      <span
        className={`absolute right-2 top-2 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
          mode === 'live'
            ? 'bg-red-500/80 text-white'
            : mode === 'snapshot'
              ? 'bg-amber-500/70 text-black'
              : 'bg-bambu-dark-tertiary/70 text-bambu-gray'
        }`}
      >
        {mode === 'live'
          ? t('printers.camWall.live')
          : mode === 'snapshot'
            ? t('printers.camWall.snap')
            : t('printers.camWall.off')}
      </span>

      {/* Bottom overlay: name + (when full) print info */}
      <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/85 via-black/55 to-transparent px-2 pb-1.5 pt-3 text-white">
        {showInfoStrip && (
          <div className="mb-0.5 space-y-0.5 text-[11px] leading-tight text-white/90">
            {fileLabel && (
              <div className="truncate" title={fileLabel}>
                {fileLabel}
              </div>
            )}
            {isPreheat && soakLeft != null && (
              <div className="text-orange-300" data-testid="camwall-soak-left">
                {t('printers.queuePreheat.soakLeft', { time: formatCountdown(soakLeft) })}
              </div>
            )}
            <div className={`flex flex-wrap items-center gap-x-2 gap-y-0.5 text-bambu-gray ${isPreheat ? 'hidden' : ''}`}>
              {progressPct != null && (
                <span className="font-semibold text-white">{progressPct}%</span>
              )}
              {hasLayers && (
                <span>
                  {t('printers.camWall.layer', {
                    cur: layerNum,
                    total: totalLayers,
                  })}
                </span>
              )}
              {hasRemaining && (
                <span>
                  {t('printers.camWall.timeLeft', {
                    time: formatDuration((remainingMin ?? 0) * 60),
                  })}
                </span>
              )}
              {/* A paused print has no finish time: it moves with the pause. */}
              {hasRemaining && bucket === 'printing' && (
                <span>
                  {t('printers.camWall.eta', { time: formatETA(remainingMin ?? 0, timeFormat, t) })}
                </span>
              )}
            </div>
          </div>
        )}
        {showTemps && (
          <div className="mb-0.5 flex flex-wrap items-center gap-x-2 text-[11px] leading-tight text-bambu-gray">
            {nozzleTemps.length > 0 && (
              <span className="flex items-center gap-0.5" title={t('printers.temperatures.nozzle')}>
                <Flame className="h-3 w-3" aria-label={t('printers.temperatures.nozzle')} />
                {nozzleTemps.map((v) => `${Math.round(v)}°`).join(' / ')}
              </span>
            )}
            {temperatures?.bed != null && (
              <span className="flex items-center gap-0.5" title={t('printers.temperatures.bed')}>
                <RectangleHorizontal className="h-3 w-3" aria-label={t('printers.temperatures.bed')} />
                {Math.round(temperatures.bed)}°
              </span>
            )}
            {temperatures?.chamber != null && (
              <span className="flex items-center gap-0.5" title={t('printers.temperatures.chamber')}>
                <Box className="h-3 w-3" aria-label={t('printers.temperatures.chamber')} />
                {Math.round(temperatures.chamber)}°
              </span>
            )}
          </div>
        )}
        <span className="block truncate text-xs font-medium">{printerName}</span>
      </div>
    </>
  );

  if (!interactive) {
    return (
      <div ref={tileRef} className={rootClass} title={printerName}>
        {content}
      </div>
    );
  }

  return (
    <button ref={tileRef} type="button" onClick={onClick} className={rootClass} title={printerName}>
      {content}
    </button>
  );
}
