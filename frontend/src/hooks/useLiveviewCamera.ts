import { useCallback, useEffect, useRef, useState } from 'react';
import { useMutation, useMutationState, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api, ApiError, type LiveviewCamera, type PrinterStatus } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';

/** What the switch reads off a printer's status (a camera wall status has it too). */
export type LiveviewCameraStatus = Pick<PrinterStatus, 'connected' | 'cameras' | 'active_camera'>;

// One key per printer: every switch and viewer of the printer sees a switch
// started from any of them (the switch is the printer's, not the viewer's).
const SWITCH_KEY = 'liveviewCamera';
const switchKey = (printerId: number) => [SWITCH_KEY, printerId] as const;

// The overlay never stays longer than this after the printer confirmed: a new
// stream whose first frame never arrives must not leave it up.
const FIRST_FRAME_MAX_MS = 8000;

// A failed switch's toast carries "Try again": it stays long enough to reach.
const FAILED_TOAST_MS = 10000;

// The switch endpoint's answer when the printer never confirmed (often busy).
const NOT_CONFIRMED = 504;

// After a 504 the printer may still switch a moment later: that switch is this
// page's, not someone else's. Also the backstop for a confirmed switch whose
// status change never arrives.
const LATE_SWITCH_MS = 10000;

// The unconfirmed switch's toast, which a late confirmation takes down (#3870).
const notConfirmedToastId = (printerId: number) => `liveviewNotConfirmed-${printerId}`;

// Several viewers of one printer on a page (Cam Wall tile and the floating
// viewer) see the same switch made elsewhere: one toast, not one each.
const elsewhereToasted = new Map<number, { camera: LiveviewCamera; at: number }>();
const ELSEWHERE_TOAST_DEDUP_MS = 3000;

/** Whether the switch applies: two cameras, the printer's own, connected. */
export function switchAvailable(status: Partial<LiveviewCameraStatus> | undefined, externalCamera: boolean) {
  return !externalCamera && !!status?.connected && (status?.cameras?.length ?? 0) > 1;
}

/** The camera a switch of this printer is going to, while one runs. */
function usePendingSwitch(printerId: number): LiveviewCamera | null {
  const pending = useMutationState({
    filters: { mutationKey: switchKey(printerId), status: 'pending' },
    select: (mutation) => mutation.state.variables as LiveviewCamera,
  });
  return pending.length > 0 ? pending[pending.length - 1] : null;
}

