import { useEffect, useId, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeftRight, Camera, Loader2, RefreshCw, SwitchCamera } from 'lucide-react';
import type { LiveviewCamera } from '../api/client';
import { switchAvailable, useLiveviewCamera, type LiveviewCameraStatus } from '../hooks/useLiveviewCamera';

interface CameraSwitchProps {
  printerId: number;
  status?: Partial<LiveviewCameraStatus>;
  externalCamera?: boolean;
  // segmented: both names, the live one pressed. icon: one button to the other
  // camera. chip: the live camera's name and a swap mark, where there is no
  // video to put the label on (the minimized viewer bar).
  variant: 'segmented' | 'icon' | 'chip';
  // md: the camera page's toolbar; sm: the overlay viewer's smaller header.
  size?: 'md' | 'sm';
  // Added to the root, e.g. to show one variant per breakpoint.
  className?: string;
  // The icon button's look where it sits on the video (a camera wall tile).
  buttonClassName?: string;
  // The segmented group's track, where it must stand out from its header.
  trackClassName?: string;
}

// The pending button keeps its width (the toolbar must not shift): its padding
// gives up exactly the room the spinner and gap take. md: 12+12 = 4+12+4+4;
// sm: 8+8 = 2+10+2+2.
const SEGMENT = {
  md: { idle: 'px-3 py-1', pending: 'px-1 py-1 gap-1', spinner: 'w-3 h-3', glyph: 'w-3.5 h-3.5 mx-1.5' },
  sm: { idle: 'px-2 py-0.5', pending: 'px-0.5 py-0.5 gap-0.5', spinner: 'w-2.5 h-2.5', glyph: 'w-3 h-3 mx-1' },
} as const;

const SPIN = 'animate-spin motion-reduce:animate-none';

/** The live camera's name and a swap mark, or a spinner while a switch runs. */
function SwitchChipText({ name, busy }: { name: string; busy: boolean }) {
  return (
    <>
      {name}
      {busy ? (
        <Loader2 className={`w-3 h-3 flex-shrink-0 ${SPIN}`} aria-hidden="true" />
      ) : (
        <ArrowLeftRight className="w-3 h-3 flex-shrink-0" aria-hidden="true" />
      )}
    </>
  );
}

/**
 * Chamber / BirdsEye for the printer's one live view (#3870). Not rendered
 * unless the printer has both and streams its own camera, nor for a user
 * without printers:control: the label on the video already tells them which is
 * live, and a disabled control could only explain itself in a tooltip. The
 * switch is the printer's: Bambu Studio and Handy follow it, which the hint
 * and toast say.
 *
 * While a switch runs the buttons are aria-disabled, not disabled: a disabled
 * button drops keyboard focus. Clicks then do nothing (switchTo ignores them).
 */
export function CameraSwitch({
  printerId,
  status,
  externalCamera,
  variant,
  size = 'md',
  className = '',
  buttonClassName,
  trackClassName = 'bg-bambu-dark',
}: CameraSwitchProps) {
  const { t } = useTranslation();
  const hintId = useId();
  const cam = useLiveviewCamera(printerId, status, externalCamera);
  if (!cam.available || !cam.canSwitch) return null;

  const busy = cam.pending !== null;
  const iconSize = size === 'sm' ? 'w-3.5 h-3.5' : 'w-4 h-4';
  const next = cam.cameras.find((c) => c !== cam.active) ?? cam.cameras[0];
  const nextName = t(`camera.switch.names.${next}`);

  if (variant === 'icon' || variant === 'chip') {
    return (
      <button
        type="button"
        onClick={() => cam.switchTo(next)}
        aria-disabled={busy || undefined}
        aria-busy={busy || undefined}
        className={
          variant === 'chip'
            ? `inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-xs whitespace-nowrap text-bambu-gray-light hover:text-white hover:bg-bambu-dark-tertiary ${className}`
            : `${buttonClassName ?? `${size === 'sm' ? 'p-1' : 'p-1.5'} rounded ${busy ? 'text-white' : 'text-bambu-gray'} hover:bg-bambu-dark-tertiary`} ${className}`
        }
        title={t('camera.switch.switchToHint', { camera: nextName })}
        aria-label={t('camera.switch.switchTo', { camera: nextName })}
      >
        {variant === 'chip' ? (
          <SwitchChipText
            name={cam.active ? t(`camera.switch.names.${cam.active}`) : t('camera.switch.unknownCamera')}
            busy={busy}
          />
        ) : busy ? (
          <Loader2 className={`${iconSize} ${SPIN}`} aria-hidden="true" />
        ) : (
          <SwitchCamera className={iconSize} aria-hidden="true" />
        )}
      </button>
    );
  }

  return (
    <div
      role="group"
      aria-label={t('camera.switch.label')}
      aria-describedby={hintId}
      title={t('camera.switch.hint')}
      className={`flex items-center ${trackClassName} rounded p-0.5 ${className}`}
    >
      {/* Tells this group from Live / Snapshot beside it, which looks the same. */}
      <Camera className={`${SEGMENT[size].glyph} flex-shrink-0 text-bambu-gray`} aria-hidden="true" />
      {cam.cameras.map((c: LiveviewCamera) => {
        const isPending = cam.pending === c;
        const look =
          cam.active === c
            ? 'bg-bambu-green text-white'
            : isPending
              ? 'text-white'
              : busy
                ? 'text-bambu-gray opacity-50'
                : 'text-bambu-gray hover:text-white';
        return (
          <button
            key={c}
            type="button"
            onClick={() => cam.switchTo(c)}
            aria-disabled={busy || undefined}
            aria-pressed={cam.active === c}
            aria-busy={isPending || undefined}
            className={`inline-flex items-center ${isPending ? SEGMENT[size].pending : SEGMENT[size].idle} text-xs rounded transition-colors ${look}`}
          >
            {isPending && <Loader2 className={`${SEGMENT[size].spinner} ${SPIN} flex-shrink-0`} aria-hidden="true" />}
            {t(`camera.switch.names.${c}`)}
          </button>
        );
      })}
      <span id={hintId} className="sr-only">
        {t('camera.switch.hint')}
      </span>
    </div>
  );
}

