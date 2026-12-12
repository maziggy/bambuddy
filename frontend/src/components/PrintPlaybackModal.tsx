import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Box, LoaderCircle, Pause, Play, RotateCcw } from 'lucide-react';
import { usePrintPlaybackText } from '../i18n/usePrintPlaybackText';
import { getAuthToken } from '../api/client';
import { usePreviewFullscreen } from '../hooks/usePreviewFullscreen';
import { liveLayerBounds, type PrintPlayback } from '../lib/printPlayback';
import type { PlaybackRequest, PlaybackResult } from '../lib/printPlayback.worker';
import { getPrintPlaybackLimit } from '../lib/printPlaybackLimits';
import { isLiveTelemetryFresh, type LivePrintPlayback } from '../lib/printPlaybackTimeline';
import type { LayerDetail } from '../lib/vendor/toolpathRenderer.js';
import { GcodeToolpathViewer } from './GcodeToolpathViewer';
import type { PlaybackControls } from '../hooks/usePrintPlaybackScene';
import { PreviewModalShell } from './PreviewModalShell';
import { FloatingPrintWindow } from './FloatingPrintWindow';

export type { LivePrintPlayback } from '../lib/printPlaybackTimeline';

const LAYER_DETAIL_OPTIONS = ['layers', 'smooth', 'auto'] as const satisfies readonly LayerDetail[];
const LAYER_DETAIL_KEY = 'print-playback-layer-detail';

type Props = {
  url: string | null;
  awaitingSource?: boolean;
  title: string;
  onClose: () => void;
  front?: boolean;
  onFocus?: () => void;
} & ({ live: LivePrintPlayback; printerId: number } | { live?: undefined; printerId?: undefined });

