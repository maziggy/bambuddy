import { useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Palette, Play, ShieldAlert, PowerOff, Loader2, SquareStack, PackagePlus, ArchiveRestore, MemoryStick, ListTodo, AlertCircle, PlayCircle, Layers } from 'lucide-react';
import { api, ApiError } from '../api/client';
import type { QueueTodo, QueueTodoEntry, QueueTodoFilament, QueueTodoGroup, QueueTodoKind } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { ConfirmModal } from './ConfirmModal';
import { PlateClearedIcon } from './icons/PlateClearedIcon';
import { QUEUE_TODO_KEY } from '../hooks/useQueueTodo';
import { useStartQueueItem } from '../hooks/useStartQueueItem';
import { formatAssignmentSlotLabel } from '../utils/amsHelpers';
import { BUILD_PLATES_QUERY_KEY } from '../utils/buildPlates';

const KIND_ICON: Record<QueueTodoKind, React.ComponentType<{ className?: string }>> = {
  plate_clear: PlateClearedIcon,
  swap_plate: Layers,
  plate_changer_empty: SquareStack,
  no_sd_card: MemoryStick,
  load_filament: Palette,
  start_staged: Play,
  sensor_interlock: ShieldAlert,
  power_on_failed: PowerOff,
  last_print_failed: AlertCircle,
  restore_file: ArchiveRestore,
};

const KIND_TEXT_KEY: Record<QueueTodoKind, string> = {
  plate_clear: 'queueTodo.kind.plateClear',
  swap_plate: 'queueTodo.kind.swapPlate',
  plate_changer_empty: 'queueTodo.kind.plateChangerEmpty',
  no_sd_card: 'queueTodo.kind.noSdCard',
  load_filament: 'queueTodo.kind.loadFilament',
  start_staged: 'queueTodo.kind.startStaged',
  sensor_interlock: 'queueTodo.kind.sensorInterlock',
  power_on_failed: 'queueTodo.kind.powerOnFailed',
  last_print_failed: 'queueTodo.kind.lastPrintFailed',
  restore_file: 'queueTodo.kind.restoreFile',
};

// "Not enough PLA Red: A2 has 12 g, the job needs 30 g" for a spool that holds
// too little (#3137). The tray and the amounts are left out when not known.
function shortText(t: TFunction, f: QueueTodoFilament, printerModel?: string | null): string {
  const filament = [f.type, f.color_name].filter(Boolean).join(' ');
  const trays = f.short_trays ?? [];
  if (trays.length === 0) return t('queueTodo.short.plain', { filament });
  // As the printer card names the slot, the external inputs of a rack printer included.
  const slots = trays
    .map((tray) => formatAssignmentSlotLabel({ ams_id: tray.ams_id, tray_id: tray.tray_id, printer_model: printerModel }))
    .join(' + ');
  const [tray] = trays;
  if (trays.length > 1 || typeof tray.remaining_grams !== 'number') {
    return t('queueTodo.short.in', { filament, slots });
  }
  const remaining = Math.round(tray.remaining_grams);
  return typeof f.required_grams === 'number'
    ? t('queueTodo.short.hasGramsNeeds', { filament, slots, remaining, required: Math.round(f.required_grams) })
    : t('queueTodo.short.hasGrams', { filament, slots, remaining });
}

