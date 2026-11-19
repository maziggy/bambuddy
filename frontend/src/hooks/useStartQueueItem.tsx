import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api, ApiError } from '../api/client';
import { ConfirmModal } from '../components/ConfirmModal';
import { useToast } from '../contexts/ToastContext';
import { QUEUE_TODO_KEY } from './useQueueTodo';

type Deficit = {
  slot_id: number;
  required_grams: number;
  remaining_grams: number | null;
  filament_type?: string | null;
  printer_name?: string | null;
};

// Start a staged queue item with the "Print anyway" confirmations for a
// filament deficit (#1496), a filament the printer has no tray for (#2799),
// or a printer reservation the job would start into (#2785).
// Shared by the queue page and the "To do" list (#3615). Render `modals`
// somewhere in the tree; `overlayZIndex` lifts them above a surrounding panel.
export function useStartQueueItem(overlayZIndex?: string) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [short, setShort] = useState<{ itemId: number; deficit: Deficit[]; overrideReservation?: boolean } | null>(null);
  const [missing, setMissing] = useState<{
    itemId: number;
    missing: string[];
    deficit: Deficit[];
    overrideReservation?: boolean;
  } | null>(null);
  const [reserved, setReserved] = useState<{ itemId: number; reason: string } | null>(null);

  type StartVars = { id: number; skipFilamentCheck?: boolean; overrideReservation?: boolean };
  const startMutation = useMutation({
    mutationFn: ({ id, skipFilamentCheck, overrideReservation }: StartVars) =>
      api.startQueueItem(id, { skipFilamentCheck, overrideReservation }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
      showToast(t('queue.toast.released'));
      setShort(null);
      setMissing(null);
      setReserved(null);
    },
    onError: (error: unknown, variables: StartVars) => {
      setReserved(null);
      if (error instanceof ApiError && error.status === 409 && error.code === 'reserved') {
        setReserved({ itemId: variables.id, reason: String(error.detail?.reason ?? '') });
        return;
      }
      // A filament confirm after the reservation one keeps that answer.
      if (error instanceof ApiError && error.status === 409 && error.code === 'insufficient_filament') {
        setShort({
          itemId: variables.id,
          deficit: (error.detail?.deficit ?? []) as Deficit[],
          overrideReservation: variables.overrideReservation,
        });
        return;
      }
      if (error instanceof ApiError && error.status === 409 && error.code === 'unmatched_filament') {
        // The short spools come along (#3966): "Print Anyway" skips both checks.
        setMissing({
          itemId: variables.id,
          missing: (error.detail?.missing ?? []) as string[],
          deficit: (error.detail?.deficit ?? []) as Deficit[],
          overrideReservation: variables.overrideReservation,
        });
        return;
      }
      // Refused: the list may be out of date, so read it again (#3968).
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
      // The translated failure, plus the backend's own reason when it sent
      // a plain-string detail with a 4xx (not a structured or server error).
      const base = t('queue.toast.startFailed');
      const reason =
        error instanceof ApiError && error.status >= 400 && error.status < 500 && !error.code && !error.detail
          ? error.message
          : '';
      showToast(reason ? `${base} (${reason})` : base, 'error');
    },
  });

  const shortLines = (deficit: Deficit[]) =>
    t('queue.filamentShort.confirmIntro') + '\n\n' +
    deficit
      .map((d) => {
        const line = t('queue.filamentShort.lineItem', {
          slot: d.slot_id,
          required: Math.round(d.required_grams),
          remaining:
            d.remaining_grams == null
              ? t('queue.filamentShort.unknown')
              : Math.round(d.remaining_grams),
        });
        // An "any model" job lists each printer of the model (#3659).
        return d.printer_name ? `${d.printer_name}: ${line}` : line;
      })
      .join('\n');

  const modals = (
    <>
      {short && (
        <ConfirmModal
          title={t('queue.filamentShort.confirmTitle')}
          message={shortLines(short.deficit)}
          confirmText={t('queue.filamentShort.printAnyway')}
          variant="warning"
          overlayZIndex={overlayZIndex}
          isLoading={startMutation.isPending}
          onConfirm={() =>
            startMutation.mutate({ id: short.itemId, skipFilamentCheck: true, overrideReservation: short.overrideReservation })
          }
          onCancel={() => setShort(null)}
        />
      )}
      {missing && (
        <ConfirmModal
          title={t('queue.filamentMissing.confirmTitle')}
          message={
            t('queue.filamentMissing.confirmIntro') + '\n\n' + missing.missing.join('\n') +
            (missing.deficit.length ? '\n\n' + shortLines(missing.deficit) : '')
          }
          confirmText={t('queue.filamentShort.printAnyway')}
          variant="warning"
          overlayZIndex={overlayZIndex}
          isLoading={startMutation.isPending}
          onConfirm={() =>
            startMutation.mutate({ id: missing.itemId, skipFilamentCheck: true, overrideReservation: missing.overrideReservation })
          }
          onCancel={() => setMissing(null)}
        />
      )}
      {reserved && (
        <ConfirmModal
          title={t('queue.reservations.startHeldTitle')}
          message={(reserved.reason ? reserved.reason + '\n\n' : '') + t('queue.reservations.startHeldMessage')}
          confirmText={t('queue.reservations.startAnyway')}
          variant="warning"
          overlayZIndex={overlayZIndex}
          isLoading={startMutation.isPending}
          onConfirm={() => startMutation.mutate({ id: reserved.itemId, overrideReservation: true })}
          onCancel={() => setReserved(null)}
        />
      )}
    </>
  );

  return { startMutation, modals };
}