export default function PrintPlaybackModal({ url, awaitingSource, title, live, printerId, onClose, front, onFocus }: Props) {
  const playbackText = usePrintPlaybackText();
  const fullscreen = usePreviewFullscreen();
  const slider = useRef<HTMLInputElement>(null);
  const controller: PlaybackControls['controller'] = useRef(null);
  const [limit] = useState(getPrintPlaybackLimit);
  const [path, setPath] = useState<PrintPlayback>();
  const [error, setError] = useState<string>();
  const [playing, setPlaying] = useState(!live);
  const [speed, setSpeed] = useState(20);
  const [minimized, setMinimized] = useState(false);
  const [layerDetail, setLayerDetail] = useState<LayerDetail>(() => {
    const saved = localStorage.getItem(LAYER_DETAIL_KEY);
    return LAYER_DETAIL_OPTIONS.find((option) => option === saved) ?? 'auto';
  });
  const playback = useRef({ live, playing, speed, minimized, layerDetail });
  const onCompleted = useCallback(() => setPlaying(false), []);
  const onWebglError = useCallback(() => setError('webgl'), []);
  const playbackControls = useMemo(() => ({ current: playback, controller, slider, onCompleted }), [onCompleted]);

  useEffect(() => {
    playback.current = { live, playing, speed, minimized, layerDetail };
    controller.current?.wake();
  }, [live, playing, speed, minimized, layerDetail]);

  useEffect(() => {
    if (!url) return;
    const worker = new Worker(new URL('../lib/printPlayback.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = ({ data }: MessageEvent<PlaybackResult>) => {
      worker.terminate();
      if ('path' in data) setPath(data.path);
      else setError(data.error);
    };
    worker.onerror = () => {
      worker.terminate();
      setError('worker');
    };
    worker.postMessage({ url, token: getAuthToken(), limit } satisfies PlaybackRequest);
    return () => worker.terminate();
  }, [url, limit]);

  const waitingForLayer = live && path && !live.layer && live.state !== 'ended' && live.state !== 'finished';
  const unmatchedLayers = live && path && (path.layers.length < 2 || live.layer > 0 && !liveLayerBounds(path, live.layer, live.total));
  const unavailable = !url && !awaitingSource;
  const errorText = error === 'file-limit' ? playbackText.fileLimit(limit.mib)
    : error === 'move-limit' ? playbackText.moveLimit(limit.moves)
    : error === 'webgl' ? playbackText.webgl : playbackText.unavailable;

  const liveStatus = live && (live.state === 'finished'
    ? playbackText.finished
    : live.state === 'ended'
      ? playbackText.ended
      : unmatchedLayers
        ? playbackText.unsynced
        : waitingForLayer
          ? playbackText.waitingLayer
          : live.state === 'paused'
            ? playbackText.paused
            : live.state === 'waiting'
              ? playbackText.waiting
              : !isLiveTelemetryFresh(live, Date.now())
                ? playbackText.waiting
                : playbackText.layer(live.layer, live.total));

  const windowTitle = `${playbackText.title} · ${title}`;
  const content = (
    <>
      <div className="relative min-h-0 flex-1 bg-[#1a1a1a]">
        {path && !error && (
          <div className="absolute inset-0">
            <GcodeToolpathViewer className="h-full touch-none" playbackPath={path}
              playbackControls={playbackControls} onWebglError={onWebglError} />
          </div>
        )}
        {path && !error && (
          <button type="button" title={playbackText.resetView} aria-label={playbackText.resetView}
            onClick={() => controller.current?.resetView()}
            className="absolute right-2 top-2 rounded bg-black/55 p-2 text-white/80 hover:bg-black/80 hover:text-white focus-visible:outline focus-visible:outline-bambu-green">
            <RotateCcw className="h-4 w-4" aria-hidden="true" />
          </button>
        )}
        {(error || !path) && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 p-4 text-center text-sm text-zinc-300" role={error || unavailable ? 'alert' : 'status'}>
            {error || unavailable ? errorText : <><LoaderCircle className="h-5 w-5 animate-spin text-bambu-green" aria-hidden="true" />{playbackText.loading}</>}
          </div>
        )}
      </div>
      {path && !error && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-bambu-dark-tertiary bg-bambu-dark-secondary px-3 py-2 pr-6 text-xs">
          {live ? (
            <>
              <span role="status" className="font-medium text-bambu-white">{liveStatus}</span>
              {live.state === 'running' && !unmatchedLayers && isLiveTelemetryFresh(live, Date.now()) && (
                <span className="text-bambu-gray">{playbackText.estimated}</span>
              )}
            </>
          ) : (
            <>
              <button
                type="button"
                className="rounded bg-bambu-dark-tertiary p-1.5 text-bambu-white hover:bg-bambu-dark hover:text-bambu-green focus-visible:outline focus-visible:outline-bambu-green"
                aria-label={playing ? playbackText.pause : playbackText.play}
                title={playing ? playbackText.pause : playbackText.play}
                onClick={() => {
                  if (!playing && Number(slider.current?.value) >= 1) controller.current?.seek(0);
                  setPlaying(!playing);
                }}
              >
                {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
              </button>
              <input
                ref={slider}
                type="range"
                min={0}
                max={1}
                step="any"
                defaultValue={0}
                aria-label={playbackText.position}
                className="flex-1 min-w-20 accent-bambu-green"
                onChange={(event) => controller.current?.seek(event.currentTarget.valueAsNumber)}
              />
              <select
                className="rounded bg-bambu-dark-tertiary px-2 py-1.5 text-bambu-white"
                aria-label={playbackText.speed}
                title={playbackText.speed}
                value={speed}
                onChange={(event) => setSpeed(Number(event.currentTarget.value))}
              >
                {[1, 5, 20, 60, 120].map((rate) => <option key={rate} value={rate}>{rate}×</option>)}
              </select>
            </>
          )}
          <div role="group" aria-label={playbackText.layerDetail.label}
            className="ml-auto inline-flex rounded border border-bambu-dark-tertiary p-0.5">
            {LAYER_DETAIL_OPTIONS.map((option) => (
              <button key={option} type="button" aria-pressed={layerDetail === option}
                onClick={() => {
                  setLayerDetail(option);
                  localStorage.setItem(LAYER_DETAIL_KEY, option);
                }}
                className={`rounded px-2 py-1 focus-visible:outline focus-visible:outline-bambu-green ${layerDetail === option
                  ? 'bg-bambu-green/15 text-bambu-green'
                  : 'text-bambu-gray-light hover:bg-bambu-dark-tertiary hover:text-white'}`}>
                {playbackText.layerDetail[option]}
              </button>
            ))}
          </div>
        </div>
      )}
    </>
  );
  return createPortal(
    live ? (
      <FloatingPrintWindow title={windowTitle} printerId={printerId} minimized={minimized}
        onMinimize={() => setMinimized(!minimized)} onClose={onClose} front={front} onFocus={onFocus}>
        {content}
      </FloatingPrintWindow>
    ) : (
      <PreviewModalShell title={windowTitle} fullscreen={fullscreen} icon={<Box className="w-5 h-5 text-bambu-green" />}
        onClose={onClose} closeOnBackdropClick>
        {content}
      </PreviewModalShell>
    ), document.body,
  );
}