/** The live-view camera of a printer with two, and switching it (#3870). */
export function useLiveviewCamera(
  printerId: number,
  status?: Partial<LiveviewCameraStatus>,
  externalCamera = false,
) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const { showToast, dismissToast } = useToast();
  const queryClient = useQueryClient();
  const cameras = status?.cameras ?? [];
  const active = status?.active_camera ?? null;
  const pending = usePendingSwitch(printerId);
  // The live camera now, for a "Try again" clicked after this render.
  const activeRef = useRef(active);
  useEffect(() => {
    activeRef.current = active;
  });

  // A switch the printer did not confirm in time (504) may still happen a
  // moment later. Then the error and its "Try again" (which would do nothing)
  // give way to the usual success message (#3870).
  const unconfirmedRef = useRef<{ camera: LiveviewCamera; until: number } | null>(null);
  useEffect(() => {
    const unconfirmed = unconfirmedRef.current;
    if (!unconfirmed || active !== unconfirmed.camera) return;
    unconfirmedRef.current = null;
    if (Date.now() > unconfirmed.until) return;
    dismissToast(notConfirmedToastId(printerId));
    showToast(t('camera.switch.switchedTo', { camera: t(`camera.switch.names.${active}`) }));
  }, [active, printerId, dismissToast, showToast, t]);

  // A switch only to the other camera, and one at a time: from a click and
  // from the failed toast's "Try again" alike.
  const guardedSwitch = (camera: LiveviewCamera) => {
    if (camera === activeRef.current || queryClient.isMutating({ mutationKey: switchKey(printerId) }) > 0) return;
    mutation.mutate(camera);
  };

  const mutation = useMutation({
    mutationKey: switchKey(printerId),
    mutationFn: (camera: LiveviewCamera) => api.setLiveviewCamera(printerId, camera),
    onMutate: async () => {
      unconfirmedRef.current = null;
      dismissToast(notConfirmedToastId(printerId));
      // A status fetch already under way answers with the camera from before
      // the switch, after it: the viewers would take that for a switch back
      // made elsewhere (#3870). Cancelled now and again at the confirmation.
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printerId] });
    },
    onSuccess: ({ active_camera }) => {
      void queryClient.cancelQueries({ queryKey: ['printerStatus', printerId] });
      // Written, not refetched: an immediate refetch can still read the old
      // camera. The printer's next status push confirms it anyway.
      queryClient.setQueryData<PrinterStatus>(['printerStatus', printerId], (old) =>
        old ? { ...old, active_camera } : old,
      );
      // Tooltips never show on a touch screen: the toast is where everyone
      // learns the switch is the printer's, not this page's.
      showToast(t('camera.switch.switchedTo', { camera: t(`camera.switch.names.${active_camera}`) }));
    },
    onError: (error: Error, camera) => {
      if (error instanceof ApiError && error.status === NOT_CONFIRMED) {
        // The bare 504 sentence left no next step (#3870): say why it may
        // have failed and offer the same switch again.
        unconfirmedRef.current = { camera, until: Date.now() + LATE_SWITCH_MS };
        showToast(t('camera.switch.notConfirmed'), 'error', {
          action: { label: t('camera.switch.tryAgain'), onClick: () => guardedSwitch(camera) },
          durationMs: FAILED_TOAST_MS,
          id: notConfirmedToastId(printerId),
        });
      } else if (error instanceof ApiError && error.status === 422) {
        // A validation error names query fields, not anything the user did.
        showToast(t('camera.switch.failed'), 'error');
      } else {
        // The server's reason when it has a more specific one (not connected, ...).
        showToast(error.message || t('camera.switch.failed'), 'error');
      }
    },
  });

  return {
    cameras,
    active,
    pending,
    available: switchAvailable(status, externalCamera),
    canSwitch: hasPermission('printers:control'),
    switchTo: (camera: LiveviewCamera) => {
      if (camera !== active && pending === null) guardedSwitch(camera);
    },
  };
}

/**
 * A viewer's side of a switch: the camera it is switching to, from the click
 * until the viewer's first frame after the printer confirmed. The backend
 * restarts the stream on a switch, so the picture blanks for a second or two.
 *
 * On the confirmation the viewer gets ``reopenStream`` called: its img fires
 * load at the first frame of a connection only (Chromium), so the open one
 * would never say when the new camera is on. The viewer calls ``frameShown``
 * from the reopened img's load.
 *
 * A switch made elsewhere (Bambu Studio, Handy, another user or tab, or
 * Bambuddy's own switch at print start) shows up only as ``activeCamera``
 * changing with no switch of this page's running: the viewer gets the same
 * reopen and overlay, worded for it (``elsewhere``), and one neutral toast says
 * so (#3870). Only viewers call this: the toast is for surfaces that show the
 * video.
 *
 * A viewer of an external camera ignores the live view altogether: the switch
 * does not change its picture (the backend's rule too).
 */