interface LiveCameraLabelProps {
  status?: Partial<LiveviewCameraStatus>;
  externalCamera?: boolean;
  // Where it sits; the video's top-left corner unless the viewer has a row there.
  className?: string;
  // The picture, where it does not fill the video area: the label goes on its
  // corner, not on the black around it.
  anchorRef?: RefObject<HTMLImageElement | null>;
  // The picture's CSS transform (zoom, pan, rotation): it moves the picture
  // without resizing anything an observer sees.
  anchorTransform?: string;
  // The label is the switch here (a phone, a narrow viewer), for users with
  // printers:control: the viewer shows no other switch then (#3870).
  switchPrinterId?: number;
}

const LABEL_INSET = 8;

/**
 * The top-left corner of the picture inside the label's positioned parent, as
 * shown: rotated and zoomed, kept inside the parent. Null while the picture has
 * no frame (no size), when the label stays in the parent's corner.
 *
 * Measured when the area or picture resizes, when a picture loads (a reopened
 * stream is a new img, and a camera can have another resolution), and when
 * the transform changes.
 */
function usePictureCorner(
  anchorRef: RefObject<HTMLImageElement | null> | undefined,
  transform: string | undefined,
  shown: boolean,
) {
  const labelRef = useRef<HTMLSpanElement | null>(null);
  const [corner, setCorner] = useState<{ left: number; top: number } | null>(null);

  useEffect(() => {
    const area = labelRef.current?.offsetParent;
    if (!anchorRef || !shown || !area) return;
    const measure = () => {
      const img = anchorRef.current;
      const pic = img?.getBoundingClientRect();
      const next =
        pic && pic.width > 0 && pic.height > 0
          ? (() => {
              const box = area.getBoundingClientRect();
              return {
                left: Math.round(Math.max(0, pic.left - box.left) + LABEL_INSET),
                top: Math.round(Math.max(0, pic.top - box.top) + LABEL_INSET),
              };
            })()
          : null;
      setCorner((prev) => (prev?.left === next?.left && prev?.top === next?.top ? prev : next));
    };
    measure();
    // load does not bubble: caught on the way down instead.
    area.addEventListener('load', measure, true);
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null;
    observer?.observe(area);
    if (anchorRef.current) observer?.observe(anchorRef.current);
    return () => {
      area.removeEventListener('load', measure, true);
      observer?.disconnect();
    };
  }, [anchorRef, transform, shown]);

  return { labelRef, corner };
}

/**
 * Which camera is live, on the video itself, for everyone who can see it
 * (#3870): a printer left on BirdsEye went unnoticed with only a toggle.
 *
 * A live camera the printer reports by an id Bambuddy does not know names
 * none: the label is left out, unless it is the switch (a phone, a narrow
 * viewer), which has no other place there. It then reads "Camera" and still
 * switches.
 */
