import { useState, useMemo, useEffect, useCallback, createContext, useContext } from 'react';
import { PreheatStartNowButton, PreheatTemperatures } from '../components/QueuePreheat';
import { formatCountdown, preheatNoteText, preheatTimedOutText, useSoakSecondsLeft, useTickingNow } from '../utils/queuePreheat';
import { bulkUpdateToast } from '../utils/queueBulkUpdate';
import { useTranslation } from 'react-i18next';
import { keepPreviousData, useQuery, useQueries, useMutation, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import {
  DndContext,
  DragOverlay,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
} from '@dnd-kit/core';
import type { DragEndEvent, DragStartEvent } from '@dnd-kit/core';
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { queueItemDisplayName } from '../utils/queueItemName';
import { queueItemThumbnailUrl } from '../utils/queueItemThumbnail';
import {
  Clock,
  Trash2,
  Play,
  X,
  CheckCircle,
  XCircle,
  AlertCircle,
  Calendar,
  Printer,
  GripVertical,
  SkipForward,
  ExternalLink,
  Power,
  StopCircle,
  Pencil,
  RefreshCw,
  Copy,
  Timer,
  ListOrdered,
  Layers,
  ArrowUp,
  ArrowDown,
  Hand,
  Check,
  CheckSquare,
  Square,
  User,
  Pause,
  Weight,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  List,
  GanttChart,
  Code,
  Snail,
  Package,
  PackageOpen,
  Ungroup,
  Ban,
  PlayCircle,
  Workflow,
  ThumbsUp,
  Eraser,
  Spool,
  ListChecks,
  Flame,
  Tag,
  Wallet,
} from 'lucide-react';
import { api } from '../api/client';
import { PipelineRunsView } from './PipelineRunsPage';
import { type TimeFormat, formatETA, formatDuration, formatRelativeTime, parseUTCDate } from '../utils/date';
import { getBedTypeInfo } from '../utils/bedType';
import { getColorName } from '../utils/colors';
import { useFilamentNameByIdx } from '../components/PrintModal/useFilamentLabels';
import { plannedQueueFilaments, plansAgree, plateLabelOf, variantPlans } from '../utils/queuePlannedFilaments';
import type { PrintQueueItem, PrintQueueBulkUpdate, Permission, CalibrationMode, PrinterStatus, SlotSpoolIdentity } from '../api/client';
import { formatSlotLabel, getEmptySlotKind, isAmsHtUnit } from '../utils/amsHelpers';
import { locateTray, trayLayoutOf } from '../utils/trayIds';
import type { PlateMetadata } from '../types/plates';
import { Card } from '../components/Card';
import { FilamentSwatch } from '../components/FilamentSwatch';
import { Button } from '../components/Button';
import { ConfirmModal } from '../components/ConfirmModal';
import { PrintModal } from '../components/PrintModal';
import { useToast } from '../contexts/ToastContext';
import { QueueTodoList } from '../components/QueueTodoList';
import { useQueueTodo } from '../hooks/useQueueTodo';
import { useStartQueueItem } from '../hooks/useStartQueueItem';
import { useAuth } from '../contexts/AuthContext';
import { QueueStatsBar } from '../components/QueueStatsBar';
import { CompactHistoryRow } from '../components/CompactHistoryRow';
import { ColorSubstitutionNotes } from '../components/ColorSubstitutionNotes';
import { QueueTimelineView } from '../components/QueueTimelineView';
import { compareQueueOrder } from '../utils/queueOrder';
import { alternativeTimes, comparePrintTime } from '../utils/queuePrintTime';
import { BatchOrdersView } from '../components/BatchOrdersView';
import { ThumbnailHoverPreview } from '../components/ThumbnailHoverPreview';
import { buildLoadedFilaments, type LoadedFilament } from '../hooks/useFilamentMapping';
import { useExternalSlots } from '../utils/externalSlot';
import { hasGcodeSnippets, useUiSettings } from '../hooks/useUiSettings';
import { formatWaitingReason, isPlateConfirmationWaitingReason, isShortFilamentWaitingReason } from '../utils/waitingReason';
import { formatNumber } from '../utils/number';


type QueueFilamentDisplay = {
  slotId: number;
  type: string;
  color: string;
  colorName: string;
  slotLabel?: string;
  spoolName?: string;
  extraColors?: string;
  effectType?: string;
  subtype?: string;
  /** The stored mapping names a slot the printer reports as empty. */
  emptySlot?: boolean;
};

/**
 * Slot label for a mapped tray the printer positively reports as empty.
 *
 * The scheduler dispatches a stored mapping as-is, so a spool unloaded after
 * queueing leaves the job pointed at an empty slot. Returns undefined when the
 * status doesn't describe that slot (offline, still loading, unit removed) or
 * when the slot may still hold an unconfigured spool (a non-RFID spool has no
 * tray_type either, #2527), so the card only warns on a positive finding.
 */
function emptyMappedSlotLabel(status: PrinterStatus | undefined, trayId: number): string | undefined {
  if (!status?.connected) return undefined;
  // null for an external input: the external holder reports no presence signal
  // (the status route sends vt_tray without state / exists), so its emptiness
  // can't be confirmed.
  const located = locateTray(trayLayoutOf(status.ams, status.vt_tray), trayId);
  if (!located) return undefined;
  const [amsId, slot] = located;
  const isHt = isAmsHtUnit(amsId);
  const unit = status.ams?.find((ams) => ams.id === amsId);
  const tray = isHt ? unit?.tray[0] : unit?.tray.find((candidate) => candidate.id === slot);
  if (getEmptySlotKind(tray) !== 'physical') return undefined;
  return formatSlotLabel(amsId, slot, isHt, false, unit?.ams_type);
}

/**
 * The backup tray each mapped tray handed over to during the running print.
 *
 * With AMS Filament Backup on, a spool that runs out is replaced by an identical
 * one in another slot, and the job's stored mapping still names the empty slot.
 * The printer's tray log shows the switch: a tray the mapping doesn't name, right
 * after the tray it took over from. A backup that runs out in turn hands over
 * again, so the chain resolves to the slot the mapping named.
 */
function backupTrays(mapping: number[] | null | undefined, log: [number, number][] | undefined): Map<number, number> {
  const backups = new Map<number, number>();
  if (!mapping?.length || !log?.length) return backups;
  const mapped = new Set(mapping.filter((tray) => tray >= 0));
  // Backup tray -> the mapped tray it stands in for.
  const standsInFor = new Map<number, number>();
  let previous: number | undefined;
  for (const [tray] of log) {
    if (previous !== undefined && !mapped.has(tray) && !standsInFor.has(tray)) {
      const original = mapped.has(previous) ? previous : standsInFor.get(previous);
      if (original !== undefined) {
        standsInFor.set(tray, original);
        backups.set(original, tray);
      }
    }
    previous = tray;
  }
  return backups;
}

// An unmapped slot leads with its material too, so the card says what to load
// into the AMS before the job starts, not only which colour (#3742).
function queueFilamentLabel(filament: QueueFilamentDisplay): string {
  return filament.slotLabel
    ? [
        filament.slotLabel,
        filament.spoolName || filament.type,
        filament.colorName,
      ].filter(Boolean).join(' · ')
    : [filament.type, filament.colorName].filter(Boolean).join(' · ');
}

/**
 * Resolve the filament colours a queued job is actually configured to use.
 *
 * Plate metadata is the source of truth for which 3MF slots the selected plate
 * consumes. A queue-level override replaces only its matching slot, so a
 * multi-colour job can mix original 3MF colours and user-selected overrides
 * without losing either (#3132).
 */
function resolveQueueFilaments(
  item: PrintQueueItem,
  plates: PlateMetadata[],
  loadedFilaments: LoadedFilament[] = [],
  status?: PrinterStatus,
  emptyLabel = 'Empty',
  filamentNameByIdx: Record<string, string> = {},
): QueueFilamentDisplay[] {
  // A stored AMS mapping names the physical tray that will actually feed a 3MF
  // slot. Once its live tray data is available, that is more specific than
  // either the queue override or the original slice. When the printer reports
  // that tray as empty, keep the intended colour but say the slot is empty.
  // While the job prints, a slot whose spool ran out shows the backup spool the
  // printer switched to instead.
  const backups =
    item.status === 'printing' ? backupTrays(item.ams_mapping, status?.tray_change_log) : new Map<number, number>();
  const resolveSlot = (planned: QueueFilamentDisplay): QueueFilamentDisplay => {
    const slotId = planned.slotId;
    const storedTrayId = slotId > 0 ? item.ams_mapping?.[slotId - 1] : undefined;
    if (storedTrayId == null || storedTrayId < 0) return planned;
    const mappedTrayId = backups.get(storedTrayId) ?? storedTrayId;
    const loaded = loadedFilaments.find((filament) => filament.globalTrayId === mappedTrayId);
    if (loaded) {
      return {
        slotId,
        type: loaded.type,
        color: loaded.color,
        colorName: loaded.colorName,
        slotLabel: loaded.label,
        spoolName: loaded.spoolName,
        extraColors: loaded.extraColors,
        effectType: loaded.effectType,
        subtype: loaded.spoolSubtype,
      };
    }
    const emptySlotLabel = emptyMappedSlotLabel(status, mappedTrayId);
    if (emptySlotLabel) {
      return { ...planned, slotLabel: emptySlotLabel, spoolName: emptyLabel, emptySlot: true };
    }
    return planned;
  };

  const planned = plannedQueueFilaments(item.plate_id, item.filament_overrides, plates, filamentNameByIdx);
  if (planned) return planned.map(resolveSlot);

  // Last-resort compatibility fallback for older/simpler queue responses.
  if (item.filament_color) {
    return [
      resolveSlot({
        slotId: 1,
        type: item.filament_type ?? '',
        color: item.filament_color,
        colorName: getColorName(item.filament_color, item.filament_type),
      }),
    ];
  }

  return [];
}

/** The filaments of a queued job: named swatches, or compact swatches past two. */
function QueueFilamentList({ filaments }: { filaments: QueueFilamentDisplay[] }) {
  return filaments.length > 2 ? (
    <span
      data-testid="queue-filament-compact"
      className="flex items-center gap-0.5 flex-shrink-0"
      title={filaments.map(queueFilamentLabel).join('\n')}
      // The tooltip needs a hover; touch screens and screen readers
      // get the same lines through the accessible name instead.
      role="img"
      aria-label={filaments.map(queueFilamentLabel).join(', ')}
    >
      {filaments.map((filament) => (
        <FilamentSwatch
          key={`filament-${filament.slotId}`}
          rgba={filament.color}
          extraColors={filament.extraColors}
          effectType={filament.effectType}
          subtype={filament.subtype}
          className="w-2.5 h-2.5 sm:w-3 sm:h-3 pointer-events-none"
          effectSize="table"
        />
      ))}
      {filaments.some((filament) => filament.emptySlot) && (
        <AlertCircle
          className="w-3 h-3 ml-0.5 text-yellow-700 dark:text-yellow-400"
          aria-hidden="true"
        />
      )}
    </span>
  ) : (
    filaments.map((filament) => {
      const mappedLabel = queueFilamentLabel(filament);
      return (
        <span
          key={`filament-${filament.slotId}`}
          className="flex items-center gap-1 sm:gap-1.5 min-w-0"
          title={mappedLabel}
        >
          <FilamentSwatch
            rgba={filament.color}
            extraColors={filament.extraColors}
            effectType={filament.effectType}
            subtype={filament.subtype}
            className="w-3 h-3 sm:w-3.5 sm:h-3.5"
            effectSize="table"
          />
          <span
            className={`truncate max-w-[110px] sm:max-w-[260px]${
              filament.emptySlot ? ' text-yellow-700 dark:text-yellow-400' : ''
            }`}
          >
            {mappedLabel}
          </span>
        </span>
      );
    })
  );
}

function formatWeight(g: number, useKg = false): string {
  if (useKg && g >= 1000) return `${formatNumber(g / 1000, 1)}kg`;
  return `${Math.round(g)}g`;
}

function StatusBadge({ status, waitingReason, printerState, preheatStage, t }: { status: PrintQueueItem['status']; waitingReason?: string | null; printerState?: string | null; preheatStage?: 'preheat' | 'soak'; t: (key: string) => string }) {
  // Heating its printer before it is sent (#3839).
  if (status === 'pending' && preheatStage) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium border text-orange-700 dark:text-orange-400 bg-orange-50 dark:bg-orange-400/10 border-orange-200 dark:border-orange-400/20">
        <Flame className="w-3.5 h-3.5" />
        {preheatStage === 'soak' ? t('queue.status.heatSoak') : t('queue.status.preheating')}
      </span>
    );
  }

  // Special case: pending with waiting_reason shows as "Waiting"
  if (status === 'pending' && waitingReason) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium border text-purple-700 dark:text-purple-400 bg-purple-50 dark:bg-purple-400/10 border-purple-200 dark:border-purple-400/20">
        <Clock className="w-3.5 h-3.5" />
        {t('queue.status.waiting')}
      </span>
    );
  }

  // Special case: printing but printer is paused
  if (status === 'printing' && printerState === 'PAUSE') {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium border text-yellow-700 dark:text-yellow-400 bg-yellow-50 dark:bg-yellow-400/10 border-yellow-200 dark:border-yellow-400/20">
        <Pause className="w-3.5 h-3.5" />
        {t('queue.status.paused')}
      </span>
    );
  }

  const config = {
    pending: { icon: Clock, color: 'text-status-warning bg-status-warning/10 border-status-warning/20', label: t('queue.status.pending') },
    printing: { icon: Play, color: 'text-blue-700 dark:text-blue-400 bg-blue-50 dark:bg-blue-400/10 border-blue-200 dark:border-blue-400/20', label: t('queue.status.printing') },
    completed: { icon: CheckCircle, color: 'text-status-ok bg-status-ok/10 border-status-ok/20', label: t('queue.status.completed') },
    failed: { icon: XCircle, color: 'text-status-error bg-status-error/10 border-status-error/20', label: t('queue.status.failed') },
    skipped: { icon: SkipForward, color: 'text-orange-700 dark:text-orange-400 bg-orange-50 dark:bg-orange-400/10 border-orange-200 dark:border-orange-400/20', label: t('queue.status.skipped') },
    cancelled: { icon: X, color: 'text-gray-400 bg-gray-400/10 border-gray-400/20', label: t('queue.status.cancelled') },
  };

  const { icon: Icon, color, label } = config[status];

  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium border ${color}`}>
      <Icon className="w-3.5 h-3.5" />
      {label}
    </span>
  );
}

// Bulk edit modal for multiple queue items
function BulkEditModal({
  selectedCount,
  printers,
  onSave,
  onClose,
  isSaving,
  canControlPrinter,
  canClearPlate,
  hasGcodeSnippets,
  t,
}: {
  selectedCount: number;
  printers: { id: number; name: string; nozzle_count?: number }[];
  onSave: (data: Partial<PrintQueueBulkUpdate>) => void;
  onClose: () => void;
  isSaving: boolean;
  canControlPrinter: boolean;
  /** Without it plate clearing can be switched off, not on (#3576). */
  canClearPlate: boolean;
  hasGcodeSnippets: boolean;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  const [printerId, setPrinterId] = useState<number | null | 'unchanged'>('unchanged');
  const [manualStart, setManualStart] = useState<boolean | 'unchanged'>('unchanged');
  const [autoOffAfter, setAutoOffAfter] = useState<boolean | 'unchanged'>('unchanged');
  const [requirePreviousSuccess, setRequirePreviousSuccess] = useState<boolean | 'unchanged'>('unchanged');
  const [gcodeInjection, setGcodeInjection] = useState<boolean | 'unchanged'>('unchanged');
  const [bedLevelling, setBedLevelling] = useState<CalibrationMode | 'unchanged'>('unchanged');
  const [flowCali, setFlowCali] = useState<CalibrationMode | 'unchanged'>('unchanged');
  const [vibrationCali, setVibrationCali] = useState<boolean | 'unchanged'>('unchanged');
  const [layerInspect, setLayerInspect] = useState<boolean | 'unchanged'>('unchanged');
  const [timelapse, setTimelapse] = useState<boolean | 'unchanged'>('unchanged');
  const [useAms, setUseAms] = useState<boolean | 'unchanged'>('unchanged');
  const [confirmOutcome, setConfirmOutcome] = useState<boolean | 'unchanged'>('unchanged');
  const [clearsPlate, setClearsPlate] = useState<boolean | 'unchanged'>('unchanged');
  const [externalSpoolOnly, setExternalSpoolOnly] = useState<boolean | 'unchanged'>('unchanged');
  const [nozzleOffsetCali, setNozzleOffsetCali] = useState<CalibrationMode | 'unchanged'>('unchanged');
  // The jobs' own label (#3847): set one for all of them, or remove it.
  const [labelMode, setLabelMode] = useState<'unchanged' | 'set' | 'clear'>('unchanged');
  const [labelText, setLabelText] = useState('');

  // Show the dual-nozzle-only toggle when the user has at least one
  // dual-nozzle printer registered (H2D/H2D Pro/H2C/X2D). Single-nozzle
  // queues never see it — the MQTT layer ignores the field anyway.
  const hasDualNozzlePrinter = printers.some(p => p.nozzle_count === 2);

  const handleSave = () => {
    const data: Partial<PrintQueueBulkUpdate> = {};
    if (printerId !== 'unchanged') data.printer_id = printerId;
    if (manualStart !== 'unchanged') data.manual_start = manualStart;
    if (autoOffAfter !== 'unchanged') data.auto_off_after = autoOffAfter;
    if (requirePreviousSuccess !== 'unchanged') data.require_previous_success = requirePreviousSuccess;
    if (gcodeInjection !== 'unchanged') data.gcode_injection = gcodeInjection;
    if (bedLevelling !== 'unchanged') data.bed_levelling = bedLevelling;
    if (flowCali !== 'unchanged') data.flow_cali = flowCali;
    if (vibrationCali !== 'unchanged') data.vibration_cali = vibrationCali;
    if (layerInspect !== 'unchanged') data.layer_inspect = layerInspect;
    if (timelapse !== 'unchanged') data.timelapse = timelapse;
    if (useAms !== 'unchanged') data.use_ams = useAms;
    if (confirmOutcome !== 'unchanged') data.confirm_outcome = confirmOutcome;
    if (clearsPlate !== 'unchanged') data.clears_plate = clearsPlate;
    if (externalSpoolOnly !== 'unchanged') data.external_spool_only = externalSpoolOnly;
    if (nozzleOffsetCali !== 'unchanged') data.nozzle_offset_cali = nozzleOffsetCali;
    if (labelMode === 'set' && labelText.trim()) data.label = labelText;
    if (labelMode === 'clear') data.label = null;
    onSave(data);
  };

  const hasChanges = printerId !== 'unchanged' || manualStart !== 'unchanged' || autoOffAfter !== 'unchanged' ||
    requirePreviousSuccess !== 'unchanged' || bedLevelling !== 'unchanged' || flowCali !== 'unchanged' ||
    vibrationCali !== 'unchanged' || layerInspect !== 'unchanged' || timelapse !== 'unchanged' || useAms !== 'unchanged' ||
    confirmOutcome !== 'unchanged' || clearsPlate !== 'unchanged' || externalSpoolOnly !== 'unchanged' || nozzleOffsetCali !== 'unchanged' || gcodeInjection !== 'unchanged' || labelMode === 'clear' || (labelMode === 'set' && !!labelText.trim());

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm">
      <div className="bg-bambu-dark-secondary rounded-xl border border-bambu-dark-tertiary w-full max-w-lg max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between p-4 border-b border-bambu-dark-tertiary">
          <h2 className="text-lg font-semibold text-white">
            {t('queue.bulkEdit.title', { count: selectedCount })}
          </h2>
          <button onClick={onClose} className="p-1 hover:bg-bambu-dark rounded">
            <X className="w-5 h-5 text-bambu-gray" />
          </button>
        </div>

        <div className="p-4 space-y-4">
          <p className="text-sm text-bambu-gray">
            {t('queue.bulkEdit.description')}
          </p>

          {/* Printer Assignment */}
          <div>
            <label className="block text-sm font-medium text-white mb-2">{t('queue.bulkEdit.printer')}</label>
            <select
              value={printerId === null ? 'null' : printerId === 'unchanged' ? 'unchanged' : String(printerId)}
              onChange={(e) => {
                const val = e.target.value;
                if (val === 'unchanged') setPrinterId('unchanged');
                else if (val === 'null') setPrinterId(null);
                else setPrinterId(Number(val));
              }}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            >
              <option value="unchanged">{t('queue.bulkEdit.noChange')}</option>
              <option value="null">{t('queue.filter.unassigned')}</option>
              {printers.map(p => (
                <option key={p.id} value={p.id}>{p.name}</option>
              ))}
            </select>
          </div>

          {/* Label (#3847) */}
          <div>
            <label htmlFor="bulkLabelMode" className="block text-sm font-medium text-white mb-2">{t('printModal.label')}</label>
            <select
              id="bulkLabelMode"
              value={labelMode}
              onChange={(e) => setLabelMode(e.target.value as 'unchanged' | 'set' | 'clear')}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            >
              <option value="unchanged">{t('queue.bulkEdit.noChange')}</option>
              <option value="set">{t('queue.bulkEdit.labelSet')}</option>
              <option value="clear">{t('queue.bulkEdit.labelClear')}</option>
            </select>
            {labelMode === 'set' && (
              <input
                type="text"
                maxLength={100}
                value={labelText}
                onChange={(e) => setLabelText(e.target.value)}
                placeholder={t('printModal.labelPlaceholder')}
                aria-label={t('printModal.label')}
                className="mt-2 w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
              />
            )}
          </div>

          {/* Queue Options */}
          <div>
            <label className="block text-sm font-medium text-white mb-2">{t('queue.bulkEdit.queueOptions')}</label>
            <div className="space-y-2">
              <TriStateToggle label={t('queue.bulkEdit.staged')} value={manualStart} onChange={setManualStart} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.autoPowerOff')} value={autoOffAfter} onChange={setAutoOffAfter} disabled={!canControlPrinter} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.requirePrevious')} value={requirePreviousSuccess} onChange={setRequirePreviousSuccess} t={t} />
              {/* Same gate as the print modal's checkbox (#3058): hidden until an
                  admin has saved a snippet for some printer model, so the toggle
                  never promises an injection that has nothing to inject. */}
              {hasGcodeSnippets && (
                <TriStateToggle label={t('queue.bulkEdit.gcodeInjection')} value={gcodeInjection} onChange={setGcodeInjection} t={t} />
              )}
            </div>
          </div>

          {/* Print Options */}
          <div>
            <label className="block text-sm font-medium text-white mb-2">{t('queue.bulkEdit.printOptions')}</label>
            <div className="space-y-2">
              <CalibrationModeToggle label={t('queue.bulkEdit.bedLevelling')} value={bedLevelling} onChange={setBedLevelling} t={t} />
              <CalibrationModeToggle label={t('queue.bulkEdit.flowCalibration')} value={flowCali} onChange={setFlowCali} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.vibrationCalibration')} value={vibrationCali} onChange={setVibrationCali} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.layerInspection')} value={layerInspect} onChange={setLayerInspect} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.timelapse')} value={timelapse} onChange={setTimelapse} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.useAms')} value={useAms} onChange={setUseAms} t={t} />
              <TriStateToggle label={t('queue.bulkEdit.confirmOutcome')} value={confirmOutcome} onChange={setConfirmOutcome} t={t} />
              <div title={t('queue.bulkEdit.clearsPlateHint')}>
                <TriStateToggle
                  label={t('queue.bulkEdit.clearsPlate')}
                  value={clearsPlate}
                  onChange={setClearsPlate}
                  onDisabledTitle={canClearPlate ? undefined : t('printers.permission.noControl')}
                  t={t}
                />
                <p className="text-[11px] text-bambu-gray mt-0.5">{t('queue.bulkEdit.clearsPlateHint')}</p>
              </div>
              <div title={t('queue.bulkEdit.externalSpoolHint')}>
                <TriStateToggle
                  label={t('queue.bulkEdit.externalSpool')}
                  value={externalSpoolOnly}
                  onChange={setExternalSpoolOnly}
                  t={t}
                />
                <p className="text-[11px] text-bambu-gray mt-0.5">{t('queue.bulkEdit.externalSpoolHint')}</p>
              </div>
              {hasDualNozzlePrinter && (
                <CalibrationModeToggle label={t('queue.bulkEdit.nozzleOffsetCali')} value={nozzleOffsetCali} onChange={setNozzleOffsetCali} t={t} />
              )}
            </div>
          </div>
        </div>

        <div className="flex justify-end gap-3 p-4 border-t border-bambu-dark-tertiary">
          <Button variant="secondary" onClick={onClose}>{t('common.cancel')}</Button>
          <Button
            onClick={handleSave}
            disabled={!hasChanges || isSaving}
          >
            {isSaving ? t('common.saving') : t('queue.bulkEdit.applyChanges')}
          </Button>
        </div>
      </div>
    </div>
  );
}

// Tri-state toggle for bulk edit (unchanged / on / off)
function TriStateToggle({
  label,
  value,
  onChange,
  disabled,
  onDisabledTitle,
  t,
}: {
  label: string;
  value: boolean | 'unchanged';
  onChange: (val: boolean | 'unchanged') => void;
  disabled?: boolean;
  /** Set, only "on" is disabled and shows this as its hint. */
  onDisabledTitle?: string;
  t: (key: string) => string;
}) {
  return (
    <div className={`flex items-center justify-between py-1 ${disabled ? 'opacity-50' : ''}`}>
      <span className="text-sm text-bambu-gray">{label}</span>
      <div className="flex items-center gap-1 bg-bambu-dark rounded-lg p-0.5">
        <button
          onClick={() => onChange('unchanged')}
          disabled={disabled}
          className={`px-2 py-1 text-xs rounded ${value === 'unchanged' ? 'bg-bambu-dark-tertiary text-white' : 'text-bambu-gray hover:text-white'} disabled:cursor-not-allowed`}
        >
          —
        </button>
        <button
          onClick={() => onChange(false)}
          disabled={disabled}
          className={`px-2 py-1 text-xs rounded ${value === false ? 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400' : 'text-bambu-gray hover:text-white'} disabled:cursor-not-allowed`}
        >
          {t('common.off')}
        </button>
        <button
          onClick={() => onChange(true)}
          disabled={disabled || !!onDisabledTitle}
          title={onDisabledTitle}
          className={`px-2 py-1 text-xs rounded ${value === true ? 'bg-bambu-green/20 text-bambu-green' : 'text-bambu-gray hover:text-white'} disabled:cursor-not-allowed ${onDisabledTitle ? 'opacity-50' : ''}`}
        >
          {t('common.on')}
        </button>
      </div>
    </div>
  );
}

