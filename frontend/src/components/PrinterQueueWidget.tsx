import { useQuery } from '@tanstack/react-query';
import { Clock, Calendar, ChevronRight } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { api } from '../api/client';
import { formatRelativeTime } from '../utils/date';
import { filterCompatibleQueueItems, queueAlternativeFor, type LoadedFilamentSets } from '../utils/printer';
import { queueItemDisplayName } from '../utils/queueItemName';

interface PrinterQueueWidgetProps {
  printerId: number;
  printerModel?: string | null;
  loadedFilamentTypes?: Set<string>;
  loadedFilaments?: Set<string>;  // "TYPE:rrggbb" pairs for filament override color matching
  loadedVariants?: Set<string>;  // "TYPE:rrggbb:idx" triples for PLA sub-variant matching (#2650)
  externalSpools?: LoadedFilamentSets;  // the same for the external spools alone (#4128)
  variant?: 'card' | 'panelExtension';
}

export function PrinterQueueWidget({ printerId, printerModel, loadedFilamentTypes, loadedFilaments, loadedVariants, externalSpools, variant = 'card' }: PrinterQueueWidgetProps) {
  const { t } = useTranslation();
  const { data: queue } = useQuery({
    queryKey: ['queue', printerId, 'pending', printerModel],
    // The printer's model is resolved on the server, as GET /queue/ does when
    // no target_model is given; the key keeps it so a model change refetches.
    queryFn: () => api.getPrinterQueue(printerId, 'pending'),
    refetchInterval: 30000,
  });

  // Filter queue to items this printer can actually print (filament type + color check)
  const compatibleQueue = queue
    ? filterCompatibleQueueItems(queue, loadedFilamentTypes, loadedFilaments, loadedVariants, printerModel, externalSpools)
    : undefined;
  const totalPending = compatibleQueue?.length || 0;

  if (totalPending === 0) {
    return null;
  }

  const nextItem = compatibleQueue?.[0];
  // A job with alternatives whose first choice is another model (#3815): this
  // printer takes it only if that model's printers are all busy.
  const alternative = nextItem ? queueAlternativeFor(nextItem, printerModel) : undefined;
  const firstChoice = nextItem?.variants?.[0]?.target_model;
  const isAlternative = alternative != null && alternative.position !== nextItem?.variants?.[0]?.position;

  // Passive next-in-queue preview. Plate-clear acknowledgment is handled by the
  // card-level "Mark plate as cleared" button (PrintersPage.tsx). Having a
  // second button in this widget caused the two controls to overlap whenever
  // the plate-clear gate was up with auto-dispatch items queued — both POSTed
  // to the same /clear-plate endpoint, so the widget button was pure noise.
  const linkClassName = variant === 'panelExtension'
    ? 'block mt-2 border-t border-bambu-dark-tertiary pt-2 pl-1 hover:opacity-90 transition-opacity'
    : 'block mb-3 p-3 bg-bambu-dark rounded-lg hover:bg-bambu-dark-tertiary transition-colors';

  return (
    <Link
      to="/queue"
      className={linkClassName}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0 flex-1">
          <Calendar className="w-5 h-5 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
          <div className="min-w-0 flex-1">
            <p className="text-xs text-bambu-gray">
              {t('queue.nextInQueue')}
              {isAlternative && (
                <span
                  className="ml-1.5 px-1.5 py-0.5 rounded bg-bambu-dark-tertiary text-bambu-gray-light"
                  title={t('queue.alternativeHint', { model: firstChoice })}
                >
                  {t('queue.alternative')}
                </span>
              )}
            </p>
            <p className="text-sm text-white truncate">
              {nextItem ? queueItemDisplayName(nextItem) : ''}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          <span className="text-xs text-bambu-gray flex items-center gap-1">
            <Clock className="w-3 h-3" />
            {nextItem?.scheduled_time ? formatRelativeTime(nextItem.scheduled_time, 'system', t) : t('time.waiting')}
          </span>
          {totalPending > 1 && (
            <span className="text-xs px-1.5 py-0.5 bg-yellow-100 dark:bg-yellow-400/20 text-yellow-700 dark:text-yellow-400 rounded">
              +{totalPending - 1}
            </span>
          )}
          <ChevronRight className="w-4 h-4 text-bambu-gray" />
        </div>
      </div>
    </Link>
  );
}
