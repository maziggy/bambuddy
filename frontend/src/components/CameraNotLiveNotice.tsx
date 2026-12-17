import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCircle2, CirclePause, Loader2, SwitchCamera } from 'lucide-react';
import type { LiveviewCamera } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useLiveviewCamera, type LiveviewCameraStatus } from '../hooks/useLiveviewCamera';
import { detectionCameras } from '../utils/aiDetection';
import { Button } from './Button';
import { useCameraPauseResolved, useSaveDetectionSetting } from '../hooks/useDetectionCamera';

interface CameraNotLiveNoticeProps {
  printerId: number;
  status?: Partial<LiveviewCameraStatus>;
  // The camera detection reads on this printer (null = chamber).
  wanted?: LiveviewCamera | null;
  externalCamera?: boolean;
}

/**
 * Detection is paused because the printer's other camera is live (#3870).
 * A choice, not a fault, so amber and not the red error box. Shown to every
 * viewer: the text is built here from the code, the backend's reason is for
 * settings users only. Nothing switches by itself: one click switches back
 * (printers:control), or has detection read the live camera (printers:update).
 * Once resolved it turns green and says detection is resuming.
 */
export function CameraNotLiveNotice({ printerId, status, wanted, externalCamera = false }: CameraNotLiveNoticeProps) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const cam = useLiveviewCamera(printerId, status, externalCamera);
  const save = useSaveDetectionSetting(printerId);
  const cams = detectionCameras(wanted);
  const name = (camera: LiveviewCamera) => t(`camera.switch.names.${camera}`);
  const back = useCameraPauseResolved(printerId, status, wanted, externalCamera);
  const switching = cam.pending === cams.wanted;
  // Detection now reads the live camera, chosen here: worded for that, not "live again".
  const [readsLive, setReadsLive] = useState(false);
  // A new pause starts over: one later resolved by switching back is worded
  // as resuming. Only on the change, as the save sets readsLive before the
  // status catches up.
  const [wasBack, setWasBack] = useState(back);
  if (back !== wasBack) {
    setWasBack(back);
    if (!back) setReadsLive(false);
  }

  // The action the keyboard was on unmounts when the pause resolves: focus
  // goes to the heading, not the page body (#3870).
  const headingRef = useRef<HTMLParagraphElement>(null);
  const actionFocused = useRef(false);
  useEffect(() => {
    if (back && actionFocused.current) {
      actionFocused.current = false;
      headingRef.current?.focus();
    }
  }, [back]);

  return (
    <div
      role="status"
      className={`flex items-start gap-2 p-3 border rounded text-sm ${
        back
          ? 'bg-green-50 dark:bg-green-900/20 border-green-300 dark:border-green-700 text-green-800 dark:text-green-200'
          : 'bg-amber-50 dark:bg-amber-900/30 border-amber-300 dark:border-amber-700 text-amber-800 dark:text-amber-200'
      }`}
    >
      {back ? (
        <CheckCircle2 className="w-4 h-4 mt-0.5 flex-shrink-0" aria-hidden="true" />
      ) : (
        <CirclePause className="w-4 h-4 mt-0.5 flex-shrink-0" aria-hidden="true" />
      )}
      <div className="min-w-0">
        <p ref={headingRef} tabIndex={-1} className="font-medium focus:outline-none">
          {back ? t('printers.aiDetection.cameraResumingTitle') : t('printers.aiDetection.cameraNotLiveTitle')}
        </p>
        <p className="mt-1">
          {back
            ? readsLive
              ? t('printers.aiDetection.cameraReadsLive', { camera: name(cams.wanted) })
              : t('printers.aiDetection.cameraResuming', { camera: name(cams.wanted) })
            : t('printers.aiDetection.cameraNotLive', { wanted: name(cams.wanted), live: name(cams.other) })}
        </p>
        {!back && (
          <div
            onFocus={() => (actionFocused.current = true)}
            onBlur={(e) => {
              if (e.relatedTarget) actionFocused.current = false;
            }}
          >
            {cam.available &&
              (cam.canSwitch ? (
                <div className="mt-2">
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => cam.switchTo(cams.wanted)}
                    aria-disabled={cam.pending !== null || undefined}
                    aria-busy={switching || undefined}
                    title={t('camera.switch.switchToHint', { camera: name(cams.wanted) })}
                  >
                    {switching ? (
                      <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
                    ) : (
                      <SwitchCamera className="w-4 h-4" aria-hidden="true" />
                    )}
                    {switching
                      ? t('camera.switch.switching', { camera: name(cams.wanted) })
                      : t('printers.aiDetection.switchBack', { camera: name(cams.wanted) })}
                  </Button>
                  {/* Before the click, not only in the toast after: the switch is everyone's. */}
                  <p className="mt-1 text-xs text-amber-700 dark:text-amber-200/75">{t('camera.switch.alsoSwitches')}</p>
                </div>
              ) : (
                // Said, not a disabled button with a tooltip touch screens never show.
                <p className="mt-2 text-xs text-amber-700 dark:text-amber-200/75">
                  {t('printers.permission.noControl')}
                </p>
              ))}
            {/* The other fix, for someone watching the other camera on purpose. */}
            {hasPermission('printers:update') && (
              <button
                type="button"
                onClick={() => {
                  if (save.isPending) return;
                  save.mutate({ detection_camera: cams.other }, { onSuccess: () => setReadsLive(true) });
                }}
                aria-disabled={save.isPending || undefined}
                aria-busy={save.isPending || undefined}
                className="mt-2 inline-flex items-center gap-1 text-xs font-medium underline underline-offset-2 hover:no-underline"
              >
                {save.isPending && <Loader2 className="w-3 h-3 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
                {t('printers.aiDetection.useOtherCamera', { camera: name(cams.other) })}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