// Four-state selector for the tri-state calibration options in bulk edit
// (unchanged / off / auto / on). Mirrors TriStateToggle's chrome.
function CalibrationModeToggle({
  label,
  value,
  onChange,
  t,
}: {
  label: string;
  value: CalibrationMode | 'unchanged';
  onChange: (val: CalibrationMode | 'unchanged') => void;
  t: (key: string) => string;
}) {
  const modes: Array<{ key: CalibrationMode | 'unchanged'; label: string; active: string }> = [
    { key: 'unchanged', label: '—', active: 'bg-bambu-dark-tertiary text-white' },
    { key: 'off', label: t('settings.calibrationMode_off'), active: 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400' },
    { key: 'auto', label: t('settings.calibrationMode_auto'), active: 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400' },
    { key: 'on', label: t('settings.calibrationMode_on'), active: 'bg-bambu-green/20 text-bambu-green' },
  ];
  return (
    <div className="flex items-center justify-between py-1">
      <span className="text-sm text-bambu-gray">{label}</span>
      <div className="flex items-center gap-1 bg-bambu-dark rounded-lg p-0.5">
        {modes.map(({ key, label: modeLabel, active }) => (
          <button
            key={key}
            onClick={() => onChange(key)}
            className={`px-2 py-1 text-xs rounded ${value === key ? active : 'text-bambu-gray hover:text-white'}`}
          >
            {modeLabel}
          </button>
        ))}
      </div>
    </div>
  );
}

// Sortable queue item for drag and drop
// Duplicate: queue another copy of queued or printing jobs, at the end of the queue (#3441). The
// backend clones each job, so the copy keeps what the queue response cannot carry (its project, an
// H2C rack pick, a virtual printer job's slicer mapping). The page provides the handler through
// context so every row can offer it without threading another prop through the pending/batch/printing
// lists. A row's copy leaves the current selection alone; only the bulk action clears it.
const QueueDuplicateContext = createContext<{ run: (items: PrintQueueItem[]) => void; busy: boolean } | null>(null);

/** Jobs a copy can be made of: queued or printing, with a file that outlives dispatch. */
function canDuplicate(item: PrintQueueItem): boolean {
  if (item.status !== 'pending' && item.status !== 'printing') return false;
  // A printer-card upload's temporary library file is deleted when the original dispatches (#2819).
  return !(item.cleanup_library_after_dispatch && !item.archive_id);
}

function SortableQueueItem({
  item,
  position,
  onEdit,
  onCancel,
  onRemove,
  onStop,
  onRequeue,
  onStart,
  onMoveUp,
  onMoveDown,
  timeFormat = 'system',
  isSelected = false,
  onToggleSelect,
  hasPermission,
  canModify,
  printerState,
  showEta = false,
  etaNow,
  t,
}: {
  item: PrintQueueItem;
  position?: number;
  onEdit: () => void;
  onCancel: () => void;
  onRemove: () => void;
  onStop: () => void;
  onRequeue: () => void;
  onStart: () => void;
  // Mobile tap-to-reorder (#2667). Undefined = at a list boundary (button
  // shown disabled) or reordering isn't available; the desktop drag handle
  // is unaffected. Move one step among siblings, then persist via reorder.
  onMoveUp?: () => void;
  onMoveDown?: () => void;
  timeFormat?: TimeFormat;
  isSelected?: boolean;
  onToggleSelect?: () => void;
  hasPermission: (permission: Permission) => boolean;
  canModify: (resource: 'queue' | 'archives' | 'library', action: 'update' | 'delete' | 'reprint', createdById: number | null | undefined) => boolean;
  printerState?: string | null;
  // Whether this item qualifies for an "if started now" ETA (#2740), and the
  // instant to measure it from. Both are decided by the page so every row on
  // screen quotes the same clock.
  showEta?: boolean;
  etaNow?: number;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  const { hasAnyPermission } = useAuth();
  const { data: uiSettings } = useUiSettings();
  // Their waiting jobs are started by someone who manages the queue (#1620)
  const awaitingReview = !hasAnyPermission('queue:update_all', 'queue:start_unreviewed');
  const hasPhysicalAmsMapping =
    item.printer_id != null && (item.ams_mapping?.some((trayId) => trayId >= 0) ?? false);

  // Printing rows already need live status for progress. A queued item with a
  // stored AMS mapping also needs it so the card can turn global tray ids into
  // the actual slot / colour that will feed the print (#3132). React Query
  // deduplicates rows sharing a printer.
  // A pending job on a printer may be the one heating it (#3839); the stage
  // comes with the printer status, which the WebSocket keeps current.
  const { data: status } = useQuery({
    queryKey: ['printerStatus', item.printer_id],
    queryFn: () => api.getPrinterStatus(item.printer_id!),
    refetchInterval: printerState === 'printing' ? 30000 : false,
    enabled: item.printer_id != null && (printerState === 'printing' || hasPhysicalAmsMapping || item.status === 'pending'),
  });
  const preheat = item.status === 'pending' && status?.queue_preheat?.queue_item_id === item.id ? status.queue_preheat : null;
  const soakSecondsLeft = useSoakSecondsLeft(preheat);

  // Inventory identity is display-only: printer telemetry knows the tray colour
  // and material but not that a third-party spool is e.g. "eSUN PLA Basic".
  // Reuse the same payload / key as PrintModal so a mapped queue row names the
  // physical spool consistently with the mapping picker.
  const { data: inventoryRemain } = useQuery({
    queryKey: ['printer-inventory-remain', item.printer_id],
    queryFn: () => api.getInventoryRemain(item.printer_id!),
    enabled: hasPhysicalAmsMapping,
    staleTime: 30 * 1000,
  });

  const slotSpools = useMemo(() => {
    const slots = inventoryRemain?.slot_materials;
    if (!slots?.length) return undefined;
    const map = new Map<number, SlotSpoolIdentity>();
    slots.forEach((slot) => {
      if (slot.spool) map.set(slot.global_tray_id, slot.spool);
    });
    return map.size > 0 ? map : undefined;
  }, [inventoryRemain]);

  // User-given names of the printer's external inputs, for the slot label (#3874)
  const { data: externalSlots } = useExternalSlots(item.printer_id, hasPhysicalAmsMapping);

  const loadedFilaments = useMemo(
    () => buildLoadedFilaments(status, slotSpools, undefined, externalSlots),
    [status, slotSpools, externalSlots],
  );

  // Determine if we're printing a library file
  const isLibraryFile = !!item.library_file_id && !item.archive_id;
  // Fetch archive plate details. Skip when the linked archive has been
  // soft-deleted (#1348 follow-up): its 3MF is gone from disk so the
  // /plates endpoint just 404-storms the queue page.
  const { data: archivePlatesData } = useQuery({
    queryKey: ['archive-plates', item.archive_id],
    queryFn: () => api.getArchivePlates(item.archive_id!),
    enabled: !!item.archive_id && !isLibraryFile && !item.archive_deleted,
  });

  // Fetch library file plate details
  const { data: libraryPlatesData } = useQuery({
    queryKey: ['library-file-plates', item.library_file_id],
    queryFn: () => api.getLibraryFilePlates(item.library_file_id!),
    enabled: isLibraryFile && !!item.library_file_id,
  });

  // Combine plates data from either source
  const platesData = isLibraryFile ? libraryPlatesData : archivePlatesData;
  const plates = platesData?.plates ?? [];
  const filamentNameByIdx = useFilamentNameByIdx();
  const itemFilaments = resolveQueueFilaments(
    item,
    plates,
    loadedFilaments,
    status,
    t('ams.empty'),
    filamentNameByIdx,
  );

  // A job with alternatives (#671) has no file of its own until one is
  // dispatched: each version prints its own plate in its own filaments (#3846).
  // One left after the other's file was purged counts too: the job still has
  // no colours of its own to show.
  const pendingVariants = (item.variants?.length ?? 0) > 0 && !item.printer_id ? item.variants! : [];
  const variantPlateQueries = useQueries({
    queries: pendingVariants.map((v) => ({
      queryKey: ['library-file-plates', v.library_file_id],
      queryFn: () => api.getLibraryFilePlates(v.library_file_id),
    })),
  });
  const plans = pendingVariants.length
    ? variantPlans(
        pendingVariants,
        variantPlateQueries.map((q) => q.data),
        (index) => t('queue.plateNumber', { index }),
        filamentNameByIdx,
      )
    : [];
  // One plate label and one set of colours when every version agrees,
  // otherwise one per model ("P1S: Red / P2S: Blue").
  const plansShared = plans.length > 0 && plansAgree(plans);
  const plansPerModel = plans.length > 0 && !plansShared;
  const queueFilaments = plansShared ? plans[0].filaments : plansPerModel ? [] : itemFilaments;
  // A held job keeps the file and plate of the version it was offered as; the
  // title must not name that plate for the whole job.
  const plateLabel = plans.length
    ? plansShared
      ? plans[0].plateLabel
      : null
    : plateLabelOf(platesData, item.plate_id, (index) => t('queue.plateNumber', { index }));

  const canReorder = hasPermission('queue:reorder');
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: item.id, disabled: item.status !== 'pending' || !canReorder });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
  };

  const isPrinting = item.status === 'printing';
  const isPending = item.status === 'pending';
  const isHistory = ['completed', 'failed', 'skipped', 'cancelled'].includes(item.status);
  const duplicate = useContext(QueueDuplicateContext);

  // This is an "if started now" estimate, not a cumulative queue forecast, so
  // it is only shown for items the page determined could actually start now
  // (see etaEligibleIds). etaNow is the caller's ticking clock — deriving the
  // ETA from it rather than from Date.now() keeps this render deterministic and
  // stops the value freezing at first paint.
  // A job heating its printer finishes after the rest of the wait too
  // (#3839): the soak left, or the whole soak while it still heats.
  const preheatWaitSeconds = preheat
    ? preheat.stage === 'soak'
      ? (soakSecondsLeft ?? 0)
      : preheat.soak_seconds
    : 0;
  // The page's clock only ticks while it shows ETAs of its own; a heating row
  // may not be one of them, so it keeps its own.
  const preheatNow = useTickingNow(preheat != null, 30000);
  const queueItemEta =
    isPending && (showEta || preheat) && item.print_time_seconds != null && item.print_time_seconds > 0
      ? formatETA((item.print_time_seconds + preheatWaitSeconds) / 60, timeFormat, t, preheat ? preheatNow : etaNow)
      : null;
  const preheatNote = preheatNoteText(item.preheat_note, t);
  // A job with alternatives, before a printer picks one (#3823).
  const itemAlternativeTimes = alternativeTimes(item);

  const isMobileSelectable = isPending && onToggleSelect;
  const thumbnailUrl = queueItemThumbnailUrl(item);

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={`
        group relative bg-bambu-dark-secondary rounded-xl border transition-all duration-200
        border-l-[3px] ${
          isPrinting ? 'border-l-blue-500' :
          isPending ? 'border-l-yellow-500' :
          item.status === 'completed' ? 'border-l-emerald-500' :
          item.status === 'failed' ? 'border-l-red-500' :
          'border-l-gray-500'
        }
        ${isDragging ? 'opacity-50 scale-[1.02] shadow-xl z-50' : ''}
        ${isPrinting ? 'border-blue-500/30 bg-gradient-to-r from-blue-500/5 to-transparent' : ''}
        ${isSelected && isMobileSelectable ? 'sm:border-bambu-dark-tertiary border-bambu-green/40' : ''}
        ${!isSelected && !isPrinting ? 'border-bambu-dark-tertiary hover:border-bambu-dark-tertiary/80' : ''}
        ${isMobileSelectable ? 'cursor-pointer sm:cursor-default' : ''}
      `}
      onClick={isMobileSelectable ? () => {
        if (window.innerWidth < 640) onToggleSelect();
      } : undefined}
    >
      {/* Mobile selected left accent bar */}
      {isMobileSelectable && isSelected && (
        <div className="sm:hidden absolute left-0 top-3 bottom-3 w-1 rounded-full bg-bambu-green" />
      )}

      <div className="flex items-start sm:items-center gap-2 sm:gap-4 p-3 sm:p-4">
        {/* Mobile reorder arrows (#2667). The desktop drag handle is hidden on
            phones and touch-drag is unreliable there, so pending rows get
            tap-to-move up/down controls instead. Shown only below `sm`. */}
        {isPending && (onMoveUp || onMoveDown) && (
          <div
            className="flex sm:hidden flex-col shrink-0 -my-1"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              type="button"
              onClick={onMoveUp}
              disabled={!onMoveUp}
              title={t('queue.moveUp')}
              aria-label={t('queue.moveUp')}
              className="flex items-center justify-center w-8 h-7 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark disabled:opacity-25 disabled:hover:bg-transparent transition-colors"
            >
              <ChevronUp className="w-5 h-5" />
            </button>
            <button
              type="button"
              onClick={onMoveDown}
              disabled={!onMoveDown}
              title={t('queue.moveDown')}
              aria-label={t('queue.moveDown')}
              className="flex items-center justify-center w-8 h-7 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark disabled:opacity-25 disabled:hover:bg-transparent transition-colors"
            >
              <ChevronDown className="w-5 h-5" />
            </button>
          </div>
        )}

        {/* Mobile selection indicator — left accent bar only, no tick */}

        {/* Selection checkbox for pending items - hidden on mobile, tap card instead */}
        {isPending && onToggleSelect && (
          <button
            onClick={(e) => {
              e.stopPropagation();
              onToggleSelect();
            }}
            className={`hidden sm:flex items-center justify-center w-6 h-6 rounded border transition-colors shrink-0 ${
              isSelected
                ? 'bg-bambu-green border-bambu-green text-white'
                : 'border-white/30 bg-black/30 hover:border-bambu-green/50'
            }`}
          >
            {isSelected && <Check className="w-4 h-4" />}
          </button>
        )}

        {/* Drag handle or position number - hidden on mobile */}
        {isPending ? (
          <div
            {...attributes}
            {...listeners}
            className="hidden sm:flex items-center justify-center w-8 h-8 rounded-lg bg-bambu-dark cursor-grab active:cursor-grabbing hover:bg-bambu-dark-tertiary transition-colors touch-none shrink-0"
          >
            <GripVertical className="w-4 h-4 text-bambu-gray" />
          </div>
        ) : position !== undefined ? (
          <div className="hidden sm:flex items-center justify-center w-8 h-8 rounded-lg bg-bambu-dark text-bambu-gray text-sm font-medium shrink-0">
            #{position}
          </div>
        ) : (
          <div className="hidden sm:block w-8 shrink-0" />
        )}

        {/* Thumbnail - use plate-specific thumbnail if plate_id is set */}
        <ThumbnailHoverPreview
          src={thumbnailUrl}
          className="w-10 h-10 sm:w-14 sm:h-14 flex-shrink-0 bg-bambu-dark rounded-lg overflow-hidden"
        >
          {thumbnailUrl ? (
            <img src={thumbnailUrl} alt="" className="w-full h-full object-cover" />
          ) : (
            <div className="w-full h-full flex items-center justify-center text-bambu-gray">
              <Layers className="w-5 h-5 sm:w-6 sm:h-6" />
            </div>
          )}
        </ThumbnailHoverPreview>

        {/* Info */}
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <p className="text-sm sm:text-base text-white font-medium truncate">
              {queueItemDisplayName(item, (n) => t('common.plusNMore', { count: n }))}
              {plateLabel && ` • ${plateLabel}`}
            </p>
            {item.archive_id ? (
              <Link
                to={`/archives?highlight=${item.archive_id}`}
                className="text-bambu-gray hover:text-bambu-green transition-colors flex-shrink-0"
                title={t('queue.viewArchive')}
              >
                <ExternalLink className="w-3.5 h-3.5" />
              </Link>
            ) : item.library_file_id ? (
              <Link
                to={`/files?highlight=${item.library_file_id}`}
                className="text-bambu-gray hover:text-bambu-green transition-colors flex-shrink-0"
                title={t('queue.viewInFileManager')}
              >
                <ExternalLink className="w-3.5 h-3.5" />
              </Link>
            ) : null}
            {item.label && (
              <span
                data-testid="queue-item-label"
                className="flex-shrink min-w-0 truncate max-w-[160px] sm:max-w-[240px] inline-flex items-center gap-1 px-1.5 py-0.5 text-[10px] sm:text-xs bg-amber-100 dark:bg-amber-500/20 text-amber-800 dark:text-amber-300 rounded border border-amber-300 dark:border-amber-500/30"
                title={item.label}
              >
                <Tag className="w-3 h-3 flex-shrink-0" />
                <span className="truncate">{item.label}</span>
              </span>
            )}
            {item.batch_name && (
              <span className="flex-shrink-0 px-1.5 py-0.5 text-[10px] sm:text-xs bg-cyan-100 dark:bg-cyan-500/20 text-cyan-700 dark:text-cyan-300 rounded border border-cyan-300 dark:border-cyan-500/30">
                {item.batch_name}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs sm:text-sm text-bambu-gray">
            <span className={`flex items-center gap-1 sm:gap-1.5 ${item.printer_id === null && !item.target_model ? 'text-orange-700 dark:text-orange-400' : ''} ${item.target_model && !item.printer_id ? 'text-blue-700 dark:text-blue-400' : ''}`}>
              <Printer className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
              <span className="truncate max-w-[120px] sm:max-w-none">
              {/* A cross-model item (#671) is waiting on several models at once.
                  Showing only target_model would name whichever candidate is
                  first and read as a lie the moment the other one runs. */}
              {(item.variants?.length ?? 0) > 1 && !item.printer_id
                ? `${t('queue.filter.any')} ${item.variants!.map(v => v.target_model).join(' / ')}${item.target_location ? ` @ ${item.target_location}` : ''}`
                : item.target_model && !item.printer_id
                ? `${t('queue.filter.any')} ${[item.target_model, ...(item.extra_target_models ?? [])].join(' / ')}${item.target_location ? ` @ ${item.target_location}` : ''}${item.required_filament_types?.length ? ` (${item.required_filament_types.join(', ')})` : ''}`
                : item.printer_id === null
                  ? t('queue.filter.unassigned')
                  : (item.printer_name || `${t('common.printer')} #${item.printer_id}`)}
              </span>
            </span>
            {item.print_time_seconds && (
              <span
                className="flex items-center gap-1 sm:gap-1.5"
                data-testid="queue-item-print-time"
                // A job with alternatives lists each model's time (#3823).
                title={itemAlternativeTimes
                  ? [
                      t('queue.time.perModel'),
                      ...itemAlternativeTimes.times.map(
                        (a) => `${a.model}: ${a.seconds != null ? formatDuration(a.seconds) : '—'}`,
                      ),
                    ].join('\n')
                  : undefined}
              >
                <Timer className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
                {itemAlternativeTimes?.differs
                  ? t('queue.time.upTo', { duration: formatDuration(item.print_time_seconds) })
                  : formatDuration(item.print_time_seconds)}
              </span>
            )}
            {queueItemEta && (
              <span
                data-testid="queue-item-eta"
                className="text-bambu-green font-medium"
                title={t('queue.time.etaIfStartedNow')}
              >
                ETA {queueItemEta}
              </span>
            )}
            {item.filament_used_grams && (
              <span className="flex items-center gap-1 sm:gap-1.5">
                <Weight className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
                {formatWeight(item.filament_used_grams)}
              </span>
            )}
            {plansPerModel
              ? plans
                  .filter((plan) => plan.filaments.length > 0 || plan.plateLabel)
                  .map((plan) => (
                    <span
                      key={`variant-${plan.model}`}
                      data-testid="queue-variant-filaments"
                      className="flex items-center gap-1 sm:gap-1.5 min-w-0"
                    >
                      <span className="flex-shrink-0 font-medium">
                        {plan.plateLabel ? `${plan.model} · ${plan.plateLabel}:` : `${plan.model}:`}
                      </span>
                      <QueueFilamentList filaments={plan.filaments} />
                    </span>
                  ))
              : <QueueFilamentList filaments={queueFilaments} />}
            {(() => {
              // Build plate badge so the user knows which plate to mount before
              // walking to the printer (#1281). Hidden when the 3MF doesn't
              // carry curr_bed_type or the slicer used an unknown label.
              const bed = getBedTypeInfo(item.bed_type);
              if (!bed) return null;
              return (
                <span className="flex items-center gap-1 sm:gap-1.5" title={bed.label}>
                  <img src={bed.icon} alt="" className="w-3.5 h-3.5 sm:w-4 sm:h-4 object-contain" />
                  <span className="truncate max-w-[120px]">{bed.label}</span>
                </span>
              );
            })()}
            {item.created_by_username && (
              <span className="hidden sm:flex items-center gap-1.5" title={t('queue.addedBy', { name: item.created_by_username })}>
                <User className="w-3.5 h-3.5" />
                {item.created_by_username}
              </span>
            )}
            {/* Who the job is billed to, beside who added it (#4026) */}
            {uiSettings?.billing_enabled && item.cost_center_name && (
              <span
                data-testid="queue-item-cost-center"
                className="hidden sm:flex items-center gap-1.5"
                title={t('queue.costCenter', { name: item.cost_center_name })}
              >
                <Wallet className="w-3.5 h-3.5" />
                <span className="truncate max-w-[160px]">{item.cost_center_name}</span>
              </span>
            )}
            {/* A staged job shows its time too when it has one: it waits for that
                time and then for Play (#3819). Without one it waits for Play alone. */}
            {isPending && (!item.manual_start || !!item.scheduled_time) && (
              <span className="flex items-center gap-1.5">
                <Clock className="w-3.5 h-3.5" />
                {/* An item with no scheduled time used to render as "ASAP", which is the
                    name of a dispatch mode the user may well not have picked -- ASAP and
                    Queue differ only in insert position, and neither is stored on the
                    item, so the two are indistinguishable here. Someone who chose Queue
                    saw their row labelled ASAP and read it as Bambuddy overriding them
                    (#2557, #3018). This column answers "when does it run", so it now says
                    that instead of borrowing a mode name. */}
                {item.scheduled_time
                  ? ((parseUTCDate(item.scheduled_time)?.getTime() ?? 0) - Date.now() < -60000
                      ? t?.('queue.time.overdue') ?? 'Overdue'
                      : formatRelativeTime(item.scheduled_time, timeFormat, t))
                  : t?.('queue.time.whenFree') ?? 'When a printer is free'}
              </span>
            )}
          </div>

          {/* Options badges */}
          <div className="flex flex-wrap items-center gap-1.5 sm:gap-2 mt-1.5 sm:mt-2">
            {item.manual_start && (
              <span className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-purple-50 dark:bg-purple-500/10 text-purple-700 dark:text-purple-400 rounded-full border border-purple-200 dark:border-purple-500/20 flex items-center gap-1">
                <Hand className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                {awaitingReview ? t('queue.badges.awaitingReview') : t('queue.badges.staged')}
              </span>
            )}
            {item.require_previous_success && (
              <span className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-orange-50 dark:bg-orange-500/10 text-orange-700 dark:text-orange-400 rounded-full border border-orange-200 dark:border-orange-500/20">
                {t('queue.badges.requiresPrevious')}
              </span>
            )}
            {item.auto_off_after && (
              <span className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-blue-50 dark:bg-blue-500/10 text-blue-700 dark:text-blue-400 rounded-full border border-blue-200 dark:border-blue-500/20 flex items-center gap-1">
                <Power className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                {t('queue.badges.autoPowerOff')}
              </span>
            )}
            {item.gcode_injection && (
              <span className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-emerald-50 dark:bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 rounded-full border border-emerald-200 dark:border-emerald-500/20 flex items-center gap-1">
                <Code className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                {t('queue.badges.gcodeInjection')}
              </span>
            )}
            {item.confirm_outcome && (
              <span
                title={t('queue.badges.confirmOutcomeTitle')}
                className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-green-50 dark:bg-green-500/10 text-green-700 dark:text-green-400 rounded-full border border-green-200 dark:border-green-500/20 flex items-center gap-1"
              >
                <ThumbsUp className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                {t('queue.badges.confirmOutcome')}
              </span>
            )}
            {(() => {
              // Alternatives decide per slice which printer clears its own plate (#3576).
              // Only a pending job still has an open choice; once it runs or ends, the
              // item's own flag is the winner's value.
              const variants = item.status === 'pending' ? (item.variants ?? []) : [];
              const flagged = variants.filter((v) => v.clears_plate);
              const partial = variants.length > 1 && flagged.length > 0 && flagged.length < variants.length;
              if (!partial && !item.clears_plate) return null;
              return (
                <span
                  title={
                    partial
                      ? t('queue.badges.clearsPlatePartialTitle', { models: flagged.map((v) => v.target_model).join(' / ') })
                      : t('queue.badges.clearsPlateTitle')
                  }
                  className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-cyan-50 dark:bg-cyan-500/10 text-cyan-700 dark:text-cyan-300 rounded-full border border-cyan-200 dark:border-cyan-500/20 flex items-center gap-1"
                >
                  <Eraser className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                  {partial ? t('queue.badges.clearsPlatePartial') : t('queue.badges.clearsPlate')}
                </span>
              );
            })()}
            {(() => {
              // "External spool only" (#4128), per alternative as above.
              const variants = item.status === 'pending' ? (item.variants ?? []) : [];
              const flagged = variants.filter((v) => v.external_spool_only);
              const partial = variants.length > 1 && flagged.length > 0 && flagged.length < variants.length;
              if (!partial && !item.external_spool_only) return null;
              return (
                <span
                  title={
                    partial
                      ? t('queue.badges.externalSpoolPartialTitle', { models: flagged.map((v) => v.target_model).join(' / ') })
                      : t('queue.badges.externalSpoolTitle')
                  }
                  className="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 bg-cyan-50 dark:bg-cyan-500/10 text-cyan-700 dark:text-cyan-300 rounded-full border border-cyan-200 dark:border-cyan-500/20 flex items-center gap-1"
                >
                  <Spool className="w-2.5 h-2.5 sm:w-3 sm:h-3" />
                  {partial ? t('queue.badges.externalSpoolPartial') : t('queue.badges.externalSpool')}
                </span>
              );
            })()}
          </div>

          {/* Progress bar for printing items - TODO: integrate with WebSocket */}
          {isPrinting && status && (() => {
            // Gate progress/remaining/layer on printer actually running this print.
            // Between dispatch and RUNNING transition (H2D/P1 MQTT lag), status.progress
            // is stale from the previous print — showing 100% then snapping back to 0%
            // once the new print starts. Only trust these fields when state is active.
            const isActive = status.state === 'RUNNING' || status.state === 'PAUSE';
            const progress = isActive ? (status.progress || 0) : 0;
            const remaining = isActive ? status.remaining_time : null;
            const layerNum = isActive ? status.layer_num : null;
            const totalLayers = isActive ? status.total_layers : null;
            return (
              <div className="mt-2 sm:mt-3">
                <div className="flex items-center justify-between text-xs sm:text-sm">
                  <div className="flex-1 bg-bambu-dark-tertiary rounded-full h-1.5 sm:h-2 mr-3">
                    <div
                      className="bg-bambu-green h-1.5 sm:h-2 rounded-full transition-all"
                      style={{ width: `${progress}%` }}
                    />
                  </div>
                  <span className="text-white">{Math.round(progress)}%</span>
                </div>
                <div className="flex flex-wrap items-center gap-2 sm:gap-3 mt-1.5 sm:mt-2 text-[10px] sm:text-xs text-bambu-gray">
                  {remaining != null && remaining > 0 && (
                    <>
                      <span className="flex items-center gap-1">
                        <Clock className="w-3 h-3" />
                        {formatDuration(remaining * 60)}
                      </span>
                      <span className="text-bambu-green font-medium" title={t('printers.estimatedCompletion')}>
                        ETA {formatETA(remaining, timeFormat, t)}
                      </span>
                    </>
                  )}
                  {layerNum != null && totalLayers != null && totalLayers > 0 && (
                    <span className="flex items-center gap-1">
                      <Layers className="w-3 h-3" />
                      {layerNum}/{totalLayers}
                    </span>
                  )}
                </div>
              </div>
            );
          })()}

          {/* Heating its printer before it is sent (#3839). */}
          {preheat && (
            <div
              className="text-[10px] sm:text-xs text-orange-600 dark:text-orange-400 mt-1.5 sm:mt-2 flex flex-wrap items-center gap-x-2 gap-y-1"
              data-testid="queue-item-preheat"
            >
              <span className="font-medium">
                {preheat.stage === 'soak' && soakSecondsLeft != null
                  ? t('queue.preheat.soakOnPrinter', {
                      printer: item.printer_name || `${t('common.printer')} #${item.printer_id}`,
                      time: formatCountdown(soakSecondsLeft),
                    })
                  : t('queue.preheat.onPrinter', { printer: item.printer_name || `${t('common.printer')} #${item.printer_id}` })}
              </span>
              {preheatTimedOutText(preheat, t) ? (
                <span className="text-amber-600 dark:text-amber-400">{preheatTimedOutText(preheat, t)}</span>
              ) : (
                <PreheatTemperatures preheat={preheat} temperatures={status?.temperatures} className="text-bambu-gray" />
              )}
              <PreheatStartNowButton preheat={preheat} />
            </div>
          )}

          {/* The preheat ran out of time and the job went anyway (#3839). */}
          {preheatNote && (
            <p
              className="text-[10px] sm:text-xs text-amber-700 dark:text-amber-400 mt-1.5 sm:mt-2 flex items-start gap-1"
              data-testid="queue-item-preheat-note"
            >
              <Flame className="w-3 h-3 mt-0.5 flex-shrink-0" />
              <span>{preheatNote}</span>
            </p>
          )}

          {/* Waiting reason for model-based assignments */}
          {item.waiting_reason && item.status === 'pending' && (
            <p className="text-[10px] sm:text-xs text-purple-700 dark:text-purple-400 mt-1.5 sm:mt-2 flex items-start gap-1">
              <AlertCircle className="w-3 h-3 mt-0.5 flex-shrink-0" />
              <span>{formatWaitingReason(item.waiting_reason, t)}</span>
            </p>
          )}

          {/* Filament-short flag from the dispatch pre-flight (#1496). */}
          {item.filament_short && item.status === 'pending' && (
            <p
              className="text-[10px] sm:text-xs text-yellow-700 dark:text-yellow-400 mt-1.5 sm:mt-2 flex items-start gap-1"
              title={t('queue.filamentShort.rowTooltip')}
            >
              <AlertCircle className="w-3 h-3 mt-0.5 flex-shrink-0" />
              <span>{t('queue.filamentShort.rowBadge')}</span>
            </p>
          )}

          {/* Sent with a spool of another colour than the file asks for (#3279). */}
          <ColorSubstitutionNotes
            substitutions={item.color_substitutions}
            t={t}
            className="text-[10px] sm:text-xs mt-1.5 sm:mt-2"
          />

          {/* Archive carries the slicer's own live-resolved AMS-slot pick
              (extra_data.slicer_ams_mapping) — reprints of this archive reuse
              the exact physical spool instead of re-deriving one. */}
          {item.archive_has_slicer_ams_mapping && (
            <p
              className="text-[10px] sm:text-xs text-green-700 dark:text-green-400 mt-1.5 sm:mt-2 flex items-start gap-1"
              title={t('queue.slicerAmsMapping.rowTooltip')}
            >
              <Check className="w-3 h-3 mt-0.5 flex-shrink-0" />
              <span>{t('queue.slicerAmsMapping.rowBadge')}</span>
            </p>
          )}

          {/* Error message */}
          {item.error_message && (
            <p className="text-[10px] sm:text-xs text-red-700 dark:text-red-400 mt-1.5 sm:mt-2 flex items-center gap-1">
              <AlertCircle className="w-3 h-3" />
              {item.error_message}
            </p>
          )}
        </div>

        {/* Status badge + Actions */}
        <div className="flex flex-col sm:flex-row items-end sm:items-center gap-2 sm:gap-1 shrink-0" onClick={(e) => e.stopPropagation()}>
          <StatusBadge status={item.status} waitingReason={item.waiting_reason} printerState={printerState} preheatStage={preheat?.stage} t={t} />

          <div className="flex items-center gap-0.5 sm:gap-1">
            {duplicate && canDuplicate(item) && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => duplicate.run([item])}
                disabled={duplicate.busy || !hasPermission('queue:create')}
                title={!hasPermission('queue:create') ? t('queue.permissions.noDuplicate') : t('queue.actions.duplicate')}
                aria-label={t('queue.actions.duplicate')}
                className="p-1.5 sm:p-2"
              >
                <Copy className="w-4 h-4" />
              </Button>
            )}
            {isPrinting && (
              <Button
                variant="ghost"
                size="sm"
                onClick={onStop}
                disabled={!canModify('queue', 'update', item.created_by_id)}
                title={!canModify('queue', 'update', item.created_by_id) ? t('queue.permissions.noStopPrint') : t('queue.actions.stopPrint')}
                className="text-red-600 dark:text-red-400 hover:text-red-700 dark:hover:text-red-300 hover:bg-red-50 dark:hover:bg-red-500/10 p-1.5 sm:p-2"
              >
                <StopCircle className="w-4 h-4" />
              </Button>
            )}
            {isPending && (
              <>
                {item.manual_start && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={onStart}
                    disabled={awaitingReview || !canModify('queue', 'update', item.created_by_id)}
                    title={
                      awaitingReview
                        ? t('queue.permissions.awaitingReview')
                        : !canModify('queue', 'update', item.created_by_id)
                          ? t('queue.permissions.noStartPrint')
                          : t('queue.actions.startPrint')
                    }
                    className="text-bambu-green hover:text-bambu-green-light hover:bg-bambu-green/10 p-1.5 sm:p-2"
                  >
                    <Play className="w-4 h-4" />
                  </Button>
                )}
                {/* Waiting for a spool that is too short (Loaded filament
                    first, #3587) is not staged, so there is no Start: this
                    asks the same "Insufficient filament" question (#3659). */}
                {!item.manual_start && isShortFilamentWaitingReason(item.waiting_reason, { pinned: item.printer_id != null }) && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={onStart}
                    disabled={awaitingReview || !canModify('queue', 'update', item.created_by_id)}
                    title={
                      awaitingReview
                        ? t('queue.permissions.awaitingReview')
                        : !canModify('queue', 'update', item.created_by_id)
                          ? t('queue.permissions.noStartPrint')
                          : t('queue.filamentShort.printAnyway')
                    }
                    aria-label={t('queue.filamentShort.printAnyway')}
                    className="text-amber-600 dark:text-amber-400 hover:text-amber-700 dark:hover:text-amber-300 hover:bg-amber-50 dark:hover:bg-amber-500/10 p-1.5 sm:p-2"
                  >
                    <Play className="w-4 h-4" />
                  </Button>
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={onEdit}
                  disabled={!canModify('queue', 'update', item.created_by_id)}
                  title={!canModify('queue', 'update', item.created_by_id) ? t('queue.permissions.noEdit') : t('common.edit')}
                  className="p-1.5 sm:p-2"
                >
                  <Pencil className="w-4 h-4" />
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={onCancel}
                  disabled={!canModify('queue', 'delete', item.created_by_id)}
                  title={!canModify('queue', 'delete', item.created_by_id) ? t('queue.permissions.noCancel') : t('common.cancel')}
                  className="text-red-600 dark:text-red-400 hover:text-red-700 dark:hover:text-red-300 hover:bg-red-50 dark:hover:bg-red-500/10 p-1.5 sm:p-2"
                >
                  <X className="w-4 h-4" />
                </Button>
              </>
            )}
            {isHistory && (
              <>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={onRequeue}
                  disabled={!hasPermission('queue:create')}
                  title={!hasPermission('queue:create') ? t('queue.permissions.noRequeue') : t('queue.actions.requeue')}
                  className="text-bambu-green hover:text-bambu-green/80 hover:bg-bambu-green/10 p-1.5 sm:p-2"
                >
                  <RefreshCw className="w-4 h-4" />
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={onRemove}
                  disabled={!canModify('queue', 'delete', item.created_by_id)}
                  title={!canModify('queue', 'delete', item.created_by_id) ? t('queue.permissions.noRemove') : t('common.remove')}
                  className="p-1.5 sm:p-2"
                >
                  <Trash2 className="w-4 h-4" />
                </Button>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

type QueueRow =
  | { kind: 'item'; item: PrintQueueItem }
  | { kind: 'batch'; batchId: number; batchName: string; items: PrintQueueItem[] };

interface QueueRowRenderProps {
  row: QueueRow;
  collapsed: boolean;
  onToggleBatch?: () => void;
  onUngroup?: () => void;
  setEditItem: (item: PrintQueueItem) => void;
  setConfirmAction: (a: { type: 'cancel' | 'remove' | 'stop'; item: PrintQueueItem }) => void;
  startMutation: { mutate: (vars: { id: number; skipFilamentCheck?: boolean }) => void };
  selectedItems: number[];
  handleToggleSelect: (id: number) => void;
  timeFormat: TimeFormat;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  hasPermission: (p: any) => boolean;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  canModify: (resource: any, action: any, createdById?: number | null) => boolean;
  t: (key: string, options?: Record<string, unknown>) => string;
  // Items that qualify for an "if started now" ETA, and the shared clock it is
  // measured from (#2740).
  etaEligibleIds: Set<number>;
  etaNow: number;
  aggregateForRows: (rows: QueueRow[]) => { count: number; time: number; weight: number };
  // Mobile tap-to-reorder (#2667). onMoveUp/onMoveDown move this whole row
  // (single item or batch) one step among its siblings; onMoveBlock is the
  // low-level primitive SortableBatchRow uses to move a child within the
  // batch. All undefined when reordering isn't available (non-manual sort).
  onMoveUp?: () => void;
  onMoveDown?: () => void;
  onMoveBlock?: (movingIds: number[], anchorId: number, placeAfter: boolean) => void;
}

/** Renders either a single item or a collapsible batch group containing N
 *  sibling items. The batch parent shows aggregate stats; children render
 *  with the existing SortableQueueItem (only draggable inside the batch). */
function QueueRowRender(props: QueueRowRenderProps) {
  const {
    row,
    setEditItem,
    setConfirmAction,
    startMutation,
    selectedItems,
    handleToggleSelect,
    timeFormat,
    hasPermission,
    canModify,
    t,
    etaEligibleIds,
    etaNow,
    onMoveUp,
    onMoveDown,
  } = props;

  if (row.kind === 'item') {
    return (
      <SortableQueueItem
        item={row.item}
        onEdit={() => setEditItem(row.item)}
        onCancel={() => setConfirmAction({ type: 'cancel', item: row.item })}
        onRemove={() => {}}
        onStop={() => {}}
        onRequeue={() => {}}
        onStart={() => startMutation.mutate({ id: row.item.id })}
        onMoveUp={onMoveUp}
        onMoveDown={onMoveDown}
        timeFormat={timeFormat}
        isSelected={selectedItems.includes(row.item.id)}
        onToggleSelect={() => handleToggleSelect(row.item.id)}
        hasPermission={hasPermission}
        canModify={canModify}
        showEta={etaEligibleIds.has(row.item.id)}
        etaNow={etaNow}
        t={t}
      />
    );
  }

  return <SortableBatchRow {...props} />;
}

/** Batch parent header registered with dnd-kit so the whole group can be
 *  reordered as one unit. Drag handle lives in the header itself; children
 *  remain individually draggable while expanded for within-batch reorder. */
function SortableBatchRow({
  row,
  collapsed,
  onToggleBatch,
  onUngroup,
  setEditItem,
  setConfirmAction,
  startMutation,
  selectedItems,
  handleToggleSelect,
  timeFormat,
  hasPermission,
  canModify,
  t,
  etaEligibleIds,
  etaNow,
  aggregateForRows,
  onMoveUp,
  onMoveDown,
  onMoveBlock,
}: QueueRowRenderProps) {
  // Dispatcher (QueueRowRender) only mounts this with row.kind === 'batch';
  // narrow up-front so the hook below can reference batchId unconditionally.
  const batchRow = row as Extract<QueueRow, { kind: 'batch' }>;
  const canReorder = hasPermission('queue:reorder');
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: `batch-${batchRow.batchId}`, disabled: !canReorder });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
  };

  const agg = aggregateForRows([batchRow]);
  const allChildIds = batchRow.items.map((i) => i.id);
  const allSelected = allChildIds.length > 0 && allChildIds.every((id) => selectedItems.includes(id));
  // Status rollup: worst-of-children (failed > printing > pending).
  const childStatuses = new Set(batchRow.items.map((i) => i.status));
  // We never put non-pending into a batch grouping but render defensively.
  const rollupStatus: PrintQueueItem['status'] = childStatuses.has('failed')
    ? 'failed'
    : childStatuses.has('printing')
      ? 'printing'
      : 'pending';
  const pendingChildren = batchRow.items.filter((i) => i.status === 'pending').length;

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={`bg-bambu-dark-secondary rounded-xl border border-l-[3px] border-l-cyan-400 border-bambu-dark-tertiary overflow-hidden ${
        isDragging ? 'opacity-50 scale-[1.01] shadow-xl z-50' : ''
      }`}
    >
      {/* Parent header */}
      <div className="flex items-center gap-2 sm:gap-3 p-3 sm:p-4">
        {/* Mobile reorder arrows for the whole group (#2667), mirroring the
            desktop drag handle which is hidden on phones. */}
        {canReorder && (onMoveUp || onMoveDown) && (
          <div className="flex sm:hidden flex-col shrink-0 -my-1">
            <button
              type="button"
              onClick={onMoveUp}
              disabled={!onMoveUp}
              title={t('queue.moveUp')}
              aria-label={t('queue.moveUp')}
              className="flex items-center justify-center w-8 h-7 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark disabled:opacity-25 disabled:hover:bg-transparent transition-colors"
            >
              <ChevronUp className="w-5 h-5" />
            </button>
            <button
              type="button"
              onClick={onMoveDown}
              disabled={!onMoveDown}
              title={t('queue.moveDown')}
              aria-label={t('queue.moveDown')}
              className="flex items-center justify-center w-8 h-7 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark disabled:opacity-25 disabled:hover:bg-transparent transition-colors"
            >
              <ChevronDown className="w-5 h-5" />
            </button>
          </div>
        )}
        <button
          onClick={(e) => {
            e.stopPropagation();
            allChildIds.forEach((id) => {
              if (allSelected && selectedItems.includes(id)) {
                handleToggleSelect(id);
              } else if (!allSelected && !selectedItems.includes(id)) {
                handleToggleSelect(id);
              }
            });
          }}
          className={`hidden sm:flex items-center justify-center w-6 h-6 rounded border transition-colors shrink-0 ${
            allSelected
              ? 'bg-bambu-green border-bambu-green text-white'
              : 'border-white/30 bg-black/30 hover:border-bambu-green/50'
          }`}
          title={allSelected ? t('queue.bulkEdit.deselectAll') : t('queue.bulkEdit.selectAll')}
        >
          {allSelected && <Check className="w-4 h-4" />}
        </button>
        {canReorder && (
          <div
            {...attributes}
            {...listeners}
            className="hidden sm:flex items-center justify-center w-8 h-8 rounded-lg bg-bambu-dark cursor-grab active:cursor-grabbing hover:bg-bambu-dark-tertiary transition-colors touch-none shrink-0"
            title={t('queue.batch.dragGroup', { defaultValue: 'Drag group' })}
          >
            <GripVertical className="w-4 h-4 text-bambu-gray" />
          </div>
        )}
        <button
          onClick={onToggleBatch}
          className="flex items-center justify-center w-8 h-8 rounded-lg bg-bambu-dark hover:bg-bambu-dark-tertiary transition-colors shrink-0"
          title={collapsed ? t('queue.batch.expand') : t('queue.batch.collapse')}
        >
          {collapsed ? (
            <ChevronRight className="w-4 h-4 text-bambu-gray" />
          ) : (
            <ChevronDown className="w-4 h-4 text-bambu-gray" />
          )}
        </button>
        <div className="w-10 h-10 sm:w-12 sm:h-12 flex-shrink-0 bg-bambu-dark rounded-lg flex items-center justify-center">
          {collapsed ? (
            <Package className="w-5 h-5 text-cyan-700 dark:text-cyan-300" />
          ) : (
            <PackageOpen className="w-5 h-5 text-cyan-700 dark:text-cyan-300" />
          )}
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <p className="text-sm sm:text-base text-white font-medium truncate">{batchRow.batchName}</p>
            <span className="flex-shrink-0 px-1.5 py-0.5 text-[10px] sm:text-xs bg-cyan-100 dark:bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 rounded border border-cyan-300 dark:border-cyan-500/30">
              {t('queue.batch.label', { count: agg.count })}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs sm:text-sm text-bambu-gray">
            {agg.time > 0 && (
              <span className="flex items-center gap-1 sm:gap-1.5">
                <Timer className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
                {formatDuration(agg.time)}
              </span>
            )}
            {agg.weight > 0 && (
              <span className="flex items-center gap-1 sm:gap-1.5">
                <Weight className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
                {formatWeight(agg.weight)}
              </span>
            )}
            {pendingChildren > 0 && rollupStatus === 'pending' && (
              <span className="flex items-center gap-1 sm:gap-1.5 text-yellow-700 dark:text-yellow-400">
                <Clock className="w-3 h-3 sm:w-3.5 sm:h-3.5" />
                {t('queue.batch.pendingCount', { count: pendingChildren })}
              </span>
            )}
          </div>
        </div>
        <div className="flex items-center gap-1 shrink-0">
          {onUngroup && (
            <Button
              variant="ghost"
              size="sm"
              onClick={onUngroup}
              title={t('queue.batch.ungroup')}
              className="text-cyan-700 dark:text-cyan-300 hover:text-cyan-900 dark:hover:text-cyan-200 hover:bg-cyan-50 dark:hover:bg-cyan-500/10 p-1.5 sm:p-2"
            >
              <Ungroup className="w-4 h-4" />
            </Button>
          )}
        </div>
      </div>

      {/* Children (only when expanded) */}
      {!collapsed && (
        <div className="border-t border-bambu-dark-tertiary bg-black/20 p-2 sm:p-3 space-y-2">
          {batchRow.items.map((child, ci) => (
            <SortableQueueItem
              key={child.id}
              item={child}
              onEdit={() => setEditItem(child)}
              onCancel={() => setConfirmAction({ type: 'cancel', item: child })}
              onRemove={() => {}}
              onStop={() => {}}
              onRequeue={() => {}}
              onStart={() => startMutation.mutate({ id: child.id })}
              onMoveUp={
                onMoveBlock && ci > 0
                  ? () => onMoveBlock([child.id], batchRow.items[ci - 1].id, false)
                  : undefined
              }
              onMoveDown={
                onMoveBlock && ci < batchRow.items.length - 1
                  ? () => onMoveBlock([child.id], batchRow.items[ci + 1].id, true)
                  : undefined
              }
              timeFormat={timeFormat}
              isSelected={selectedItems.includes(child.id)}
              onToggleSelect={() => handleToggleSelect(child.id)}
              hasPermission={hasPermission}
              canModify={canModify}
              showEta={etaEligibleIds.has(child.id)}
              etaNow={etaNow}
              t={t}
            />
          ))}
        </div>
      )}
    </div>
  );
}

