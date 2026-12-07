import { useEffect, useId, useRef, useState, type PointerEvent, type ReactNode } from 'react';
import { Box, Fullscreen, GripVertical, Maximize2, Minimize, Minimize2, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useIsSidebarCompact } from '../hooks/useIsSidebarCompact';
import { usePreviewFullscreen } from '../hooks/usePreviewFullscreen';
import { usePrintPlaybackText } from '../i18n/usePrintPlaybackText';

type Frame = { x: number; y: number; width: number; height: number };
type Gesture = { id: number; x: number; y: number; initial: Frame; latest: Frame; resize: boolean };
type Viewport = { width: number; height: number; top: number };

const HEADER_HEIGHT = 42;
const COMPACT_HEADER_HEIGHT = 56;
const COLLAPSED_WIDTH = 290;

function fit(frame: Frame, viewport: Viewport, minimized: boolean): Frame {
  const width = Math.min(viewport.width, Math.max(300, frame.width));
  const height = Math.min(viewport.height - viewport.top, Math.max(220, frame.height));
  const visibleWidth = minimized ? Math.min(COLLAPSED_WIDTH, width) : width;
  const visibleHeight = minimized ? Math.min(HEADER_HEIGHT, height) : height;
  return {
    x: Math.max(0, Math.min(frame.x, viewport.width - visibleWidth)),
    y: Math.max(viewport.top, Math.min(frame.y, viewport.height - visibleHeight)),
    width, height,
  };
}