function EntryRow({ group, entry, onNavigate, onOpenQueue, onStart, startPending, overlayZIndex }: {
  group: QueueTodoGroup;
  entry: QueueTodoEntry;
  onNavigate?: () => void;
  onOpenQueue?: () => void;
  onStart: (id: number) => void;
  startPending: boolean;
  overlayZIndex?: string;
}) {
  const { t } = useTranslation();
  const { hasPermission, hasAnyPermission } = useAuth();
  const { pathname } = useLocation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  // A kind this page does not know yet, from a backend updated while the tab
  // was open, shows as a plain entry instead of crashing the list (#3993).
  const Icon = KIND_ICON[entry.kind] ?? ListTodo;

  // Same call, permission and confirmation as the refill control on the printer card (#3575).
  const [showRefillConfirm, setShowRefillConfirm] = useState(false);
  const refillPlates = useMutation({
    mutationFn: () => api.refillPlates(group.printer_id as number),
    onSuccess: (updated) => {
      showToast(t('printers.plateChanger.refilledToast', { capacity: updated.plate_capacity }));
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
    onError: (error: Error) => {
      showToast(error.message || t('printers.plateChanger.refillFailed'), 'error');
      // Refused: the entry may no longer be true (#3968).
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
  });

  // Same call and permission as the Plate-is-clear button on the printer card.
  const clearPlate = useMutation({
    mutationFn: () => api.clearPlate(group.printer_id as number),
    onSuccess: () => {
      showToast(t('queue.clearPlateSuccess'));
      queryClient.invalidateQueries({ queryKey: ['printerStatus', group.printer_id] });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
    onError: (error: unknown) => {
      showToast(error instanceof ApiError && error.message ? error.message : t('queueTodo.actionFailed'), 'error');
      // Refused: the entry may no longer be true (#3968).
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
  });

  // Same call and permission as the plate picker on the printer card (#1306).
  // Nothing to confirm: a printer that is printing is not listed.
  const swapPlate = useMutation({
    mutationFn: (printerId: number) =>
      api.setInstalledPlate(printerId, entry.plate?.base_type ?? null, entry.plate?.pattern ?? null),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: BUILD_PLATES_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
    onError: (error: Error) => showToast(error.message || t('printers.buildPlate.swapFailed'), 'error'),
  });

  // Same call, permission and confirmation as the queue page's Resume banner (#4021).
  const [showResumeConfirm, setShowResumeConfirm] = useState(false);
  const resumeModel = useMutation({
    mutationFn: () => api.resumeModelQueueAfterFailure(entry.model as string),
    onSuccess: (result) => {
      showToast(t('queue.toast.resumedModelAfterFailure', { count: result.acknowledged }));
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
    onError: () => {
      showToast(t('queue.toast.resumeAfterFailureFailed'), 'error');
      queryClient.invalidateQueries({ queryKey: QUEUE_TODO_KEY });
    },
  });

  const canClearPlate = hasPermission('printers:clear_plate');
  // Per-job `can_start` comes from the backend (ownership and review rule);
  // the permissions only pick the reason shown on a disabled button.
  const awaitingReview = !hasAnyPermission('queue:update_all', 'queue:start_unreviewed');
  const startBlockedReason = awaitingReview
    ? t('queue.permissions.awaitingReview')
    : t('queue.permissions.noStartPrint');

  const jobs = entry.jobs;
  const modelPrinters =
    (entry.kind === 'load_filament' || entry.kind === 'last_print_failed' || entry.kind === 'swap_plate') && group.printer_id == null
      ? entry.printers
      : [];
  // Every filament of the entry is loaded but too little: a spool to replace, not one to load.
  const shortOnly =
    entry.kind === 'load_filament' && entry.filaments.length > 0 && entry.filaments.every((f) => f.short);
  const jobLabel = jobs.length > 2
    ? t('queueTodo.jobCount', { count: jobs.length })
    : jobs.map((j) => j.name).join(', ');

  let action: React.ReactNode = null;
  if (entry.kind === 'plate_clear' && group.printer_id != null) {
    action = canClearPlate ? (
      <button
        type="button"
        onClick={() => clearPlate.mutate()}
        disabled={clearPlate.isPending}
        className="flex items-center gap-1.5 px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30 disabled:opacity-50"
      >
        {clearPlate.isPending ? <Loader2 className="w-4 h-4 animate-spin" /> : <PlateClearedIcon className="w-4 h-4" />}
        {t('queueTodo.plateIsClear')}
      </button>
    ) : (
      <button
        type="button"
        disabled
        title={t('printers.permission.noControl')}
        className="flex items-center gap-1.5 px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-dark-tertiary text-bambu-gray opacity-50 cursor-not-allowed"
      >
        <PlateClearedIcon className="w-4 h-4" />
        {t('queueTodo.plateIsClear')}
      </button>
    );
  } else if (entry.kind === 'swap_plate' && entry.plate) {
    const canSwap = hasPermission('printers:control');
    action = (
      <div className="flex flex-wrap gap-2 min-w-0">
        {entry.printers.map((printer) => (
          <button
            key={printer.id}
            type="button"
            onClick={() => swapPlate.mutate(printer.id)}
            disabled={!canSwap || swapPlate.isPending}
            title={canSwap ? undefined : t('printers.permission.noControl')}
            className="flex items-center gap-1.5 min-w-0 max-w-full px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <Layers className="w-4 h-4 flex-shrink-0" />
            <span className="truncate">
              {entry.printers.length > 1
                ? t('queueTodo.plateSwappedOn', { printer: printer.name })
                : t('queueTodo.plateSwapped')}
            </span>
          </button>
        ))}
      </div>
    );
  } else if (entry.kind === 'plate_changer_empty' && group.printer_id != null) {
    action = canClearPlate ? (
      <button
        type="button"
        onClick={() => setShowRefillConfirm(true)}
        disabled={refillPlates.isPending}
        title={t('printers.plateChanger.refillTitle', { capacity: entry.plate_capacity })}
        className="flex items-center gap-1.5 px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30 disabled:opacity-50"
      >
        {refillPlates.isPending ? <Loader2 className="w-4 h-4 animate-spin" /> : <PackagePlus className="w-4 h-4" />}
        {t('printers.plateChanger.refill')}
      </button>
    ) : (
      <button
        type="button"
        disabled
        title={t('printers.permission.noControl')}
        className="flex items-center gap-1.5 px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-dark-tertiary text-bambu-gray opacity-50 cursor-not-allowed"
      >
        <PackagePlus className="w-4 h-4" />
        {t('printers.plateChanger.refill')}
      </button>
    );
  } else if (entry.kind === 'last_print_failed' && entry.model) {
    // Without queue:update_all there is no Resume, as on the queue page; the entry still says why.
    action = hasPermission('queue:update_all') ? (
      <button
        type="button"
        onClick={() => setShowResumeConfirm(true)}
        disabled={resumeModel.isPending}
        className="flex items-center gap-1.5 px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30 disabled:opacity-50"
      >
        {resumeModel.isPending ? <Loader2 className="w-4 h-4 animate-spin" /> : <PlayCircle className="w-4 h-4" />}
        {t('queue.resumeAfterFailure.button')}
      </button>
    ) : null;
  } else if (entry.kind === 'restore_file') {
    // The job cannot start until its file is back in the library (#3968).
    action = (
      <Link to="/files/trash" onClick={onNavigate} className="text-sm text-bambu-green hover:underline">
        {t('queueTodo.openTrash')}
      </Link>
    );
  } else if (entry.kind === 'start_staged') {
    action = (
      <div className="flex flex-wrap gap-2 min-w-0">
        {jobs.map((job) => {
          const label = jobs.length > 1 ? `${t('queue.actions.startPrint')}: ${job.name}` : t('queue.actions.startPrint');
          return (
            <button
              key={job.id}
              type="button"
              onClick={() => onStart(job.id)}
              disabled={!job.can_start || startPending}
              title={!job.can_start ? startBlockedReason : label}
              aria-label={label}
              className="flex items-center gap-1.5 min-w-0 max-w-full px-3 py-1.5 min-h-[36px] text-sm rounded-md bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <Play className="w-4 h-4 flex-shrink-0" />
              <span className="truncate">{label}</span>
            </button>
          );
        })}
      </div>
    );
  } else if (group.printer_id != null) {
    action = (
      <Link
        to={`/#printer-card-${group.printer_id}`}
        onClick={onNavigate}
        className="text-sm text-bambu-green hover:underline"
      >
        {t('queueTodo.openPrinter')}
      </Link>
    );
  } else if (onOpenQueue) {
    action = (
      <button type="button" onClick={onOpenQueue} className="text-sm text-bambu-green hover:underline">
        {t('queueTodo.openQueue')}
      </button>
    );
  } else if (pathname !== '/queue') {
    action = (
      <Link to="/queue" onClick={onNavigate} className="text-sm text-bambu-green hover:underline">
        {t('queueTodo.openQueue')}
      </Link>
    );
  }

  return (
    <li data-testid={`todo-entry-${entry.kind}`} className="flex items-start gap-3 py-2">
      <Icon className="w-5 h-5 mt-0.5 flex-shrink-0 text-yellow-500" />
      <div className="flex-1 min-w-0 space-y-1">
        <div className="text-sm text-white break-words">
          {modelPrinters.length > 0 ? (
            <>
              {t(
                entry.kind === 'last_print_failed'
                  ? 'queueTodo.kind.lastPrintFailedOn'
                  : entry.kind === 'swap_plate'
                    ? 'queueTodo.kind.swapPlateOn'
                    : shortOnly
                      ? 'queueTodo.kind.replaceSpoolOn'
                      : 'queueTodo.kind.loadFilamentOn',
                { plate: entry.plate?.label },
              )}{' '}
              {modelPrinters.map((p, i) => (
                <span key={p.id}>
                  {i > 0 && ` ${t('queueTodo.or')} `}
                  <Link to={`/#printer-card-${p.id}`} onClick={onNavigate} className="text-bambu-green hover:underline">
                    {p.name}
                  </Link>
                </span>
              ))}
            </>
          ) : (
            t(shortOnly ? 'queueTodo.kind.replaceSpool' : (KIND_TEXT_KEY[entry.kind] ?? 'queueTodo.title'), { plate: entry.plate?.label })
          )}
        </div>
        {(entry.kind === 'sensor_interlock' || entry.kind === 'restore_file') && entry.detail && (
          <div className="text-xs text-bambu-gray-light">{entry.detail}</div>
        )}
        {entry.plate?.fitted && (
          <div className="text-xs text-bambu-gray-light">{t('queueTodo.plateFitted', { plate: entry.plate.fitted })}</div>
        )}
        {entry.kind === 'last_print_failed' && (
          <div className="text-xs text-bambu-gray-light">{t('queueTodo.lastPrintFailedHint')}</div>
        )}
        {entry.kind === 'load_filament' && (
          <ul className="flex flex-wrap gap-x-3 gap-y-1">
            {entry.filaments.map((f, i) => (
              <li key={i} className="flex items-center gap-1.5 text-xs text-bambu-gray-light">
                {f.color && (
                  <span
                    data-testid="todo-swatch"
                    role="img"
                    title={f.color_name || f.color}
                    aria-label={f.color_name || f.color}
                    className="inline-block flex-shrink-0 w-3.5 h-3.5 rounded-full border border-white/30"
                    style={{ backgroundColor: f.color }}
                  />
                )}
                {f.short ? (
                  <span data-testid="todo-short" className="min-w-0 break-words">{shortText(t, f, group.printer_model)}</span>
                ) : (
                  <span>{[f.type, f.color_name].filter(Boolean).join(' ')}</span>
                )}
                {(f.nozzle === 0 || f.nozzle === 1) && (
                  <span data-testid="todo-nozzle">
                    ({t(f.nozzle === 1 ? 'printModal.leftNozzleTooltip' : 'printModal.rightNozzleTooltip')})
                  </span>
                )}
                {f.no_stock && (
                  <span className="text-red-400">({t('queueTodo.noStock')})</span>
                )}
              </li>
            ))}
          </ul>
        )}
        <div className="text-xs text-bambu-gray truncate max-w-full" title={jobs.map((j) => j.name).join(', ')}>
          {jobLabel}
        </div>
        {action}
      </div>
      {showResumeConfirm && entry.model && (
        <ConfirmModal
          title={t('queue.resumeAfterFailure.confirmTitle')}
          message={t('queue.resumeModelAfterFailure.confirmMessage', { model: entry.model })}
          confirmText={t('queue.resumeAfterFailure.button')}
          variant="warning"
          overlayZIndex={overlayZIndex}
          onConfirm={() => {
            resumeModel.mutate();
            setShowResumeConfirm(false);
          }}
          onCancel={() => setShowResumeConfirm(false)}
        />
      )}
      {/* At 0 the queue holds every job for this printer, so the reset must not happen on a stray tap. */}
      {showRefillConfirm && entry.plate_capacity != null && (
        <ConfirmModal
          title={t('printers.plateChanger.refillConfirmTitle')}
          message={t('printers.plateChanger.refillConfirmMessage', { capacity: entry.plate_capacity })}
          confirmText={t('printers.plateChanger.refill')}
          variant="warning"
          overlayZIndex={overlayZIndex}
          onConfirm={() => {
            refillPlates.mutate();
            setShowRefillConfirm(false);
          }}
          onCancel={() => setShowRefillConfirm(false)}
        />
      )}
    </li>
  );
}

interface QueueTodoListProps {
  todo: QueueTodo | undefined;
  // Closes a surrounding panel when a link is followed.
  onNavigate?: () => void;
  // Queue page: shows the Queue tab. "Open queue" is then a button instead of a link.
  onOpenQueue?: () => void;
  // Lifts the filament confirmations above a surrounding panel.
  overlayZIndex?: string;
}

// Everything the queue waits on, grouped by printer. Renders nothing when empty (#3615).
export function QueueTodoList({ todo, onNavigate, onOpenQueue, overlayZIndex }: QueueTodoListProps) {
  const { t } = useTranslation();
  const { startMutation, modals } = useStartQueueItem(overlayZIndex);
  if (!todo || todo.count === 0 || todo.groups.length === 0) return null;
  return (
    <div className="space-y-3 min-w-0" data-testid="queue-todo-list">
      {modals}
      {todo.groups.filter((group) => group.entries.length > 0).map((group) => (
        <section
          key={group.printer_id ?? `model-${group.target_model}`}
          className="rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary p-3"
        >
          <h3 className="text-sm font-semibold text-white mb-1 truncate">
            {group.printer_id == null
              ? t('queueTodo.anyModel', { model: group.target_model ?? group.printer_name })
              : group.printer_name}
          </h3>
          <ul className="divide-y divide-bambu-dark-tertiary">
            {group.entries.map((entry, i) => (
              <EntryRow
                key={`${entry.kind}-${i}`}
                group={group}
                entry={entry}
                onNavigate={onNavigate}
                onOpenQueue={onOpenQueue}
                onStart={(id) => startMutation.mutate({ id })}
                startPending={startMutation.isPending}
                overlayZIndex={overlayZIndex}
              />
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
