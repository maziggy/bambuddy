import { useMutation } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Flame, Play } from 'lucide-react';
import { api } from '../api/client';
import type { QueuePreheat } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';

// The preheat stage's pieces shared by the printer card and the queue row
// (#3839); the helpers are in utils/queuePreheat.

/** Bed 88 / 90 °C · Chamber 43 / 45 °C */
export function PreheatTemperatures({
  preheat,
  temperatures,
  className = '',
}: {
  preheat: QueuePreheat;
  temperatures: { bed?: number; chamber?: number } | null | undefined;
  className?: string;
}) {
  const { t } = useTranslation();
  const bed = temperatures?.bed;
  const chamber = temperatures?.chamber;
  return (
    <span className={`flex min-w-0 items-center gap-1 truncate ${className}`} data-testid="preheat-temperatures">
      <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] shrink-0 text-orange-400" />
      <span className="truncate">
        {t('printers.queuePreheat.bed', { now: bed != null ? Math.round(bed) : '--', target: preheat.bed_target })}
        {preheat.chamber_target > 0 && (
          <>
            {' · '}
            {t('printers.queuePreheat.chamber', {
              now: chamber != null && preheat.chamber_measured ? Math.round(chamber) : '--',
              target: preheat.chamber_target,
            })}
          </>
        )}
      </span>
    </span>
  );
}

/** Start now: end the wait and send the job, for whoever may start it. */
export function PreheatStartNowButton({ preheat, className = '' }: { preheat: QueuePreheat; className?: string }) {
  const { t } = useTranslation();
  const { canModify } = useAuth();
  const { showToast } = useToast();
  const allowed = canModify('queue', 'update', preheat.created_by_id ?? null);
  const startNow = useMutation({
    mutationFn: () => api.startQueueItemNow(preheat.queue_item_id),
    onError: () => showToast(t('printers.queuePreheat.startNowGone'), 'error'),
  });
  if (!allowed) return null;
  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        startNow.mutate();
      }}
      disabled={startNow.isPending || startNow.isSuccess}
      title={t('printers.queuePreheat.startNowTitle')}
      className={`flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[length:var(--pc-t11,11px)] font-medium text-bambu-green hover:bg-bambu-green/10 disabled:opacity-50 ${className}`}
    >
      <Play className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
      {t('printers.queuePreheat.startNow')}
    </button>
  );
}