export function FloatingPrintWindow({ title, printerId, minimized, onMinimize, onClose, children, front, onFocus }: {
  title: string;
  printerId: number;
  minimized: boolean;
  onMinimize: () => void;
  onClose: () => void;
  front?: boolean;
  onFocus?: () => void;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const text = usePrintPlaybackText();
  const fullscreen = usePreviewFullscreen();
  const compact = useIsSidebarCompact();
  const contentId = useId();
  const [dimensions, setDimensions] = useState(() => ({ width: window.innerWidth, height: window.innerHeight }));
  const viewport = { ...dimensions, top: compact ? Math.min(COMPACT_HEADER_HEIGHT, Math.max(0, dimensions.height - HEADER_HEIGHT)) : 0 };
  const storageKey = `floatingPrintFrame_${printerId}`;
  const [placement, setPlacement] = useState<Frame>(() => {
    try {
      const saved = localStorage.getItem(storageKey)?.split(',').map(Number);
      if (saved?.length === 4 && saved.every(Number.isFinite)) {
        const [x, y, width, height] = saved;
        if (width > 0 && height > 0) return { x, y, width, height };
      }
    } catch {
      // Storage can be disabled in an embedded browser.
    }
    return { x: window.innerWidth - 670, y: 120, width: 650, height: 450 };
  });
  const frame = fit(placement, viewport, minimized);
  const gesture = useRef<Gesture | null>(null);

  useEffect(() => {
    const resize = () => setDimensions({ width: window.innerWidth, height: window.innerHeight });
    window.addEventListener('resize', resize);
    return () => window.removeEventListener('resize', resize);
  }, []);

  function start(event: PointerEvent<HTMLElement>, resize: boolean) {
    if (!event.isPrimary || event.button !== 0 || fullscreen.isFullscreen) return;
    if (event.target instanceof Element && event.target.closest('button')) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    gesture.current = { id: event.pointerId, x: event.clientX, y: event.clientY, initial: frame, latest: frame, resize };
  }

  function move(event: PointerEvent<HTMLElement>) {
    const active = gesture.current;
    if (active?.id !== event.pointerId) return;
    const dx = event.clientX - active.x;
    const dy = event.clientY - active.y;
    const initial = active.initial;
    const next = fit(active.resize ? {
      ...initial,
      width: Math.min(initial.width + dx, viewport.width - initial.x),
      height: Math.min(initial.height + dy, viewport.height - initial.y),
    } : { ...initial, x: initial.x + dx, y: initial.y + dy }, viewport, minimized);
    active.latest = next;
    setPlacement(next);
  }

  function finish(event: PointerEvent<HTMLElement>) {
    const active = gesture.current;
    if (active?.id !== event.pointerId) return;
    gesture.current = null;
    if (active.latest === active.initial) return;
    const { x, y, width, height } = active.latest;
    try {
      localStorage.setItem(storageKey, [x, y, width, height].join(','));
    } catch {
      // Dragging stays available when the browser cannot persist settings.
    }
  }

  const closeLabel = t('common.close');
  const minimizeLabel = minimized ? text.expand : text.minimize;
  const fullscreenLabel = t(fullscreen.isFullscreen ? 'fileManager.preview.exitFullscreen' : 'fileManager.preview.fullscreen');
  const button = 'inline-flex size-8 items-center justify-center rounded text-bambu-gray-light transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-bambu-green';
  const toolbarButton = `${button} hover:bg-bambu-dark-tertiary hover:text-white`;
  return (
    <div
      role="dialog"
      aria-label={title}
      ref={fullscreen.panelRef}
      className={`fixed flex flex-col overflow-hidden bg-bambu-dark-secondary ${fullscreen.isFullscreen
        ? 'inset-0 z-[100]'
        : `${front ? 'z-[46]' : 'z-[45]'} rounded-lg border border-bambu-dark-tertiary shadow-2xl`}`}
      onPointerDownCapture={onFocus}
      onFocus={onFocus}
      style={fullscreen.isFullscreen ? undefined : {
        left: frame.x, top: frame.y,
        width: minimized ? Math.min(COLLAPSED_WIDTH, frame.width) : frame.width,
        height: minimized ? Math.min(HEADER_HEIGHT, frame.height) : frame.height,
      }}
      onKeyDown={(event) => {
        if (event.key === 'Escape' && !document.fullscreenElement) {
          event.stopPropagation();
          if (fullscreen.isFullscreen) fullscreen.toggleFullscreen();
          else onClose();
        }
      }}
    >
      <header
        className={`flex h-10 shrink-0 select-none items-center gap-2 border-b border-bambu-dark-tertiary bg-bambu-dark px-2.5 text-sm text-white ${fullscreen.isFullscreen ? '' : 'touch-none cursor-grab active:cursor-grabbing'}`}
        onPointerDown={(event) => start(event, false)}
        onPointerMove={move}
        onLostPointerCapture={finish}
      >
        {!fullscreen.isFullscreen && <GripVertical aria-hidden="true" size={16} className="shrink-0 text-bambu-gray" />}
        <Box aria-hidden="true" size={16} className="shrink-0 text-bambu-green" />
        <h2 className="flex-1 truncate font-medium" title={title}>{title}</h2>
        <div className="flex shrink-0 cursor-default items-center gap-0.5">
          {!minimized && (
            <button type="button" className={toolbarButton} aria-label={fullscreenLabel} title={fullscreenLabel} onClick={fullscreen.toggleFullscreen}>
              {fullscreen.isFullscreen ? <Minimize size={14} /> : <Fullscreen size={14} />}
            </button>
          )}
          {!fullscreen.isFullscreen && (
            <button type="button" className={toolbarButton} aria-label={minimizeLabel} title={minimizeLabel}
              aria-expanded={!minimized} aria-controls={contentId} onClick={onMinimize}>
              {minimized ? <Maximize2 size={14} /> : <Minimize2 size={14} />}
            </button>
          )}
          <button type="button" className={`${button} hover:bg-status-error/15 hover:text-status-error`}
            aria-label={closeLabel} title={closeLabel} onClick={onClose}>
            <X size={14} />
          </button>
        </div>
      </header>
      <div id={contentId} className={minimized ? 'hidden' : 'flex min-h-0 flex-1 flex-col'}>
        {children}
        {!fullscreen.isFullscreen && (
          <div
            aria-hidden="true"
            className="absolute bottom-0 right-0 size-6 touch-none cursor-se-resize rounded-tl text-bambu-gray transition-colors hover:bg-bambu-dark-tertiary hover:text-white"
            onPointerDown={(event) => start(event, true)}
            onPointerMove={move}
            onLostPointerCapture={finish}
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor">
              <path d="M8 21 21 8m-8 13 8-8m-3 8 3-3" />
            </svg>
          </div>
        )}
      </div>
    </div>
  );
}