type HistoryRow =
  | { kind: 'item'; item: PrintQueueItem }
  | { kind: 'batch'; batchId: number; batchName: string; items: PrintQueueItem[] };

interface HistorySectionProps {
  // The loaded page, then any other runs of its batches (see getQueueHistory)
  items: PrintQueueItem[];
  // Matching history in all, loaded or not
  total: number;
  visibleCount: number;
  onShowMore: () => void;
  sortBy: 'date' | 'name' | 'printer';
  sortAsc: boolean;
  onSortByChange: (v: 'date' | 'name' | 'printer') => void;
  onSortAscToggle: () => void;
  onRemove: (item: PrintQueueItem) => void;
  onRequeue: (item: PrintQueueItem) => void;
  requeueBusy: boolean;
  timeFormat: TimeFormat;
  batchCollapsed: Record<number, boolean>;
  toggleBatchCollapsed: (id: number) => void;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  hasPermission: (p: any) => boolean;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  canModify: (resource: any, action: any, createdById?: number | null) => boolean;
  billingEnabled: boolean;
  t: (key: string, options?: Record<string, unknown>) => string;
}

function HistorySection({
  items,
  total,
  visibleCount,
  onShowMore,
  sortBy,
  sortAsc,
  onSortByChange,
  onSortAscToggle,
  onRemove,
  onRequeue,
  requeueBusy,
  timeFormat,
  batchCollapsed,
  toggleBatchCollapsed,
  hasPermission,
  canModify,
  billingEnabled,
  t,
}: HistorySectionProps) {
  if (items.length === 0) {
    return (
      <Card className="p-12 text-center border-dashed">
        <ListOrdered className="w-16 h-16 text-bambu-gray mx-auto mb-4 opacity-50" />
        <h3 className="text-xl font-medium text-white mb-2">{t('queue.history.emptyTitle')}</h3>
        <p className="text-bambu-gray max-w-md mx-auto">{t('queue.history.emptyDescription')}</p>
      </Card>
    );
  }

  // Group siblings sharing a batch_id into a single collapsible row.
  // First-seen order is preserved for batches; items keep their sorted
  // position from the parent's sort selector.
  const rows: HistoryRow[] = [];
  const seenBatches = new Set<number>();
  for (const item of items.slice(0, visibleCount)) {
    if (item.batch_id != null) {
      if (seenBatches.has(item.batch_id)) continue;
      seenBatches.add(item.batch_id);
      const siblings = items.filter((s) => s.batch_id === item.batch_id);
      rows.push({
        kind: 'batch',
        batchId: item.batch_id,
        batchName: item.batch_name || t('queue.batch.defaultName'),
        items: siblings,
      });
    } else {
      rows.push({ kind: 'item', item });
    }
  }

  return (
    <div>
      <div className="flex flex-wrap items-center justify-between gap-2 mb-3 sm:mb-4">
        <h2 className="text-base sm:text-lg font-semibold text-white flex items-center gap-2">
          {t('queue.sections.history')}
          <span className="text-xs sm:text-sm font-normal text-bambu-gray">
            ({t('queue.itemCount', { count: total })})
          </span>
        </h2>
        <div className="flex items-center gap-2">
          <select
            className="px-2 sm:px-3 py-1.5 text-xs sm:text-sm bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            value={sortBy}
            onChange={(e) => onSortByChange(e.target.value as 'date' | 'name' | 'printer')}
          >
            <option value="date">{t('queue.sort.byDate')}</option>
            <option value="name">{t('queue.sort.byName')}</option>
            <option value="printer">{t('queue.sort.byPrinter')}</option>
          </select>
          <Button
            variant="ghost"
            size="sm"
            onClick={onSortAscToggle}
            title={sortAsc ? t('queue.sort.ascendingOldest') : t('queue.sort.descendingNewest')}
            className="px-2"
          >
            {sortAsc ? <ArrowUp className="w-4 h-4" /> : <ArrowDown className="w-4 h-4" />}
          </Button>
        </div>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-2">
        {rows.map((row) => {
          if (row.kind === 'item') {
            return (
              <CompactHistoryRow
                key={row.item.id}
                item={row.item}
                onRemove={() => onRemove(row.item)}
                onRequeue={() => onRequeue(row.item)}
                requeueBusy={requeueBusy}
                timeFormat={timeFormat}
                hasPermission={hasPermission}
                canModify={canModify}
                billingEnabled={billingEnabled}
                t={t}
              />
            );
          }
          // Batch group — spans the full grid width so it visually anchors
          // its children below it. The children themselves render in the
          // same responsive grid pattern inside the expanded body.
          const collapsed = batchCollapsed[row.batchId] ?? true;
          const completed = row.items.filter((i) => i.status === 'completed').length;
          const failed = row.items.filter((i) => i.status === 'failed').length;
          const skipped = row.items.filter((i) => i.status === 'skipped').length;
          const cancelled = row.items.filter((i) => i.status === 'cancelled').length;
          const latest = row.items
            .map((i) => i.completed_at || i.created_at)
            .filter((v): v is string => !!v)
            .sort()
            .at(-1);
          return (
            <div
              key={`batch-${row.batchId}`}
              className="md:col-span-2 xl:col-span-3 bg-bambu-dark-secondary rounded-lg border border-bambu-dark-tertiary border-l-[3px] border-l-cyan-400"
            >
              <button
                onClick={() => toggleBatchCollapsed(row.batchId)}
                className="w-full flex items-center gap-2 sm:gap-3 px-3 py-2 hover:bg-bambu-dark/30 transition-colors text-left"
                title={collapsed ? t('queue.batch.expand') : t('queue.batch.collapse')}
              >
                {collapsed ? (
                  <ChevronRight className="w-4 h-4 text-bambu-gray shrink-0" />
                ) : (
                  <ChevronDown className="w-4 h-4 text-bambu-gray shrink-0" />
                )}
                {collapsed ? (
                  <Package className="w-5 h-5 text-cyan-700 dark:text-cyan-300 shrink-0" />
                ) : (
                  <PackageOpen className="w-5 h-5 text-cyan-700 dark:text-cyan-300 shrink-0" />
                )}
                <span className="text-sm text-white font-medium truncate min-w-0 flex-1">
                  {row.batchName}
                </span>
                <div className="flex items-center gap-2 text-xs text-bambu-gray shrink-0">
                  {completed > 0 && (
                    <span className="flex items-center gap-1 text-emerald-700 dark:text-emerald-400">
                      <CheckCircle className="w-3 h-3" />
                      {completed}
                    </span>
                  )}
                  {failed > 0 && (
                    <span className="flex items-center gap-1 text-red-700 dark:text-red-400">
                      <XCircle className="w-3 h-3" />
                      {failed}
                    </span>
                  )}
                  {skipped > 0 && (
                    <span className="flex items-center gap-1 text-orange-700 dark:text-orange-400">
                      <SkipForward className="w-3 h-3" />
                      {skipped}
                    </span>
                  )}
                  {cancelled > 0 && (
                    <span className="flex items-center gap-1 text-gray-400">
                      <Ban className="w-3 h-3" />
                      {cancelled}
                    </span>
                  )}
                  <span title={latest ?? undefined}>
                    {latest ? formatRelativeTime(latest, timeFormat, t) : null}
                  </span>
                </div>
              </button>
              {!collapsed && (
                <div className="border-t border-bambu-dark-tertiary bg-black/20 p-2 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-2">
                  {row.items.map((child) => (
                    <CompactHistoryRow
                      key={child.id}
                      item={child}
                      onRemove={() => onRemove(child)}
                      onRequeue={() => onRequeue(child)}
                      requeueBusy={requeueBusy}
                      timeFormat={timeFormat}
                      hasPermission={hasPermission}
                      canModify={canModify}
                      billingEnabled={billingEnabled}
                      t={t}
                    />
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>
      {total > visibleCount && (
        <div className="mt-4 flex flex-col items-center gap-2">
          <Button variant="secondary" size="sm" onClick={onShowMore}>
            {t('queue.history.showMore')}
          </Button>
          <span className="text-xs text-bambu-gray">
            {t('queue.history.showingCount', {
              shown: Math.min(visibleCount, total),
              total,
            })}
          </span>
        </div>
      )}
    </div>
  );
}

const HISTORY_PAGE_SIZE = 50;
// The statuses the Queue tab works with; the rest is history.
const ACTIVE_STATUSES = ['pending', 'printing', 'skipped'];
const EMPTY_QUEUE: PrintQueueItem[] = [];

export function QueuePage() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission, hasAnyPermission, canModify } = useAuth();
  const [filterPrinter, setFilterPrinter] = useState<number | null>(null);
  const [filterStatus, setFilterStatus] = useState<string>('');
  const [filterLocation, setFilterLocation] = useState<string>('');
  // Part of a job's own label, such as an order number (#3847). History is
  // filtered on the server, so it waits for a pause in typing.
  const [filterLabel, setFilterLabel] = useState('');
  const [historyLabel, setHistoryLabel] = useState('');
  useEffect(() => {
    const timer = setTimeout(() => setHistoryLabel(filterLabel.trim()), 300);
    return () => clearTimeout(timer);
  }, [filterLabel]);
  const [showClearHistoryConfirm, setShowClearHistoryConfirm] = useState(false);
  const [editItem, setEditItem] = useState<PrintQueueItem | null>(null);
  const [confirmAction, setConfirmAction] = useState<{
    type: 'cancel' | 'remove' | 'stop';
    item: PrintQueueItem;
  } | null>(null);
  const [selectedItems, setSelectedItems] = useState<number[]>([]);
  const [showBulkEditModal, setShowBulkEditModal] = useState(false);
  // #1818: per-printer Resume-after-failure confirm modal. Tracks which
  // printer's gate the user is about to clear; null when no modal is open.
  const [resumeConfirm, setResumeConfirm] = useState<{
    printerId: number;
    printerName: string;
    skippedCount: number;
  } | null>(null);
  // Same for a model whose waiting jobs are held by failed last prints.
  const [resumeModelConfirm, setResumeModelConfirm] = useState<string | null>(null);
  const [historySortBy, setHistorySortBy] = useState<'date' | 'name' | 'printer'>(() => {
    const saved = localStorage.getItem('queue.historySortBy');
    return (saved as 'date' | 'name' | 'printer') || 'date';
  });
  const [historySortAsc, setHistorySortAsc] = useState(() => {
    const saved = localStorage.getItem('queue.historySortAsc');
    return saved !== null ? saved === 'true' : false;
  });
  // #2682: History renders progressively — start at one page, grow on demand.
  // Reset happens only on a deliberate re-sort / filter change (below), NOT on
  // the periodic queue poll, so an expanded view doesn't snap back mid-scroll.
  const [historyVisibleCount, setHistoryVisibleCount] = useState(HISTORY_PAGE_SIZE);
  const [pendingSortBy, setPendingSortBy] = useState<'position' | 'name' | 'printer' | 'time' | 'printTime'>(() => {
    const saved = localStorage.getItem('queue.pendingSortBy');
    return (saved as 'position' | 'name' | 'printer' | 'time' | 'printTime') || 'position';
  });
  const [pendingSortAsc, setPendingSortAsc] = useState(() => {
    const saved = localStorage.getItem('queue.pendingSortAsc');
    return saved !== null ? saved === 'true' : true;
  });
  // historyCollapsed legacy state retained only for localStorage migration; the
  // History tab renders unconditionally so this no longer drives the UI.
  // Tabbed page structure: Active queue stays as the main view; History
  // and Timeline split off. Persists per-user via localStorage.
  // /queue?batch=<id>: a link to one batch (e.g. from Bambuddy Orders), read once.
  const [focusBatchId] = useState<number | null>(() => {
    const id = Number(new URLSearchParams(window.location.search).get('batch'));
    return Number.isInteger(id) && id > 0 ? id : null;
  });
  const [activeTab, setActiveTab] = useState<'queue' | 'todo' | 'batches' | 'history' | 'timeline' | 'pipelines'>(() => {
    // URL deep-link wins so the legacy /pipelines/runs redirect lands on the
    // right tab. localStorage holds the per-user last-selected fallback.
    const search = new URLSearchParams(window.location.search);
    const url = search.get('tab');
    // A link to one batch (/queue?batch=<id>) opens the tab that shows it.
    if (search.get('batch')) return 'batches';
    if (url === 'pipelines' || url === 'history' || url === 'timeline' || url === 'queue' || url === 'batches' || url === 'todo') {
      return url;
    }
    // The To do tab is not restored: it is empty again once the work is done.
    const saved = localStorage.getItem('queue.activeTab');
    if (saved === 'history' || saved === 'timeline' || saved === 'pipelines' || saved === 'batches') return saved;
    return 'queue';
  });
  // Active-tab layout toggle. "position" = today's flat list; "printer"
  // groups items under per-printer section headers with aggregate stats.
  const [activeLayout, setActiveLayout] = useState<'position' | 'printer'>(() => {
    const saved = localStorage.getItem('queue.activeLayout');
    return saved === 'printer' ? 'printer' : 'position';
  });
  // Per-batch collapse state, keyed by batch_id. Default = collapsed
  // (matches the SimplyPrint/Files convention — show the rollup first).
  const [batchCollapsed, setBatchCollapsed] = useState<Record<number, boolean>>(() => {
    try {
      const saved = localStorage.getItem('queue.batchCollapsed');
      return saved ? JSON.parse(saved) : {};
    } catch {
      return {};
    }
  });
  // Multi-drag bookkeeping for DragOverlay. Numeric for single items, string
  // `batch-<id>` when a whole group is being dragged.
  const [activeDragId, setActiveDragId] = useState<number | string | null>(null);
  // "Group as batch" modal.
  const [groupBatchModal, setGroupBatchModal] = useState(false);
  // Ungroup confirm.
  const [ungroupBatchId, setUngroupBatchId] = useState<number | null>(null);

  // Persist sort settings to localStorage
  useEffect(() => {
    localStorage.setItem('queue.historySortBy', historySortBy);
  }, [historySortBy]);

  useEffect(() => {
    localStorage.setItem('queue.historySortAsc', String(historySortAsc));
  }, [historySortAsc]);

  // Collapse History back to a single page when the user re-sorts or changes
  // the location filter (deliberate view changes). Intentionally excludes the
  // queue poll so periodic refetches keep the expanded count.
  useEffect(() => {
    setHistoryVisibleCount(HISTORY_PAGE_SIZE);
  }, [historySortBy, historySortAsc, filterLocation]);

  useEffect(() => {
    localStorage.setItem('queue.pendingSortBy', pendingSortBy);
  }, [pendingSortBy]);

  useEffect(() => {
    localStorage.setItem('queue.pendingSortAsc', String(pendingSortAsc));
  }, [pendingSortAsc]);

  useEffect(() => {
    localStorage.setItem('queue.activeTab', activeTab);
  }, [activeTab]);

  useEffect(() => {
    localStorage.setItem('queue.activeLayout', activeLayout);
  }, [activeLayout]);

  useEffect(() => {
    localStorage.setItem('queue.batchCollapsed', JSON.stringify(batchCollapsed));
  }, [batchCollapsed]);

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
  );

  const { data: settings } = useUiSettings();

  const timeFormat: TimeFormat = settings?.time_format || 'system';

  // Badge count for the Batches tab (#342). Deliberately its own query rather
  // than derived from the queue: an order whose runs have all finished has no
  // queue rows left, and those are precisely the orders the tab exists to
  // surface. Shares the ['batches'] key with the tab itself, so dispatching or
  // cancelling refreshes both.
  const { data: activeBatches } = useQuery({
    queryKey: ['batches', 'active'],
    queryFn: () => api.getBatches('active'),
  });
  const activeBatchCount = activeBatches?.length ?? 0;

  // Only what is still in play: pending and printing, plus skipped for the
  // Resume-after-failure banner. History has its own paged query below. This
  // used to be the whole queue, history included, every five seconds; on a
  // farm that was thousands of rows and stalled the server.
  const isTimeline = activeTab === 'timeline';
  // The forecast needs the running print and every preceding queued job, even
  // if the current filter hides them. Keep the existing server-side status
  // filter on the other tabs.
  const activeStatuses = !isTimeline && filterStatus
    ? (ACTIVE_STATUSES.includes(filterStatus) ? filterStatus : null)
    : ACTIVE_STATUSES.join(',');
  const { data: activeQueue, isLoading } = useQuery({
    queryKey: ['queue', filterPrinter, activeStatuses],
    queryFn: () => api.getQueue(filterPrinter || undefined, activeStatuses ?? undefined),
    refetchInterval: 5000,
    // Outside Timeline a finished status leaves nothing active to show
    enabled: activeStatuses !== null,
  });
  const queue = useMemo(() => {
    if (activeStatuses === null) return EMPTY_QUEUE;
    // Keep counters and the rest of the page consistent with the filters.
    return isTimeline && filterStatus
      ? activeQueue?.filter(item => item.status === filterStatus)
      : activeQueue;
  }, [activeStatuses, activeQueue, isTimeline, filterStatus]);

  // One page of history at a time, filtered and sorted on the server.
  // "Show more" asks for a longer first page rather than appending, so a
  // batch row always sees the rest of its runs.
  const historyFilters = {
    printerId: filterPrinter,
    status: filterStatus || undefined,
    location: filterLocation || undefined,
    label: historyLabel || undefined,
  };
  const { data: historyPage, isLoading: historyLoading } = useQuery({
    queryKey: ['queue', 'history', historyFilters, historySortBy, historySortAsc, historyVisibleCount],
    queryFn: () =>
      api.getQueueHistory({
        ...historyFilters,
        sortBy: historySortBy,
        reverse: historySortAsc,
        limit: historyVisibleCount,
      }),
    // Nothing pushes history changes, so it is polled: briskly while the tab
    // shows one page, slowly once it is expanded (a long page is what used to
    // stall the server) or when only the badge and stats need the total.
    refetchInterval: activeTab === 'history' && historyVisibleCount <= HISTORY_PAGE_SIZE ? 5000 : 30000,
    placeholderData: keepPreviousData,
  });
  const historyTotal = historyPage?.total ?? 0;

  const { data: printers } = useQuery({
    queryKey: ['printers'],
    queryFn: () => api.getPrinters(),
  });

  const sjfMutation = useMutation({
    mutationFn: (enabled: boolean) => api.updateSettings({ queue_shortest_first: enabled }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['settings'] });
      queryClient.invalidateQueries({ queryKey: ['ui-settings'] });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (id: number) => api.cancelQueueItem(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      showToast(t('queue.toast.cancelled'));
    },
    onError: () => showToast(t('queue.toast.cancelFailed'), 'error'),
  });

  const removeMutation = useMutation({
    mutationFn: (id: number) => api.removeFromQueue(id),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      queryClient.invalidateQueries({ queryKey: ['batches'] });
      // The backend keeps an order's last run for a plate, cancelled rather
      // than deleted, so the order can still re-queue it (#2960). Say so:
      // the row stays on screen and silence would read as a failed delete.
      showToast(result.deleted === false ? t('queue.toast.keptForOrder') : t('queue.toast.removed'));
    },
    onError: () => showToast(t('queue.toast.removeFailed'), 'error'),
  });

  const stopMutation = useMutation({
    mutationFn: (id: number) => api.stopQueueItem(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      showToast(t('queue.toast.stopped'));
    },
    onError: () => showToast(t('queue.toast.stopFailed'), 'error'),
  });

  // Start with the filament "Print anyway" confirmations (#1496, #2799),
  // shared with the "To do" list (#3615).
  const { startMutation, modals: startModals } = useStartQueueItem();
  const { data: queueTodo, isLoading: queueTodoLoading } = useQueueTodo();

  const reorderMutation = useMutation({
    mutationFn: (items: { id: number; position: number }[]) => api.reorderQueue(items),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
    },
    onError: () => showToast(t('queue.toast.reorderFailed'), 'error'),
  });

  const clearHistoryMutation = useMutation({
    // One request for the history under the current filters. A row a batch
    // order still needs is kept rather than deleted, so the counts come from
    // what the backend actually did (#2960).
    mutationFn: () => api.clearQueueHistory(historyFilters),
    onSuccess: ({ cleared, kept }) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      queryClient.invalidateQueries({ queryKey: ['batches'] });
      showToast(
        kept > 0
          ? `${t('queue.toast.historyCleared', { count: cleared })} ${t('queue.toast.historyKeptForOrders', { kept })}`
          : t('queue.toast.historyCleared', { count: cleared })
      );
    },
    onError: () => showToast(t('queue.toast.clearHistoryFailed'), 'error'),
  });

  const bulkUpdateMutation = useMutation({
    mutationFn: (data: PrintQueueBulkUpdate) => api.bulkUpdateQueue(data),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setSelectedItems([]);
      setShowBulkEditModal(false);
      const toast = bulkUpdateToast(result);
      showToast(t(toast.key, toast.params), toast.type);
    },
    // The server's reason, e.g. a job's creator who can't print on the new
    // cost center (#4026).
    onError: (error: Error) => showToast(error.message || t('queue.toast.updateFailed'), 'error'),
  });

  const bulkCancelMutation = useMutation({
    mutationFn: async (ids: number[]) => {
      for (const id of ids) {
        await api.cancelQueueItem(id);
      }
      return ids.length;
    },
    onSuccess: (count) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setSelectedItems([]);
      showToast(t('queue.toast.bulkCancelled', { count }));
    },
    onError: () => showToast(t('queue.toast.bulkCancelFailed'), 'error'),
  });

  // One request for every copy; the backend skips the jobs it may not copy and says how many.
  // Re-queue from History is the same copy of one job, with the settings it was queued with (#4018).
  const duplicateMutation = useMutation({
    mutationFn: ({ items }: { items: PrintQueueItem[]; skipped: number; clearSelection: boolean; requeue?: boolean }) =>
      api.duplicateQueueItems(items.map((item) => item.id)),
    onSuccess: ({ created_ids, skipped_count }, { skipped, clearSelection, requeue }) => {
      if (clearSelection) setSelectedItems([]);
      if (requeue) {
        if (created_ids.length) showToast(t('queue.toast.requeued'));
        else showToast(t('queue.toast.requeueFailed'), 'error');
        return;
      }
      const added = created_ids.length;
      const notCopied = skipped + skipped_count;
      if (!added) showToast(t('queue.toast.duplicateFailed'), 'error');
      else if (notCopied) showToast(t('queue.toast.duplicateSkipped', { count: added, skipped: notCopied }), 'warning');
      else showToast(t('queue.toast.duplicated', { count: added }));
    },
    onError: (_error, { requeue }) =>
      showToast(t(requeue ? 'queue.toast.requeueFailed' : 'queue.toast.duplicateFailed'), 'error'),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
    },
  });
  const runDuplicate = duplicateMutation.mutate;
  const requeue = (item: PrintQueueItem) => runDuplicate({ items: [item], skipped: 0, clearSelection: false, requeue: true });
  const duplicateContext = useMemo(
    () => ({
      run: (items: PrintQueueItem[]) => runDuplicate({ items, skipped: 0, clearSelection: false }),
      busy: duplicateMutation.isPending,
    }),
    [runDuplicate, duplicateMutation.isPending],
  );
  const selectedQueueItems = (queue || []).filter((q) => selectedItems.includes(q.id));
  const duplicableSelected = selectedQueueItems.filter(canDuplicate);

  const resumeAfterFailureMutation = useMutation({
    mutationFn: (printerId: number) => api.resumeQueueAfterFailure(printerId),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setResumeConfirm(null);
      showToast(
        t('queue.toast.resumedAfterFailure', {
          restored: result.restored,
          acknowledged: result.acknowledged,
        }),
      );
    },
    onError: () => showToast(t('queue.toast.resumeAfterFailureFailed'), 'error'),
  });

  const resumeModelMutation = useMutation({
    mutationFn: (model: string) => api.resumeModelQueueAfterFailure(model),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setResumeModelConfirm(null);
      showToast(t('queue.toast.resumedModelAfterFailure', { count: result.acknowledged }));
    },
    onError: () => showToast(t('queue.toast.resumeAfterFailureFailed'), 'error'),
  });

  const createBatchMutation = useMutation({
    mutationFn: (data: { name: string; item_ids: number[] }) => api.createBatch(data),
    onSuccess: (batch) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setSelectedItems([]);
      setGroupBatchModal(false);
      // New batches start expanded so the user sees what they just grouped.
      setBatchCollapsed((prev) => ({ ...prev, [batch.id]: false }));
      showToast(t('queue.toast.batchCreated', { name: batch.name }));
    },
    onError: () => showToast(t('queue.toast.batchCreateFailed'), 'error'),
  });

  const ungroupBatchMutation = useMutation({
    mutationFn: (id: number) => api.ungroupBatch(id),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] }); // #3615
      setUngroupBatchId(null);
      showToast(t('queue.toast.batchUngrouped', { count: result.ungrouped_count }));
    },
    onError: () => showToast(t('queue.toast.batchUngroupFailed'), 'error'),
  });

  const handleToggleSelect = (id: number) => {
    setSelectedItems(prev =>
      prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]
    );
  };

  // Get unique locations from printers for the filter dropdown
  const uniqueLocations = useMemo(() => {
    const locations = new Set<string>();
    printers?.forEach(p => {
      if (p.location) locations.add(p.location);
    });
    // Also include locations from queue items (for model-based assignments)
    (isTimeline ? activeQueue : queue)?.forEach(item => {
      if (item.target_location) locations.add(item.target_location);
    });
    historyPage?.locations.forEach(location => locations.add(location));
    // Keep the picked location selectable even when no job on this tab has it
    if (filterLocation) locations.add(filterLocation);
    return Array.from(locations).sort();
  }, [printers, queue, isTimeline, activeQueue, historyPage?.locations, filterLocation]);

  // Helper to check if a queue item matches the location filter
  const matchesLocationFilter = useCallback((item: PrintQueueItem): boolean => {
    if (!filterLocation) return true;
    // For model-based assignments, check target_location
    if (item.target_location) return item.target_location === filterLocation;
    // For printer-based assignments, check the printer's location
    if (item.printer_id) {
      const printer = printers?.find(p => p.id === item.printer_id);
      return printer?.location === filterLocation;
    }
    return false;
  }, [filterLocation, printers]);

  const matchesLabelFilter = useCallback((item: PrintQueueItem): boolean => {
    const wanted = filterLabel.trim().toLowerCase();
    return !wanted || (item.label ?? '').toLowerCase().includes(wanted);
  }, [filterLabel]);

  const matchesTimelineFilter = useCallback((item: PrintQueueItem): boolean => {
    return (!filterStatus || item.status === filterStatus)
      && matchesLocationFilter(item)
      && matchesLabelFilter(item);
  }, [filterStatus, matchesLocationFilter, matchesLabelFilter]);

  const pendingItems = useMemo(() => {
    let items = queue?.filter(i => i.status === 'pending') || [];

    // Apply location filter
    if (filterLocation) {
      items = items.filter(matchesLocationFilter);
    }
    items = items.filter(matchesLabelFilter);

    // Helper to get scheduled time as timestamp (ASAP/placeholder = 0 for earliest)
    const getScheduledTime = (item: PrintQueueItem): number => {
      if (!item.scheduled_time) return 0;
      const time = parseUTCDate(item.scheduled_time)?.getTime() ?? 0;
      // Placeholder dates (> 6 months out) are treated as ASAP
      const sixMonthsFromNow = Date.now() + (180 * 24 * 60 * 60 * 1000);
      return time > sixMonthsFromNow ? 0 : time;
    };

    // When SJF is enabled, override sort to match scheduler order
    if (settings?.queue_shortest_first) {
      return [...items].sort((a, b) => compareQueueOrder(a, b, true));
    }

    return [...items].sort((a, b) => {
      let cmp: number;
      if (pendingSortBy === 'name') {
        const aName = a.archive_name || a.library_file_name || '';
        const bName = b.archive_name || b.library_file_name || '';
        cmp = aName.localeCompare(bName);
      } else if (pendingSortBy === 'printer') {
        cmp = (a.printer_name || '').localeCompare(b.printer_name || '');
      } else if (pendingSortBy === 'printTime') {
        // How long each job prints (#3823); jobs without a time last either way.
        return comparePrintTime(a, b, pendingSortAsc);
      } else if (pendingSortBy === 'time') {
        // Sort by scheduled start time (when print will begin)
        cmp = getScheduledTime(a) - getScheduledTime(b);
      } else {
        cmp = a.position - b.position;
      }
      return pendingSortAsc ? cmp : -cmp;
    });
  }, [queue, pendingSortBy, pendingSortAsc, matchesLocationFilter, matchesLabelFilter, filterLocation, settings?.queue_shortest_first]);

  // A filter that hides a selected job takes it out of the selection, so a
  // bulk action only reaches jobs on screen.
  useEffect(() => {
    const visible = new Set(pendingItems.map((i) => i.id));
    setSelectedItems((prev) => (prev.every((id) => visible.has(id)) ? prev : prev.filter((id) => visible.has(id))));
  }, [pendingItems]);

  const handleSelectAll = () => {
    const allPendingIds = pendingItems.map(i => i.id);
    if (selectedItems.length === allPendingIds.length) {
      setSelectedItems([]);
    } else {
      setSelectedItems(allPendingIds);
    }
  };

  const activeItems = useMemo(() => {
    let items = queue?.filter(i => i.status === 'printing') || [];
    if (filterLocation) {
      items = items.filter(matchesLocationFilter);
    }
    return items.filter(matchesLabelFilter);
  }, [queue, filterLocation, matchesLocationFilter, matchesLabelFilter]);

  // Queue items eligible for an "if started now" ETA (#2740).
  //
  // The ETA answers "when would this finish if it began right now", so it may
  // only appear on items that really could begin right now. waiting_reason now
  // covers the pinned-printer case too (#3074), but it is still not enough on
  // its own: it says whether the scheduler had a reason to hold the item on its
  // last pass, not whether this item is the one that printer takes next. Two
  // items pinned to the same free printer both come back with no reason, and
  // only one of them can start now — which is what the ordering below works out.
  //
  // Computed from the unfiltered queue on purpose — hiding a printer behind the
  // location filter must not make its printer look free.
  const etaEligibleIds = useMemo(() => {
    const eligible = new Set<number>();
    if (!queue) return eligible;

    const busyPrinters = new Set<number>();
    queue.forEach(item => {
      if (item.status === 'printing' && item.printer_id) busyPrinters.add(item.printer_id);
    });

    const isFutureScheduled = (item: PrintQueueItem): boolean => {
      if (!item.scheduled_time) return false;
      return (parseUTCDate(item.scheduled_time)?.getTime() ?? 0) > Date.now();
    };

    // Mirrors the scheduler's own ordering so "next up" here means the item the
    // scheduler would actually dispatch next, not whatever the user sorted by.
    // Bucketed by printer immediately below, so the within-lane comparator is
    // the right one -- no cross-lane grouping needed.
    const schedulerOrder = (a: PrintQueueItem, b: PrintQueueItem): number =>
      compareQueueOrder(a, b, settings?.queue_shortest_first ?? false);

    // Claimants for each printer, in the order the scheduler would take them.
    // Staged and future-scheduled items are excluded: the scheduler skips both
    // without marking the printer busy, so neither holds up the item behind it.
    const isSkippedForFilament = (item: PrintQueueItem): boolean => {
      const reason = item.waiting_reason;
      if (!reason) return false;
      return (
        (reason.includes('Waiting for filament: ') || reason.includes('No matching material/color')) &&
        !reason.endsWith(' · has priority')
      );
    };
    const contenders = new Map<number, PrintQueueItem[]>();
    queue
      .filter(
        item =>
          item.status === 'pending' &&
          item.printer_id != null &&
          !item.manual_start &&
          !isFutureScheduled(item) &&
          // Loaded filament first (#3587): a job skipped for missing filament is
          // not what dispatches next, so it must not block the job behind it.
          // One with priority does hold its printer, so it stays.
          !isSkippedForFilament(item)
      )
      .sort(schedulerOrder)
      .forEach(item => {
        const list = contenders.get(item.printer_id!) ?? [];
        list.push(item);
        contenders.set(item.printer_id!, list);
      });

    queue.forEach(item => {
      if (item.status !== 'pending') return;
      // Blocked, scheduled for later, or no usable duration to add.
      if (item.waiting_reason) return;
      if (isFutureScheduled(item)) return;
      if (item.print_time_seconds == null || item.print_time_seconds <= 0) return;
      // Conditional on an earlier print's outcome, which the UI cannot see: the
      // scheduler may skip it outright rather than ever running it.
      if (item.require_previous_success) return;

      // Model-based items have no printer yet; an empty waiting_reason is the
      // scheduler saying it found one, so trust that.
      if (item.printer_id == null) {
        eligible.add(item.id);
        return;
      }

      if (busyPrinters.has(item.printer_id)) return;
      // Staged items wait on the user, not on the queue, so they are startable
      // whenever their printer is free regardless of what is queued ahead.
      if (item.manual_start) {
        eligible.add(item.id);
        return;
      }
      if (contenders.get(item.printer_id)?.[0]?.id === item.id) eligible.add(item.id);
    });

    return eligible;
  }, [queue, settings?.queue_shortest_first]);

  // The ETA is "now + duration", so it goes stale on its own. Nothing else
  // re-renders these rows while the queue payload is unchanged (react-query's
  // structural sharing keeps the reference stable), so drive it from a clock of
  // our own. Only runs while an ETA is actually on screen.
  const [etaNow, setEtaNow] = useState(() => Date.now());
  const hasEtas = etaEligibleIds.size > 0;
  useEffect(() => {
    if (!hasEtas) return;
    setEtaNow(Date.now());
    const id = setInterval(() => setEtaNow(Date.now()), 30000);
    return () => clearInterval(id);
  }, [hasEtas]);

  // The Timeline needs live status for hidden running jobs and pinned jobs
  // waiting for plate confirmation, even when filters hide those jobs.
  const printerStatusIds = useMemo(() => {
    const ids = new Set<number>();
    const items = isTimeline ? activeQueue ?? EMPTY_QUEUE : activeItems;
    items.forEach(item => {
      if (item.status === 'printing' && item.printer_id) ids.add(item.printer_id);
    });
    if (isTimeline) {
      for (const item of items) {
        if (item.status === 'pending' && !item.manual_start && item.printer_id != null &&
            isPlateConfirmationWaitingReason(item.waiting_reason)) {
          ids.add(item.printer_id);
        }
      }
    }
    return Array.from(ids);
  }, [isTimeline, activeQueue, activeItems]);

  // Fetch printer statuses for the printers the current view needs.
  const printerStatusQueries = useQueries({
    queries: printerStatusIds.map(printerId => ({
      queryKey: ['printerStatus', printerId],
      queryFn: () => api.getPrinterStatus(printerId),
      refetchInterval: 5000,
    })),
  });

  // Build a map of printer_id -> state for quick lookup
  const printerStateMap = useMemo(() => {
    const map: Record<number, string | null> = {};
    printerStatusIds.forEach((printerId, index) => {
      const result = printerStatusQueries[index];
      if (result?.data?.state) {
        map[printerId] = result.data.state;
      }
    });
    return map;
  }, [printerStatusIds, printerStatusQueries]);

  // Build a map of printer_id -> full status for timeline view
  const printerStatusMap = useMemo(() => {
    const map: Record<number, { connected: boolean; progress?: number; remaining_time?: number; state?: string }> = {};
    printerStatusIds.forEach((printerId, index) => {
      const result = printerStatusQueries[index];
      if (result?.data) {
        map[printerId] = {
          connected: result.data.connected,
          progress: result.data.progress ?? undefined,
          remaining_time: result.data.remaining_time ?? undefined,
          state: result.data.state ?? undefined,
        };
      }
    });
    return map;
  }, [printerStatusIds, printerStatusQueries]);

  // Filtered and sorted by the server; see the history query above.
  const historyItems = historyPage?.items ?? EMPTY_QUEUE;

  // Calculate total queue time
  const totalQueueTime = useMemo(() => {
    return pendingItems.reduce((acc, item) => acc + (item.print_time_seconds || 0), 0);
  }, [pendingItems]);

  // Calculate total material weight
  const totalWeight = useMemo(() => {
    return pendingItems.reduce((acc, item) => acc + (item.filament_used_grams || 0), 0);
  }, [pendingItems]);

  const handleDragStart = (event: DragStartEvent) => {
    const id = event.active.id;
    setActiveDragId(typeof id === 'number' || typeof id === 'string' ? id : null);
  };

  // The new order of the rows on screen, as positions. A filter (printer,
  // location, label #3847) hides other pending jobs: the visible ones then
  // swap among the positions they already hold, so the hidden jobs keep
  // theirs. Numbering them 1..n would put them ahead of every hidden job.
  const positionsFor = (reordered: PrintQueueItem[]) => {
    const filtered = filterPrinter != null || !!filterLocation || !!filterLabel.trim();
    const slots = filtered ? reordered.map((i) => i.position).sort((a, b) => a - b) : null;
    return reordered.map((item, index) => ({ id: item.id, position: slots ? slots[index] : index + 1 }));
  };

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    setActiveDragId(null);
    if (!over || active.id === over.id) return;

    // Resolve dragged source → movingIds (preserving order from pendingItems).
    //   - `batch-<id>`: every child of that batch, in their current order
    //   - selected + dragged is one of them: contiguous multi-drag block
    //   - otherwise: single row
    let movingIds: number[];
    const activeId = active.id;
    if (typeof activeId === 'string' && activeId.startsWith('batch-')) {
      const batchId = Number(activeId.slice('batch-'.length));
      movingIds = pendingItems.filter((i) => i.batch_id === batchId).map((i) => i.id);
    } else {
      const draggedId = activeId as number;
      movingIds = selectedItems.includes(draggedId) && selectedItems.length > 1
        ? selectedItems.slice().sort((a, b) => {
            const ai = pendingItems.findIndex((i) => i.id === a);
            const bi = pendingItems.findIndex((i) => i.id === b);
            return ai - bi;
          })
        : [draggedId];
    }
    if (movingIds.length === 0) return;

    // Resolve drop target → index inside pendingItems. A `batch-<id>` drop
    // target anchors at the batch's first child, so dropping above another
    // batch lands the moving block immediately before it.
    let overIndex: number;
    const overId = over.id;
    if (typeof overId === 'string' && overId.startsWith('batch-')) {
      const overBatchId = Number(overId.slice('batch-'.length));
      overIndex = pendingItems.findIndex((i) => i.batch_id === overBatchId);
    } else {
      overIndex = pendingItems.findIndex((i) => i.id === overId);
    }
    if (overIndex === -1) return;

    // Remove the moving items, then re-insert at overIndex (adjusted).
    const overAnchor = pendingItems[overIndex];
    const remaining = pendingItems.filter((i) => !movingIds.includes(i.id));
    let insertAt = remaining.findIndex((i) => i.id === overAnchor.id);
    if (insertAt === -1) insertAt = overIndex;
    // If dragging downward across the drop target, insert AFTER it; upward
    // = before. dnd-kit's `over` is the row under the pointer, not the gap.
    const firstMovingIndex = pendingItems.findIndex((i) => i.id === movingIds[0]);
    if (firstMovingIndex < overIndex) insertAt += 1;
    const reordered = [
      ...remaining.slice(0, insertAt),
      ...movingIds
        .map((id) => pendingItems.find((i) => i.id === id))
        .filter((x): x is PrintQueueItem => !!x),
      ...remaining.slice(insertAt),
    ];

    reorderMutation.mutate(positionsFor(reordered));
  };

  // Group pending items by batch_id. Items with batch_id null render as
  // standalone rows; items sharing a batch_id render as a collapsible
  // group keyed by that id. Items inside a group keep their original
  // relative order from pendingItems.
  const groupedRows = useMemo<QueueRow[]>(() => {
    const rows: QueueRow[] = [];
    const seenBatches = new Set<number>();
    for (const item of pendingItems) {
      if (item.batch_id != null) {
        if (seenBatches.has(item.batch_id)) continue;
        seenBatches.add(item.batch_id);
        const siblings = pendingItems.filter((s) => s.batch_id === item.batch_id);
        rows.push({
          kind: 'batch',
          batchId: item.batch_id,
          batchName: item.batch_name || t('queue.batch.defaultName'),
          items: siblings,
        });
      } else {
        rows.push({ kind: 'item', item });
      }
    }
    return rows;
  }, [pendingItems, t]);

  // Mobile tap-to-reorder (#2667). The desktop drag handle is hidden on
  // phones and touch-drag is unreliable, so pending rows get up/down arrows.
  // Reordering only has a defined meaning in the manual "position" sort with
  // SJF off — any other sort re-orders the list itself, so we don't offer it.
  const canReorderManually =
    hasPermission('queue:reorder') &&
    pendingSortBy === 'position' &&
    !settings?.queue_shortest_first;

  const rowItemIds = (row: QueueRow): number[] =>
    row.kind === 'item' ? [row.item.id] : row.items.map((i) => i.id);

  // Move a block of items to sit immediately before (or after) an anchor item
  // in the global pending order, then persist — the same remove-and-reinsert
  // shape as handleDragEnd, so arrows and drag agree. Anchoring to a real item
  // id keeps it correct in the printer-grouped layout, where a bucket's rows
  // aren't contiguous in the global order.
  const moveBlockRelativeTo = (
    movingIds: number[],
    anchorId: number,
    placeAfter: boolean,
  ) => {
    const remaining = pendingItems.filter((i) => !movingIds.includes(i.id));
    let insertAt = remaining.findIndex((i) => i.id === anchorId);
    if (insertAt === -1) return;
    if (placeAfter) insertAt += 1;
    const movingItems = movingIds
      .map((id) => pendingItems.find((i) => i.id === id))
      .filter((x): x is PrintQueueItem => !!x);
    const reordered = [
      ...remaining.slice(0, insertAt),
      ...movingItems,
      ...remaining.slice(insertAt),
    ];
    reorderMutation.mutate(positionsFor(reordered));
  };

  // Build up/down thunks for the row at `idx` within its displayed sibling
  // list (the flat list, or a single printer bucket). Undefined at a boundary
  // (button rendered disabled) or when manual reorder isn't available.
  const rowMovers = (
    rows: QueueRow[],
    idx: number,
  ): { onMoveUp?: () => void; onMoveDown?: () => void } => {
    if (!canReorderManually) return {};
    const moving = rowItemIds(rows[idx]);
    const onMoveUp =
      idx > 0
        ? () => moveBlockRelativeTo(moving, rowItemIds(rows[idx - 1])[0], false)
        : undefined;
    const onMoveDown =
      idx < rows.length - 1
        ? () => {
            const next = rowItemIds(rows[idx + 1]);
            moveBlockRelativeTo(moving, next[next.length - 1], true);
          }
        : undefined;
    return { onMoveUp, onMoveDown };
  };

  // SortableContext ID list.
  // - Standalone pending items: their numeric id.
  // - Batch parents: the synthetic `batch-<id>` string, always present so the
  //   group itself is draggable and acts as a drop target whether collapsed
  //   or expanded.
  // - Expanded batch children: their numeric id, so within-batch reorder
  //   keeps working. Collapsed children are detached from the DOM and
  //   intentionally omitted to keep dnd-kit's collision resolver clean.
  const sortableIds = useMemo<(number | string)[]>(() => {
    const ids: (number | string)[] = [];
    for (const row of groupedRows) {
      if (row.kind === 'item') {
        ids.push(row.item.id);
      } else {
        ids.push(`batch-${row.batchId}`);
        const collapsed = batchCollapsed[row.batchId] ?? true;
        if (!collapsed) {
          for (const child of row.items) ids.push(child.id);
        }
      }
    }
    return ids;
  }, [groupedRows, batchCollapsed]);

  // Items already in a batch can't be grouped; "Group as batch" only shows
  // when 2+ ungrouped items are selected.
  const canGroupSelected = useMemo(() => {
    if (selectedItems.length < 2) return false;
    return selectedItems.every((id) => {
      const item = pendingItems.find((p) => p.id === id);
      return item && item.batch_id == null;
    });
  }, [selectedItems, pendingItems]);

  const toggleBatchCollapsed = (id: number) => {
    setBatchCollapsed((prev) => ({ ...prev, [id]: !(prev[id] ?? true) }));
  };

  // Group by printer view. Items are bucketed by printer_id (null = model
  // assignment or unassigned, keyed by target_model or "unassigned").
  type PrinterBucket = {
    key: string;
    printerId: number | null;
    targetModel: string | null;
    label: string;
    isUnassigned: boolean;
    rows: QueueRow[];
  };

  const printerBuckets = useMemo<PrinterBucket[]>(() => {
    const buckets = new Map<string, PrinterBucket>();
    const bucketForItem = (item: PrintQueueItem): { key: string; label: string; printerId: number | null; targetModel: string | null; isUnassigned: boolean } => {
      if (item.printer_id) {
        return {
          key: `printer:${item.printer_id}`,
          label: item.printer_name || `Printer #${item.printer_id}`,
          printerId: item.printer_id,
          targetModel: null,
          isUnassigned: false,
        };
      }
      // A cross-model item (#671) is waiting on several models. Its own
      // target_model is just the first candidate mirrored onto the row, so
      // bucketing on it would file the job under one printer it might never
      // run on — and the row underneath already says "Any H2D / X1C".
      if ((item.variants?.length ?? 0) > 1) {
        const models = item.variants!.map((v) => v.target_model).join(' / ');
        return {
          key: `models:${models}`,
          label: `${t('queue.filter.any')} ${models}`,
          printerId: null,
          targetModel: null,
          isUnassigned: false,
        };
      }
      // A job that may also run on more models (#2590) waits on all of them,
      // filed like a cross-model item rather than under its first model.
      if (item.target_model && item.extra_target_models?.length) {
        const models = [item.target_model, ...item.extra_target_models].join(' / ');
        return {
          key: `models:${models}`,
          label: `${t('queue.filter.any')} ${models}`,
          printerId: null,
          targetModel: null,
          isUnassigned: false,
        };
      }
      if (item.target_model) {
        return {
          key: `model:${item.target_model}`,
          label: `${t('queue.filter.any')} ${item.target_model}`,
          printerId: null,
          targetModel: item.target_model,
          isUnassigned: false,
        };
      }
      return {
        key: 'unassigned',
        label: t('queue.filter.unassigned'),
        printerId: null,
        targetModel: null,
        isUnassigned: true,
      };
    };

    for (const row of groupedRows) {
      const representative = row.kind === 'item' ? row.item : row.items[0];
      if (!representative) continue;
      const meta = bucketForItem(representative);
      if (!buckets.has(meta.key)) {
        buckets.set(meta.key, { ...meta, rows: [] });
      }
      buckets.get(meta.key)!.rows.push(row);
    }
    return Array.from(buckets.values()).sort((a, b) => {
      if (a.isUnassigned && !b.isUnassigned) return 1;
      if (!a.isUnassigned && b.isUnassigned) return -1;
      return a.label.localeCompare(b.label);
    });
  }, [groupedRows, t]);

  // #1818: printers whose queue is gated by a prior failure that's poisoning
  // downstream `require_previous_success` items. We surface a per-printer
  // Resume banner above the active queue so the user can clear the gate +
  // restore the skipped jobs in one click, without re-queuing each one.
  // Detection key: skipped + the scheduler's exact gate string. Other skip
  // reasons (filament deficit, etc.) get their own UX and stay untouched.
  const gateBlockedPrinters = useMemo<
    Array<{ printerId: number; printerName: string; skippedCount: number }>
  >(() => {
    const counts = new Map<number, { name: string; count: number }>();
    queue?.forEach((item) => {
      if (
        item.status === 'skipped' &&
        item.error_message === 'Previous print failed or was aborted' &&
        item.printer_id
      ) {
        const existing = counts.get(item.printer_id);
        if (existing) {
          existing.count += 1;
        } else {
          counts.set(item.printer_id, {
            name: item.printer_name || `Printer #${item.printer_id}`,
            count: 1,
          });
        }
      }
    });
    return Array.from(counts.entries())
      .map(([printerId, { name, count }]) => ({
        printerId,
        printerName: name,
        skippedCount: count,
      }))
      .sort((a, b) => a.printerName.localeCompare(b.printerName));
  }, [queue]);

  // Models whose "any printer" jobs wait on a printer whose last print failed.
  // Named by the scheduler per job (#3965): the job's own target_model is the
  // version it checked last, and its reason may name other waits too.
  const gateBlockedModels = useMemo<Array<{ model: string; waitingCount: number }>>(() => {
    const counts = new Map<string, number>();
    queue?.forEach((item) => {
      if (item.status !== 'pending' || item.printer_id) return;
      for (const model of item.gate_failed_models ?? []) {
        counts.set(model, (counts.get(model) ?? 0) + 1);
      }
    });
    return Array.from(counts.entries())
      .map(([model, waitingCount]) => ({ model, waitingCount }))
      .sort((a, b) => a.model.localeCompare(b.model));
  }, [queue]);

  const aggregateForRows = (rows: QueueRow[]) => {
    let count = 0;
    let time = 0;
    let weight = 0;
    for (const row of rows) {
      const items = row.kind === 'item' ? [row.item] : row.items;
      for (const item of items) {
        count += 1;
        time += item.print_time_seconds || 0;
        weight += item.filament_used_grams || 0;
      }
    }
    return { count, time, weight };
  };

  return (
    <QueueDuplicateContext.Provider value={duplicateContext}>
    <div className="p-4 md:p-8">
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-3">
            <ListOrdered className="w-7 h-7 text-bambu-green" />
            {t('queue.title')}
          </h1>
          <p className="text-bambu-gray mt-1">{t('queue.subtitle')}</p>
        </div>
      </div>

      {/* Tab strip — Active queue is the main view; History and Timeline
          live in their own tabs so the queue page stays focused. */}
      <div className="flex gap-1 border-b border-bambu-dark-tertiary mb-6 overflow-x-auto">
        {([
          { id: 'queue' as const, label: t('queue.tabs.queue'), icon: Clock, count: pendingItems.length + activeItems.length },
          // #3615: same query as the To do button in the navigation, so the counts agree.
          { id: 'todo' as const, label: t('queueTodo.title'), icon: ListChecks, count: queueTodo?.count ?? 0 },
          { id: 'batches' as const, label: t('queue.tabs.batches'), icon: Package, count: activeBatchCount },
          { id: 'history' as const, label: t('queue.tabs.history'), icon: ListOrdered, count: historyTotal },
          { id: 'timeline' as const, label: t('queue.tabs.timeline'), icon: GanttChart, count: null as number | null },
          // Slicer Pipelines dashboard (#1425 PR C). Lives here instead of
          // its own sidebar entry so the Print Queue page is the single
          // place an operator looks for "what's running / what ran".
          { id: 'pipelines' as const, label: t('queue.tabs.pipelines'), icon: Workflow, count: null as number | null },
        ]).map(({ id, label, icon: Icon, count }) => (
          <button
            key={id}
            onClick={() => setActiveTab(id)}
            className={`px-4 py-2.5 text-sm flex items-center gap-2 border-b-2 -mb-px transition-colors whitespace-nowrap ${
              activeTab === id
                ? 'text-white border-bambu-green font-medium'
                : 'text-bambu-gray border-transparent hover:text-white'
            }`}
          >
            <Icon className="w-4 h-4" />
            {label}
            {count !== null && count > 0 && (
              <span className={`text-xs px-1.5 py-0.5 rounded-full ${
                activeTab === id ? 'bg-bambu-green/20 text-bambu-green' : 'bg-bambu-dark-tertiary text-bambu-gray'
              }`}>
                {count}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* Summary Stats — about the print queue, not pipelines. */}
      {activeTab !== 'pipelines' && activeTab !== 'batches' && activeTab !== 'todo' && <QueueStatsBar
        activeCount={activeItems.length}
        pendingCount={pendingItems.length}
        totalTime={totalQueueTime}
        totalWeight={totalWeight}
        historyCount={historyTotal}
        t={t}
      />}

      {/* #1818: Resume-after-failure banner. One row per printer whose queue
          is gated by a prior failed/aborted print. Visible regardless of
          tab/layout so the user can clear the gate without hunting for
          skipped items. Hidden entirely when no gates are active. */}
      {activeTab === 'queue' && gateBlockedPrinters.length > 0 && hasPermission('queue:update_all' as Permission) && (
        <div className="mb-4 space-y-2">
          {gateBlockedPrinters.map(({ printerId, printerName, skippedCount }) => (
            <div
              key={printerId}
              className="flex items-center gap-3 px-4 py-3 bg-orange-50 dark:bg-orange-500/10 border border-orange-300 dark:border-orange-500/30 rounded-lg"
            >
              <AlertCircle className="w-5 h-5 text-orange-600 dark:text-orange-400 flex-shrink-0" />
              <div className="flex-1 min-w-0">
                <div className="text-sm text-orange-800 dark:text-orange-200">
                  {t('queue.resumeAfterFailure.banner', {
                    printer: printerName,
                    count: skippedCount,
                  })}
                </div>
                <div className="text-xs text-orange-800/80 dark:text-orange-200/70 mt-0.5">
                  {t('queue.resumeAfterFailure.bannerHint')}
                </div>
              </div>
              <button
                onClick={() =>
                  setResumeConfirm({ printerId, printerName, skippedCount })
                }
                className="flex items-center gap-1.5 px-3 py-1.5 bg-orange-100 dark:bg-orange-500/20 hover:bg-orange-200 dark:hover:bg-orange-500/30 text-orange-900 dark:text-orange-100 text-sm rounded-md border border-orange-300 dark:border-orange-500/40 transition-colors flex-shrink-0"
              >
                <PlayCircle className="w-4 h-4" />
                {t('queue.resumeAfterFailure.button')}
              </button>
            </div>
          ))}
        </div>
      )}

      {activeTab === 'queue' && gateBlockedModels.length > 0 && hasPermission('queue:update_all' as Permission) && (
        <div className="mb-4 space-y-2">
          {gateBlockedModels.map(({ model, waitingCount }) => (
            <div
              key={model}
              className="flex items-center gap-3 px-4 py-3 bg-orange-50 dark:bg-orange-500/10 border border-orange-300 dark:border-orange-500/30 rounded-lg"
            >
              <AlertCircle className="w-5 h-5 text-orange-600 dark:text-orange-400 flex-shrink-0" />
              <div className="flex-1 min-w-0">
                <div className="text-sm text-orange-800 dark:text-orange-200">
                  {t('queue.resumeModelAfterFailure.banner', { model, count: waitingCount })}
                </div>
                <div className="text-xs text-orange-800/80 dark:text-orange-200/70 mt-0.5">
                  {t('queue.resumeModelAfterFailure.bannerHint', { model })}
                </div>
              </div>
              <button
                onClick={() => setResumeModelConfirm(model)}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-orange-100 dark:bg-orange-500/20 hover:bg-orange-200 dark:hover:bg-orange-500/30 text-orange-900 dark:text-orange-100 text-sm rounded-md border border-orange-300 dark:border-orange-500/40 transition-colors flex-shrink-0"
              >
                <PlayCircle className="w-4 h-4" />
                {t('queue.resumeAfterFailure.button')}
              </button>
            </div>
          ))}
        </div>
      )}

      {/* Filters — about the print queue items (printer / status / location).
          The Pipelines tab has its own pipeline + status filters inside the
          dashboard, so this row is hidden when that tab is active. */}
      {activeTab !== 'pipelines' && activeTab !== 'batches' && activeTab !== 'todo' && (
      <div className="flex flex-wrap items-center gap-2 sm:gap-4 mb-6">
        <select
          className="px-2 sm:px-3 py-2 text-sm sm:text-base bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none min-w-0 flex-1 sm:flex-none"
          value={filterPrinter === -1 ? 'unassigned' : (filterPrinter || '')}
          onChange={(e) => {
            const val = e.target.value;
            if (val === 'unassigned') setFilterPrinter(-1);
            else if (val === '') setFilterPrinter(null);
            else setFilterPrinter(Number(val));
          }}
        >
          <option value="">{t('queue.filter.allPrinters')}</option>
          <option value="unassigned">{t('queue.filter.unassigned')}</option>
          {printers?.map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>

        <select
          className="px-2 sm:px-3 py-2 text-sm sm:text-base bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none min-w-0 flex-1 sm:flex-none"
          value={filterStatus}
          onChange={(e) => setFilterStatus(e.target.value)}
        >
          <option value="">{t('queue.filter.allStatus')}</option>
          <option value="pending">{t('queue.status.pending')}</option>
          <option value="printing">{t('queue.status.printing')}</option>
          <option value="completed">{t('queue.status.completed')}</option>
          <option value="failed">{t('queue.status.failed')}</option>
          <option value="skipped">{t('queue.status.skipped')}</option>
          <option value="cancelled">{t('queue.status.cancelled')}</option>
        </select>

        {uniqueLocations.length > 0 && (
          <select
            className="px-2 sm:px-3 py-2 text-sm sm:text-base bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none min-w-0 flex-1 sm:flex-none"
            value={filterLocation}
            onChange={(e) => setFilterLocation(e.target.value)}
          >
            <option value="">{t('queue.filter.allLocations')}</option>
            {uniqueLocations.map((loc) => (
              <option key={loc} value={loc}>{loc}</option>
            ))}
          </select>
        )}

        <input
          type="search"
          value={filterLabel}
          onChange={(e) => setFilterLabel(e.target.value)}
          placeholder={t('queue.filter.label')}
          aria-label={t('queue.filter.label')}
          className="px-2 sm:px-3 py-2 text-sm sm:text-base bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white placeholder-bambu-gray focus:border-bambu-green focus:outline-none min-w-0 flex-1 sm:flex-none sm:w-48"
        />

        <div className="hidden sm:block flex-1" />

        {activeTab === 'history' && historyTotal > 0 && (
          <Button
            className="w-full sm:w-auto"
            variant="secondary"
            size="sm"
            onClick={() => setShowClearHistoryConfirm(true)}
            disabled={!hasPermission('queue:delete_all')}
            title={!hasPermission('queue:delete_all') ? t('queue.permissions.noClearHistory') : undefined}
          >
            <Trash2 className="w-4 h-4" />
            {t('queue.clearHistory')}
          </Button>
        )}
      </div>
      )}

      {/* Queue-tab controls: layout toggle (Position / Printer) + SJF.
          Hidden on History/Timeline tabs since they don't apply. */}
      {activeTab === 'queue' && (
        <div className="flex flex-wrap items-center gap-3 mb-6">
          <div className="inline-flex items-center bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg p-0.5">
            <button
              className={`px-3 py-1.5 text-xs sm:text-sm rounded-md transition-colors flex items-center gap-1.5 ${
                activeLayout === 'position' ? 'bg-bambu-dark-tertiary text-white' : 'text-bambu-gray hover:text-white'
              }`}
              onClick={() => setActiveLayout('position')}
              title={t('queue.layout.flatList')}
            >
              <List className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{t('queue.layout.flatList')}</span>
            </button>
            <button
              className={`px-3 py-1.5 text-xs sm:text-sm rounded-md transition-colors flex items-center gap-1.5 ${
                activeLayout === 'printer' ? 'bg-bambu-dark-tertiary text-white' : 'text-bambu-gray hover:text-white'
              }`}
              onClick={() => setActiveLayout('printer')}
              title={t('queue.layout.groupByPrinter')}
            >
              <Printer className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{t('queue.layout.byPrinter')}</span>
            </button>
          </div>
          <button
            onClick={() => {
              const newValue = !(settings?.queue_shortest_first ?? false);
              sjfMutation.mutate(newValue);
            }}
            className={`flex items-center gap-1 px-2 py-1.5 text-xs rounded-lg border transition-colors ${
              settings?.queue_shortest_first
                ? 'bg-bambu-green/20 border-bambu-green text-bambu-green'
                : 'bg-bambu-dark-secondary border-bambu-dark-tertiary text-bambu-gray hover:text-white hover:border-bambu-gray'
            }`}
            title={t('queue.sjf.tooltip', 'Shortest Job First — scheduler prioritizes shorter prints')}
          >
            <Snail className="w-4 h-4" />
            <span className="hidden sm:inline">{t('queue.sjf.label', 'SJF')}</span>
            <span className={`w-1.5 h-1.5 rounded-full ${settings?.queue_shortest_first ? 'bg-bambu-green' : 'bg-bambu-gray'}`} />
          </button>
        </div>
      )}

      {/* Pipelines tab short-circuits before the queue-empty branch so the
          dashboard renders even when the regular queue is empty. */}
      {activeTab === 'pipelines' ? (
        <PipelineRunsView />
      ) : activeTab === 'batches' ? (
        <BatchOrdersView hasPermission={hasPermission} t={t} focusBatchId={focusBatchId} />
      ) : activeTab === 'todo' ? (
        // #3615: everything the queue waits on, grouped by printer.
        queueTodoLoading ? (
          <div className="text-center py-12 text-bambu-gray">{t('common.loading')}</div>
        ) : queueTodo && queueTodo.count > 0 && queueTodo.groups.some((group) => group.entries.length > 0) ? (
          <QueueTodoList todo={queueTodo} onOpenQueue={() => setActiveTab('queue')} />
        ) : (
          <Card className="p-12 text-center border-dashed" data-testid="queue-todo-empty">
            <ListChecks className="w-16 h-16 text-bambu-gray mx-auto mb-4 opacity-50" />
            <p className="text-bambu-gray max-w-md mx-auto">{t('queueTodo.empty')}</p>
          </Card>
        )
      ) : isLoading || (activeTab === 'history' && historyLoading) ? (
        <div className="text-center py-12 text-bambu-gray">{t('common.loading')}</div>
      ) : isTimeline && filterStatus && !['pending', 'printing'].includes(filterStatus) ? (
        <div className="p-3 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark/40 text-xs text-bambu-gray">
          {t('queue.timeline.activeOnly')}
        </div>
      ) : !isTimeline && queue?.length === 0 && !historyLoading && historyTotal === 0 ? (
        <Card className="p-12 text-center border-dashed">
          <Calendar className="w-16 h-16 text-bambu-gray mx-auto mb-4 opacity-50" />
          <h3 className="text-xl font-medium text-white mb-2">{t('queue.empty.title')}</h3>
          <p className="text-bambu-gray max-w-md mx-auto">
            {t('queue.empty.description')}
          </p>
        </Card>
      ) : activeTab === 'timeline' ? (
        <QueueTimelineView
          queueItems={activeQueue ?? EMPTY_QUEUE}
          matchesFilter={matchesTimelineFilter}
          printers={printers || []}
          printerStatuses={printerStatusMap}
          sjfEnabled={settings?.queue_shortest_first ?? false}
          onItemClick={(item) => {
            if (['completed', 'failed', 'skipped', 'cancelled'].includes(item.status)) {
              if (hasPermission('queue:create') && !duplicateMutation.isPending) requeue(item);
            } else if (item.status === 'pending') {
              setEditItem(item);
            } else if (item.status === 'printing') {
              setConfirmAction({ type: 'stop', item });
            }
          }}
          t={t}
        />
      ) : activeTab === 'history' ? (
        <HistorySection
          items={historyItems}
          total={historyTotal}
          visibleCount={historyVisibleCount}
          onShowMore={() => setHistoryVisibleCount((c) => c + HISTORY_PAGE_SIZE)}
          sortBy={historySortBy}
          sortAsc={historySortAsc}
          onSortByChange={setHistorySortBy}
          onSortAscToggle={() => setHistorySortAsc(!historySortAsc)}
          onRemove={(item) => setConfirmAction({ type: 'remove', item })}
          onRequeue={requeue}
          requeueBusy={duplicateMutation.isPending}
          timeFormat={timeFormat}
          batchCollapsed={batchCollapsed}
          toggleBatchCollapsed={toggleBatchCollapsed}
          hasPermission={hasPermission}
          canModify={canModify}
          billingEnabled={settings?.billing_enabled === true}
          t={t}
        />
      ) : (
        <div className="space-y-6 sm:space-y-8">
          {/* Active Prints */}
          {activeItems.length > 0 && (
            <div>
              <h2 className="text-base sm:text-lg font-semibold text-white mb-3 sm:mb-4 flex items-center gap-2">
                <div className="w-2 h-2 rounded-full bg-blue-400 animate-pulse" />
                {t('queue.sections.currentlyPrinting')}
              </h2>
              <div className="space-y-2 sm:space-y-3">
                {activeItems.map((item) => (
                  <SortableQueueItem
                    key={item.id}
                    item={item}
                    onEdit={() => {}}
                    onCancel={() => {}}
                    onRemove={() => {}}
                    onStop={() => setConfirmAction({ type: 'stop', item })}
                    onRequeue={() => {}}
                    onStart={() => {}}
                    timeFormat={timeFormat}
                    hasPermission={hasPermission}
                    canModify={canModify}
                    printerState={item.printer_id ? printerStateMap[item.printer_id] : null}
                    t={t}
                  />
                ))}
              </div>
            </div>
          )}

          {/* Pending Queue */}
          {pendingItems.length > 0 && (
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2 mb-3 sm:mb-4">
                <h2 className="text-base sm:text-lg font-semibold text-white flex items-center gap-2">
                  <Clock className="w-4 h-4 sm:w-5 sm:h-5 text-yellow-600 dark:text-yellow-400" />
                  {t('queue.sections.queued')}
                  <span className="text-xs sm:text-sm font-normal text-bambu-gray">
                    ({t('queue.itemCount', { count: pendingItems.length })})
                  </span>
                  <span className="hidden sm:inline text-xs text-bambu-gray ml-2" title={t('queue.reorderHint')}>
                    {t('queue.dragToReorder')}
                  </span>
                </h2>
                <div className="flex items-center gap-2">
                  <select
                    className="px-2 sm:px-3 py-1.5 text-xs sm:text-sm bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                    value={pendingSortBy}
                    onChange={(e) => setPendingSortBy(e.target.value as 'position' | 'name' | 'printer' | 'time' | 'printTime')}
                  >
                    <option value="position">{t('queue.sort.byPosition')}</option>
                    <option value="name">{t('queue.sort.byName')}</option>
                    <option value="printer">{t('queue.sort.byPrinter')}</option>
                    <option value="time">{t('queue.sort.bySchedule')}</option>
                    <option value="printTime">{t('queue.sort.byPrintTime')}</option>
                  </select>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => setPendingSortAsc(!pendingSortAsc)}
                    title={pendingSortAsc ? t('common.ascending') : t('common.descending')}
                    className="px-2"
                  >
                    {pendingSortAsc ? <ArrowUp className="w-4 h-4" /> : <ArrowDown className="w-4 h-4" />}
                  </Button>
                </div>
              </div>

              {/* Bulk action toolbar (now with "Group as batch") */}
              <div className="flex flex-wrap items-center gap-2 sm:gap-3 mb-3 sm:mb-4 p-2 sm:p-3 bg-bambu-dark rounded-lg">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={handleSelectAll}
                  className="flex items-center gap-1.5 sm:gap-2 text-xs sm:text-sm"
                >
                  {selectedItems.length === pendingItems.length && pendingItems.length > 0 ? (
                    <CheckSquare className="w-4 h-4 text-bambu-green" />
                  ) : (
                    <Square className="w-4 h-4" />
                  )}
                  {selectedItems.length === pendingItems.length && pendingItems.length > 0 ? t('queue.bulkEdit.deselectAll') : t('queue.bulkEdit.selectAll')}
                </Button>
                {selectedItems.length > 0 && (
                  <>
                    <span className="text-xs sm:text-sm text-bambu-gray">
                      {t('queue.bulkEdit.selected', { count: selectedItems.length })}
                    </span>
                    <div className="hidden sm:block h-4 w-px bg-bambu-dark-tertiary" />
                    {canGroupSelected && (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => setGroupBatchModal(true)}
                        className="flex items-center gap-1.5 sm:gap-2 text-xs sm:text-sm text-cyan-700 dark:text-cyan-300 hover:text-cyan-900 dark:hover:text-cyan-200"
                        title={t('queue.batch.groupAsBatch')}
                      >
                        <Package className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
                        <span className="hidden sm:inline">{t('queue.batch.groupAsBatch')}</span>
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() =>
                        duplicateMutation.mutate({
                          items: duplicableSelected,
                          skipped: selectedQueueItems.length - duplicableSelected.length,
                          clearSelection: true,
                        })
                      }
                      className="flex items-center gap-1.5 sm:gap-2 text-xs sm:text-sm"
                      disabled={duplicateMutation.isPending || !hasPermission('queue:create') || duplicableSelected.length === 0}
                      title={
                        !hasPermission('queue:create')
                          ? t('queue.permissions.noDuplicate')
                          : duplicableSelected.length === 0
                            ? t('queue.bulkEdit.duplicateNone')
                            : t('queue.bulkEdit.duplicateSelected')
                      }
                    >
                      <Copy className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
                      <span className="hidden sm:inline">{t('queue.bulkEdit.duplicateSelected')}</span>
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setShowBulkEditModal(true)}
                      className="flex items-center gap-1.5 sm:gap-2 text-xs sm:text-sm text-bambu-green hover:text-bambu-green-light"
                      disabled={!hasAnyPermission('queue:update_own', 'queue:update_all')}
                      title={!hasAnyPermission('queue:update_own', 'queue:update_all') ? t('queue.permissions.noEditItems') : t('queue.bulkEdit.editSelected')}
                    >
                      <Pencil className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
                      <span className="hidden sm:inline">{t('queue.bulkEdit.editSelected')}</span>
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => bulkCancelMutation.mutate(selectedItems)}
                      className="flex items-center gap-1.5 sm:gap-2 text-xs sm:text-sm text-red-600 dark:text-red-400 hover:text-red-700 dark:hover:text-red-300"
                      disabled={bulkCancelMutation.isPending || !hasAnyPermission('queue:delete_own', 'queue:delete_all')}
                      title={!hasAnyPermission('queue:delete_own', 'queue:delete_all') ? t('queue.permissions.noCancelItems') : t('queue.bulkEdit.cancelSelected')}
                    >
                      <X className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
                      <span className="hidden sm:inline">{t('queue.bulkEdit.cancelSelected')}</span>
                    </Button>
                  </>
                )}
              </div>

              <DndContext
                sensors={sensors}
                collisionDetection={closestCenter}
                onDragStart={handleDragStart}
                onDragEnd={handleDragEnd}
              >
                <SortableContext
                  items={sortableIds}
                  strategy={verticalListSortingStrategy}
                >
                  {activeLayout === 'position' ? (
                    <div className="space-y-2 sm:space-y-3">
                      {groupedRows.map((row, idx) => (
                        <QueueRowRender
                          key={row.kind === 'item' ? `item-${row.item.id}` : `batch-${row.batchId}`}
                          row={row}
                          collapsed={row.kind === 'batch' ? (batchCollapsed[row.batchId] ?? true) : false}
                          onToggleBatch={row.kind === 'batch' ? () => toggleBatchCollapsed(row.batchId) : undefined}
                          onUngroup={row.kind === 'batch' ? () => setUngroupBatchId(row.batchId) : undefined}
                          setEditItem={setEditItem}
                          setConfirmAction={setConfirmAction}
                          startMutation={startMutation}
                          selectedItems={selectedItems}
                          handleToggleSelect={handleToggleSelect}
                          timeFormat={timeFormat}
                          hasPermission={hasPermission}
                          canModify={canModify}
                          t={t}
                          etaEligibleIds={etaEligibleIds}
                          etaNow={etaNow}
                          aggregateForRows={aggregateForRows}
                          {...rowMovers(groupedRows, idx)}
                          onMoveBlock={canReorderManually ? moveBlockRelativeTo : undefined}
                        />
                      ))}
                    </div>
                  ) : (
                    <div className="space-y-4">
                      {printerBuckets.map((bucket) => {
                        const agg = aggregateForRows(bucket.rows);
                        return (
                          <div key={bucket.key}>
                            <div className="flex items-center gap-3 px-3 py-2 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-t-lg">
                              <Printer className={`w-4 h-4 ${bucket.isUnassigned ? 'text-orange-600 dark:text-orange-400' : bucket.targetModel ? 'text-blue-600 dark:text-blue-400' : 'text-bambu-green'}`} />
                              <span className="font-semibold text-white text-sm">{bucket.label}</span>
                              <span className="text-xs text-bambu-gray flex flex-wrap gap-x-3">
                                <span>{t('queue.itemCount', { count: agg.count })}</span>
                                {agg.time > 0 && <span>{formatDuration(agg.time)}</span>}
                                {agg.weight > 0 && <span>{formatWeight(agg.weight)}</span>}
                              </span>
                            </div>
                            <div className="bg-bambu-dark/40 border border-t-0 border-bambu-dark-tertiary rounded-b-lg p-2 space-y-2">
                              {bucket.rows.map((row, idx) => (
                                <QueueRowRender
                                  key={row.kind === 'item' ? `item-${row.item.id}` : `batch-${row.batchId}`}
                                  row={row}
                                  collapsed={row.kind === 'batch' ? (batchCollapsed[row.batchId] ?? true) : false}
                                  onToggleBatch={row.kind === 'batch' ? () => toggleBatchCollapsed(row.batchId) : undefined}
                                  onUngroup={row.kind === 'batch' ? () => setUngroupBatchId(row.batchId) : undefined}
                                  setEditItem={setEditItem}
                                  setConfirmAction={setConfirmAction}
                                  startMutation={startMutation}
                                  selectedItems={selectedItems}
                                  handleToggleSelect={handleToggleSelect}
                                  timeFormat={timeFormat}
                                  hasPermission={hasPermission}
                                  canModify={canModify}
                                  t={t}
                                  etaEligibleIds={etaEligibleIds}
                                  etaNow={etaNow}
                                  aggregateForRows={aggregateForRows}
                                  {...rowMovers(bucket.rows, idx)}
                                  onMoveBlock={canReorderManually ? moveBlockRelativeTo : undefined}
                                />
                              ))}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </SortableContext>
                <DragOverlay>
                  {(() => {
                    if (activeDragId === null) return null;
                    // Batch drag — show the group ghost with copy count.
                    if (typeof activeDragId === 'string' && activeDragId.startsWith('batch-')) {
                      const batchId = Number(activeDragId.slice('batch-'.length));
                      const siblings = pendingItems.filter((i) => i.batch_id === batchId);
                      if (siblings.length === 0) return null;
                      const name = siblings[0].batch_name || t('queue.batch.defaultName');
                      return (
                        <div className="flex items-center gap-3 px-3 py-2 bg-bambu-dark-secondary border-2 border-cyan-400 rounded-lg shadow-2xl">
                          <Package className="w-4 h-4 text-cyan-700 dark:text-cyan-300" />
                          <span className="text-sm text-white font-medium">
                            {t('queue.dragGhost.batch', {
                              defaultValue: '{{name}} ({{count}} copies)',
                              name,
                              count: siblings.length,
                            })}
                          </span>
                        </div>
                      );
                    }
                    // Multi-row drag — show the N-item ghost.
                    if (typeof activeDragId === 'number' && selectedItems.includes(activeDragId) && selectedItems.length > 1) {
                      return (
                        <div className="flex items-center gap-3 px-3 py-2 bg-bambu-dark-secondary border-2 border-cyan-400 rounded-lg shadow-2xl">
                          <Package className="w-4 h-4 text-cyan-700 dark:text-cyan-300" />
                          <span className="text-sm text-white font-medium">
                            {t('queue.dragGhost.multiCount', { count: selectedItems.length })}
                          </span>
                        </div>
                      );
                    }
                    return null;
                  })()}
                </DragOverlay>
              </DndContext>
            </div>
          )}
        </div>
      )}

      {/* Edit Modal */}
      {editItem && (
        <PrintModal
          mode="edit-queue-item"
          archiveId={editItem.archive_id ?? undefined}
          libraryFileId={editItem.library_file_id ?? undefined}
          archiveName={queueItemDisplayName(editItem, (n) => t('common.plusNMore', { count: n }))}
          queueItem={editItem}
          onClose={() => setEditItem(null)}
        />
      )}

      {/* Confirm Action Modal */}
      {startModals}

      {confirmAction && (
        <ConfirmModal
          title={
            confirmAction.type === 'cancel' ? t('queue.confirm.cancelTitle') :
            confirmAction.type === 'stop' ? t('queue.confirm.stopTitle') :
            t('queue.confirm.removeTitle')
          }
          message={
            confirmAction.type === 'cancel'
              ? t('queue.confirm.cancelMessage', { name: confirmAction.item.archive_name || confirmAction.item.library_file_name || t('queue.confirm.thisPrint') })
              : confirmAction.type === 'stop'
              ? t('queue.confirm.stopMessage', { name: confirmAction.item.archive_name || confirmAction.item.library_file_name || t('queue.confirm.thisPrint') })
              : t('queue.confirm.removeMessage', { name: confirmAction.item.archive_name || confirmAction.item.library_file_name || t('queue.confirm.thisItem') })
          }
          confirmText={
            confirmAction.type === 'cancel' ? t('queue.confirm.cancelButton') :
            confirmAction.type === 'stop' ? t('queue.confirm.stopButton') :
            t('common.remove')
          }
          variant="danger"
          onConfirm={() => {
            if (confirmAction.type === 'cancel') {
              cancelMutation.mutate(confirmAction.item.id);
            } else if (confirmAction.type === 'stop') {
              stopMutation.mutate(confirmAction.item.id);
            } else {
              removeMutation.mutate(confirmAction.item.id);
            }
            setConfirmAction(null);
          }}
          onCancel={() => setConfirmAction(null)}
        />
      )}

      {/* #1818: Resume-after-failure confirm */}
      {resumeConfirm && (
        <ConfirmModal
          title={t('queue.resumeAfterFailure.confirmTitle')}
          message={t('queue.resumeAfterFailure.confirmMessage', {
            printer: resumeConfirm.printerName,
            count: resumeConfirm.skippedCount,
          })}
          confirmText={t('queue.resumeAfterFailure.button')}
          variant="warning"
          onConfirm={() => resumeAfterFailureMutation.mutate(resumeConfirm.printerId)}
          onCancel={() => setResumeConfirm(null)}
        />
      )}

      {resumeModelConfirm && (
        <ConfirmModal
          title={t('queue.resumeAfterFailure.confirmTitle')}
          message={t('queue.resumeModelAfterFailure.confirmMessage', { model: resumeModelConfirm })}
          confirmText={t('queue.resumeAfterFailure.button')}
          variant="warning"
          onConfirm={() => resumeModelMutation.mutate(resumeModelConfirm)}
          onCancel={() => setResumeModelConfirm(null)}
        />
      )}

      {/* Clear History Confirm Modal */}
      {showClearHistoryConfirm && (
        <ConfirmModal
          title={t('queue.confirm.clearHistoryTitle')}
          message={t('queue.confirm.clearHistoryMessage', { count: historyTotal })}
          confirmText={t('queue.clearHistory')}
          variant="danger"
          onConfirm={() => {
            clearHistoryMutation.mutate();
            setShowClearHistoryConfirm(false);
          }}
          onCancel={() => setShowClearHistoryConfirm(false)}
        />
      )}

      {/* Bulk Edit Modal */}
      {showBulkEditModal && (
        <BulkEditModal
          selectedCount={selectedItems.length}
          printers={printers?.map(p => ({ id: p.id, name: p.name, nozzle_count: p.nozzle_count })) || []}
          onSave={(data) => {
            if (Object.keys(data).length > 0) {
              bulkUpdateMutation.mutate({ item_ids: selectedItems, ...data });
            }
          }}
          onClose={() => setShowBulkEditModal(false)}
          isSaving={bulkUpdateMutation.isPending}
          canControlPrinter={hasPermission('printers:control')}
          canClearPlate={hasPermission('printers:clear_plate')}
          hasGcodeSnippets={hasGcodeSnippets(settings)}
          t={t}
        />
      )}

      {/* Group as batch modal — name prompt */}
      {groupBatchModal && (
        <GroupBatchModal
          itemCount={selectedItems.length}
          isSaving={createBatchMutation.isPending}
          defaultName={(() => {
            // Suggest a name derived from the first selected item's source.
            const first = pendingItems.find((i) => selectedItems.includes(i.id));
            const raw = first?.archive_name || first?.library_file_name || '';
            const cleaned = raw.replace(/\.gcode\.3mf$/i, '').replace(/\.3mf$/i, '');
            return cleaned ? `${cleaned}` : t('queue.batch.defaultName');
          })()}
          onSave={(name) => createBatchMutation.mutate({ name, item_ids: selectedItems })}
          onClose={() => setGroupBatchModal(false)}
          t={t}
        />
      )}

      {/* Ungroup batch confirm */}
      {ungroupBatchId !== null && (
        <ConfirmModal
          title={t('queue.batch.ungroupConfirmTitle')}
          message={t('queue.batch.ungroupConfirmMessage')}
          confirmText={t('queue.batch.ungroup')}
          variant="warning"
          onConfirm={() => ungroupBatchMutation.mutate(ungroupBatchId)}
          onCancel={() => setUngroupBatchId(null)}
        />
      )}
    </div>
    </QueueDuplicateContext.Provider>
  );
}

interface GroupBatchModalProps {
  itemCount: number;
  defaultName: string;
  isSaving: boolean;
  onSave: (name: string) => void;
  onClose: () => void;
  t: (key: string, options?: Record<string, unknown>) => string;
}

function GroupBatchModal({ itemCount, defaultName, isSaving, onSave, onClose, t }: GroupBatchModalProps) {
  const [name, setName] = useState(defaultName);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div className="bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl p-6 w-full max-w-md">
        <h3 className="text-lg font-semibold text-white mb-2 flex items-center gap-2">
          <Package className="w-5 h-5 text-cyan-700 dark:text-cyan-300" />
          {t('queue.batch.groupAsBatch')}
        </h3>
        <p className="text-sm text-bambu-gray mb-4">
          {t('queue.batch.groupAsBatchDescription', { count: itemCount })}
        </p>
        <label className="block text-sm font-medium text-white mb-2">
          {t('queue.batch.nameLabel')}
        </label>
        <input
          type="text"
          autoFocus
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={t('queue.batch.namePlaceholder')}
          maxLength={120}
          className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none mb-5"
        />
        <div className="flex justify-end gap-2">
          <Button variant="ghost" size="sm" onClick={onClose} disabled={isSaving}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={() => {
              const trimmed = name.trim();
              if (trimmed) onSave(trimmed);
            }}
            disabled={isSaving || !name.trim()}
          >
            {isSaving ? t('common.saving') : t('queue.batch.create')}
          </Button>
        </div>
      </div>
    </div>
  );
}