export function useCameraSwitching(
  printerId: number,
  activeCamera: LiveviewCamera | null | undefined,
  reopenStream: () => void,
  // False while the surface shows no video (a minimized viewer, a paused
  // tile): it still follows the camera, but says nothing about a switch.
  showsVideo = true,
  externalCamera = false,
) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const pending = usePendingSwitch(printerId);
  // ``until``: when the overlay goes at the latest, set with it, so the time
  // counts from the switch, not from whenever the timer effect gets to run.
  const [awaitingFrame, setAwaitingFrame] = useState<{
    camera: LiveviewCamera;
    elsewhere: boolean;
    until: number;
  } | null>(null);
  const reopenRef = useRef(reopenStream);
  useEffect(() => {
    reopenRef.current = reopenStream;
  });

  // The camera a switch from this page is going to: its confirmation changes
  // the status too, and must not read as a switch made elsewhere.
  // Noted from the mutation cache, not a render: a fast answer can confirm
  // before a render ever shows the switch pending.
  // Until: while running, for ever; confirmed or after a 504, a while longer.
  const localTargetRef = useRef<{ camera: LiveviewCamera; until: number } | null>(null);
  // The last camera seen live; null until the first status names one.
  const seenRef = useRef<LiveviewCamera | null>(null);
  const showsVideoRef = useRef(showsVideo);
  useEffect(() => {
    showsVideoRef.current = showsVideo;
  });


  useEffect(
    () =>
      queryClient.getMutationCache().subscribe((event) => {
        if (event.type !== 'updated') return;
        const key = event.mutation.options.mutationKey;
        if (key?.[0] !== SWITCH_KEY || key?.[1] !== printerId) return;
        const target = event.mutation.state.variables as LiveviewCamera;
        if (event.action.type === 'pending') {
          localTargetRef.current = { camera: target, until: Infinity };
          return;
        }
        if (event.action.type === 'error') {
          const error = event.action.error;
          localTargetRef.current =
            error instanceof ApiError && error.status === NOT_CONFIRMED
              ? { camera: target, until: Date.now() + LATE_SWITCH_MS }
              : null;
          return;
        }
        if (event.action.type !== 'success') return;
        const { active_camera } = event.action.data as { active_camera: LiveviewCamera };
        // Already the live one (the status push came first, or it was live
        // all along): nothing left to recognise. Otherwise its status change
        // is still to come.
        localTargetRef.current =
          seenRef.current === active_camera ? null : { camera: active_camera, until: Date.now() + LATE_SWITCH_MS };
        if (!showsVideoRef.current) return;
        setAwaitingFrame({ camera: active_camera, elsewhere: false, until: Date.now() + FIRST_FRAME_MAX_MS });
        reopenRef.current();
      }),
    [queryClient, printerId],
  );

  useEffect(() => {
    // Not this viewer's picture. Forgotten, so a camera named once the
    // external one is turned off is a first sighting, not a switch.
    if (externalCamera) {
      seenRef.current = null;
      return;
    }
    // A disconnect (no camera) is not a switch: the last one named stays.
    if (!activeCamera) return;
    const seen = seenRef.current;
    seenRef.current = activeCamera;
    if (seen === null || seen === activeCamera) return;
    const local = localTargetRef.current;
    if (local?.camera === activeCamera && Date.now() <= local.until) {
      localTargetRef.current = null;
      return;
    }
    if (!showsVideoRef.current) return;
    setAwaitingFrame({ camera: activeCamera, elsewhere: true, until: Date.now() + FIRST_FRAME_MAX_MS });
    reopenRef.current();
    const last = elsewhereToasted.get(printerId);
    const now = Date.now();
    if (!last || last.camera !== activeCamera || now - last.at > ELSEWHERE_TOAST_DEDUP_MS) {
      elsewhereToasted.set(printerId, { camera: activeCamera, at: now });
      showToast(t('camera.switch.changedElsewhere', { camera: t(`camera.switch.names.${activeCamera}`) }), 'info');
    }
  }, [activeCamera, externalCamera, printerId, showToast, t]);

  useEffect(() => {
    if (awaitingFrame === null) return;
    const timer = setTimeout(() => setAwaitingFrame(null), Math.max(0, awaitingFrame.until - Date.now()));
    return () => clearTimeout(timer);
  }, [awaitingFrame]);

  const frameShown = useCallback(() => setAwaitingFrame(null), []);

  return {
    switchingTo: pending ?? awaitingFrame?.camera ?? null,
    // The switch came from elsewhere: no click here started it.
    elsewhere: pending === null && !!awaitingFrame?.elsewhere,
    frameShown,
  };
}
