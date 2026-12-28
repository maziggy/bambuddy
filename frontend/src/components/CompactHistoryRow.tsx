import {
  CheckCircle,
  XCircle,
  SkipForward,
  Ban,
  RefreshCw,
  Trash2,
  Printer,
  Timer,
  Layers,
  User,
  AlertCircle,
  Weight,
  CircleHelp,
} from 'lucide-react';
import { queueItemThumbnailUrl } from '../utils/queueItemThumbnail';
import { type TimeFormat, formatDuration, formatRelativeTime } from '../utils/date';
import type { PrintQueueItem, Permission } from '../api/client';
import { Button } from './Button';
import { ThumbnailHoverPreview } from './ThumbnailHoverPreview';
import { QueueFilamentNotes } from './QueueFilamentNotes';
import { queueItemDisplayName } from '../utils/queueItemName';

const STATUS_CONFIG = {
  completed: { icon: CheckCircle, color: 'text-emerald-600 dark:text-emerald-400' },
  failed: { icon: XCircle, color: 'text-red-600 dark:text-red-400' },
  skipped: { icon: SkipForward, color: 'text-orange-600 dark:text-orange-400' },
  cancelled: { icon: Ban, color: 'text-gray-400' },
  outcome_unknown: { icon: CircleHelp, color: 'text-bambu-gray-light' },
} as const;

/** Bambu encodes "no filament" as transparent/zeroed RGBA. The slicer's
 *  filament_color is a hex string like "RRGGBBAA" or "RRGGBB"; treat all-zero
 *  / unparsable as no swatch. */
function normalizeFilamentColor(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const clean = raw.startsWith('#') ? raw.slice(1) : raw;
  if (/^0{6,8}$/.test(clean)) return null;
  if (!/^[0-9a-fA-F]{6,8}$/.test(clean)) return null;
  return `#${clean.slice(0, 6)}`;
}

export function CompactHistoryRow({
  item,
  onRequeue,
  onRemove,
  timeFormat = 'system',
  hasPermission,
  canModify,
  t,
}: {
  item: PrintQueueItem;
  onRequeue: () => void;
  onRemove: () => void;
  timeFormat?: TimeFormat;
  hasPermission: (permission: Permission) => boolean;
  canModify: (resource: 'queue' | 'archives' | 'library', action: 'update' | 'delete' | 'reprint', createdById: number | null | undefined) => boolean;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  const config = STATUS_CONFIG[item.status as keyof typeof STATUS_CONFIG] || STATUS_CONFIG.cancelled;
  const StatusIcon = config.icon;
  const displayName = queueItemDisplayName(item);

  const thumbnailUrl = queueItemThumbnailUrl(item);

  const completedTime = item.completed_at || item.created_at;
  const filamentColor = normalizeFilamentColor(item.filament_color);
  const unknownOutcome = item.status === 'outcome_unknown';
  const filamentMass = !unknownOutcome && item.filament_used_grams ? Math.round(item.filament_used_grams) : null;
  // Failed and skipped prints carry the diagnostic in error_message; surface
  // it inline so the user doesn't have to reopen the row to see why.
  const showErrorMessage = !!item.error_message
    && (item.status === 'failed' || item.status === 'skipped');

  return (
    <div className={`px-3 py-2 bg-bambu-dark-secondary rounded-lg border border-bambu-dark-tertiary`}>
      {/* Top row — status / thumb / name / time / actions */}
      <div className="flex items-center gap-2 sm:gap-3">
        <StatusIcon className={`w-4 h-4 shrink-0 ${config.color}`} />

        <ThumbnailHoverPreview src={thumbnailUrl} className="h-8 w-8 shrink-0 overflow-hidden rounded bg-bambu-dark">
          {thumbnailUrl ? (
            <img src={thumbnailUrl} alt="" className="h-full w-full object-cover" />
          ) : (
            <div className="flex h-full w-full items-center justify-center text-bambu-gray">
              <Layers className="h-4 w-4" />
            </div>
          )}
        </ThumbnailHoverPreview>

        <span className="text-sm text-white font-medium truncate min-w-0 flex-1">
          {displayName}
        </span>

        <span
          className="text-xs text-bambu-gray shrink-0"
          title={completedTime ?? undefined}
        >
          {formatRelativeTime(completedTime, timeFormat, t)}
        </span>

        <div className="flex items-center gap-0.5 shrink-0">
          <Button
            variant="ghost"
            size="sm"
            onClick={onRequeue}
            disabled={!hasPermission('queue:create')}
            title={!hasPermission('queue:create') ? t('queue.permissions.noRequeue') : t('queue.actions.requeue')}
            className="text-bambu-green hover:text-bambu-green/80 hover:bg-bambu-green/10 p-1.5"
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={onRemove}
            disabled={!canModify('queue', 'delete', item.created_by_id)}
            title={!canModify('queue', 'delete', item.created_by_id) ? t('queue.permissions.noRemove') : t('common.remove')}
            className="p-1.5"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </Button>
        </div>
      </div>

      {/* Meta row — printer / filament / duration / user. Indented under the
          thumbnail so it lines up with the name. */}
      <div className="mt-1 ml-[3.25rem] flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-bambu-gray">
        {item.label && <span className="wrap-anywhere">{t('queue.orderLabel')} · {item.label}</span>}
        {unknownOutcome && <span>{t('archives.runLog.status.outcome_unknown')}</span>}
        {item.printer_name && (
          <span className="flex items-center gap-1 shrink-0">
            <Printer className="w-3 h-3" />
            <span className="truncate max-w-[100px] sm:max-w-[140px]">{item.printer_name}</span>
          </span>
        )}
        {(filamentColor || filamentMass) && (
          <span className="flex items-center gap-1 shrink-0">
            {filamentColor ? (
              <span
                className="inline-block w-2.5 h-2.5 rounded-full border border-white/15"
                style={{ backgroundColor: filamentColor }}
                aria-hidden
              />
            ) : (
              <Weight className="w-3 h-3" />
            )}
            <span className="truncate">
              {filamentMass ? `${filamentMass}g` : null}
              {filamentMass && item.filament_type ? ` ${item.filament_type}` : null}
              {!filamentMass && item.filament_type ? item.filament_type : null}
            </span>
          </span>
        )}
        {!unknownOutcome && item.print_time_seconds && (
          <span className="flex items-center gap-1 shrink-0">
            <Timer className="w-3 h-3" />
            {formatDuration(item.print_time_seconds)}
          </span>
        )}
        {item.created_by_username && (
          <span
            className="flex items-center gap-1 shrink-0"
            title={t('queue.addedBy', { name: item.created_by_username })}
          >
            <User className="w-3 h-3" />
            <span className="truncate max-w-[120px]">{item.created_by_username}</span>
          </span>
        )}
      </div>

      {item.color_substitutions?.length ? (
        <div className="ml-[3.25rem]"><QueueFilamentNotes item={item} t={t} /></div>
      ) : null}

      {/* Error message — only rendered on failed/skipped rows. */}
      {showErrorMessage && (
        <div className="mt-1 ml-[3.25rem] flex items-start gap-1 text-xs text-red-700 dark:text-red-400">
          <AlertCircle className="w-3 h-3 mt-0.5 shrink-0" />
          <span className="break-words">{item.error_message}</span>
        </div>
      )}
    </div>
  );
}