export function LiveCameraLabel({
  status,
  externalCamera = false,
  className = 'absolute top-2 left-2',
  anchorRef,
  anchorTransform,
  switchPrinterId,
}: LiveCameraLabelProps) {
  const { t } = useTranslation();
  const active = status?.active_camera;
  const shown = (!!active || switchPrinterId !== undefined) && switchAvailable(status, externalCamera);
  const { labelRef, corner } = usePictureCorner(anchorRef, anchorTransform, shown);
  if (!shown) return null;
  const name = active ? t(`camera.switch.names.${active}`) : null;
  return (
    // 70% black and full white: readable over a bright plate, the usual
    // BirdsEye picture. The label is how a camera left switched gets noticed.
    <span ref={labelRef} data-testid="live-camera-label" className={`${className} flex pointer-events-none`} style={corner ?? undefined}>
      {switchPrinterId === undefined ? (
        <span className={`pointer-events-none select-none ${LABEL_CHIP}`}>{name}</span>
      ) : (
        <LabelSwitch printerId={switchPrinterId} status={status} externalCamera={externalCamera} name={name} />
      )}
    </span>
  );
}

const LABEL_CHIP = 'inline-flex items-center gap-1 bg-black/70 text-white text-xs rounded px-1.5 py-0.5';

/**
 * The label as the switch: a tap swaps to the other camera. The chip keeps
 * its size; its padding (cancelled by a negative margin, so nothing moves)
 * makes the touch target 36 px tall. A plain label without printers:control.
 * ``name`` is null for a live camera Bambuddy does not know: the switch then
 * reads "Camera", and without printers:control there is nothing to show.
 */
function LabelSwitch({
  printerId,
  status,
  externalCamera,
  name,
}: {
  printerId: number;
  status?: Partial<LiveviewCameraStatus>;
  externalCamera: boolean;
  name: string | null;
}) {
  const { t } = useTranslation();
  const liveId = useId();
  const cam = useLiveviewCamera(printerId, status, externalCamera);
  if (!cam.canSwitch) {
    return name === null ? null : <span className={`pointer-events-none select-none ${LABEL_CHIP}`}>{name}</span>;
  }
  const busy = cam.pending !== null;
  const next = cam.cameras.find((c) => c !== cam.active) ?? cam.cameras[0];
  const nextName = t(`camera.switch.names.${next}`);
  return (
    <button
      type="button"
      onClick={(e) => {
        // Not a click on the video under it (the tile, a drag to pan).
        e.stopPropagation();
        cam.switchTo(next);
      }}
      onMouseDown={(e) => e.stopPropagation()}
      onTouchStart={(e) => e.stopPropagation()}
      aria-disabled={busy || undefined}
      aria-busy={busy || undefined}
      // Named for what it does; the camera it shows is its description.
      aria-label={t('camera.switch.switchTo', { camera: nextName })}
      aria-describedby={name === null ? undefined : liveId}
      title={t('camera.switch.switchToHint', { camera: nextName })}
      className="group pointer-events-auto -m-2 p-2 select-none focus:outline-none"
    >
      {name !== null && (
        <span id={liveId} className="sr-only">
          {t('camera.switch.isLive', { camera: name })}
        </span>
      )}
      <span
        className={`${LABEL_CHIP} group-hover:bg-black/85 group-focus-visible:ring-2 group-focus-visible:ring-bambu-green`}
      >
        <SwitchChipText name={name ?? t('camera.switch.unknownCamera')} busy={busy} />
      </span>
    </button>
  );
}

/**
 * Over the video while a switch runs: the stream restarts with the other
 * camera, and the picture would just blank without it. The viewers' own
 * connecting overlay, worded for the switch.
 */
export function CameraSwitchingOverlay({
  camera,
  elsewhere = false,
  compact = false,
}: {
  camera: LiveviewCamera;
  // Not switched from here: Bambu Studio, Handy, another user or tab did.
  elsewhere?: boolean;
  compact?: boolean;
}) {
  const { t } = useTranslation();
  const name = t(`camera.switch.names.${camera}`);
  return (
    <div
      className="absolute inset-0 flex items-center justify-center bg-black/60 z-10"
      role="status"
      aria-live="polite"
      // Inside a Cam Wall tile, which is a button: a click on "Switching…"
      // must not open the camera viewer (#3870).
      onClick={(e) => e.stopPropagation()}
    >
      {/* White on a chip of its own: readable over any picture under the dimming. */}
      <div className="text-center px-3 py-2 rounded-lg bg-black/60">
        <RefreshCw
          className={`${compact ? 'w-6 h-6' : 'w-8 h-8'} text-white/80 ${SPIN} mx-auto mb-2`}
          aria-hidden="true"
        />
        <p className={`${compact ? 'text-xs' : 'text-sm'} text-white`}>
          {elsewhere ? t('camera.switch.switchedElsewhere', { camera: name }) : t('camera.switch.switching', { camera: name })}
        </p>
      </div>
    </div>
  );
}
