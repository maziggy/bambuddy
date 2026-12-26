import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api, type LiveviewCamera, type Printer, type PrinterCreate } from '../api/client';
import { useToast } from '../contexts/ToastContext';
import { detectionCameras } from '../utils/aiDetection';
import { useLiveviewCamera, type LiveviewCameraStatus } from './useLiveviewCamera';

// Failure detection's camera on a printer with two (#3870): saving the
// setting, and telling when a pause for the camera is over.

type DetectionSetting = Pick<PrinterCreate, 'detection_camera' | 'detection_camera_at_print_start'>;

/**
 * Saves a printer's detection camera settings (#3870), the picker's and the
 * paused notice's. Written into the printers query before its refetch, so a
 * select or toggle never flips back meanwhile. Saves of one printer run in
 * order, so the last choice is the one kept.
 */
export function useSaveDetectionSetting(printerId: number) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (setting: DetectionSetting) => api.updatePrinter(printerId, setting),
    scope: { id: `detectionCamera-${printerId}` },
    onSuccess: (saved) => {
      queryClient.setQueryData<Printer[]>(['printers'], (old) =>
        old?.map((p) =>
          p.id === saved.id
            ? {
                ...p,
                detection_camera: saved.detection_camera,
                detection_camera_at_print_start: saved.detection_camera_at_print_start,
              }
            : p,
        ),
      );
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      showToast(t('settings.toast.settingsSaved'));
    },
    onError: (error: Error) => showToast(error.message, 'error'),
  });
}

/**
 * Whether a pause for the camera is over: the camera detection reads is live
 * again (switched back, or detection now reads the live one) and no switch
 * runs. Detection itself notices at its next check, a few seconds on, so the
 * modal says "resuming" meanwhile (#3870).
 */
export function useCameraPauseResolved(
  printerId: number,
  status: Partial<LiveviewCameraStatus> | undefined,
  wanted: LiveviewCamera | null | undefined,
  externalCamera = false,
) {
  const cam = useLiveviewCamera(printerId, status, externalCamera);
  return cam.active === detectionCameras(wanted).wanted && cam.pending === null;
}
