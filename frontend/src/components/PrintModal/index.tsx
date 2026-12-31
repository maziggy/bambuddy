import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { isSlicedLibraryFile } from '../../utils/libraryFiles';
import { AlertCircle, AlertTriangle, Eraser, Layers, Loader2, Pencil, Printer, Spool, ThumbsUp, X } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { ApprovedColor, CostCenterSummary, PrintQueueItemCreate, PrintQueueItemUpdate, QueueFilamentOverride, SlotMaterial, UiSettings } from '../../api/client';
import { api, ApiError } from '../../api/client';
import { useAuth } from '../../contexts/AuthContext';
import { Card, CardContent } from '../Card';
import { Button } from '../Button';
import { ConfirmModal } from '../ConfirmModal';
import { useToast } from '../../contexts/ToastContext';
import {
  buildAmsMapping,
  buildFilamentComparison,
  buildLoadedFilaments,
  externalSpoolStatus,
  useFilamentMapping,
} from '../../hooks/useFilamentMapping';
import { useMultiPrinterFilamentMapping, type PerPrinterConfig } from '../../hooks/useMultiPrinterFilamentMapping';
import { useFilamentPolicies } from '../../hooks/useFilamentPolicies';
import { blockedFilamentNames, judgedFilaments } from '../../utils/filamentScope';
import { acceptedColors, fitsAccepted } from '../../utils/approvedColors';
import { getColorName } from '../../utils/colors';
import { productLineOf, useFilamentNameByIdx } from './useFilamentLabels';
import { isGcodeCompatible, isPrinterCurrentlyDispatchable } from '../../utils/printer';
import { getCurrencySymbol } from '../../utils/currency';
import { getBedTypeInfo } from '../../utils/bedType';
import { toDateTimeLocalValue, parseUTCDate } from '../../utils/date';
import { isPlaceholderDate, effectivePreferLowest, filamentTypesCompatible } from '../../utils/amsHelpers';
import { resolveSlicerAmsMapping } from './archiveAmsMapping';
import { FilamentMapping } from './FilamentMapping';
import { FilamentOverride, type FilamentOverrideEntry } from './FilamentOverride';
import { findStoredMatch } from './inventoryMatch';
import { PlateSelector } from './PlateSelector';
import { PrinterSelector } from './PrinterSelector';
import { PrintOptionsPanel } from './PrintOptions';
import { ScheduleOptionsPanel } from './ScheduleOptions';
import { VariantCandidates, type VariantCandidate } from './VariantCandidates';
import { sharedPlates } from './alternativesPlates';
import { MultiFileModeToggle } from './MultiFileModeToggle';
import {
  commonModel,
  defaultMultiFileMode,
  duplicateModel,
  filesIncompatibleWith,
  filesNotSlicedFor,
  type MultiFileMode,
} from './multiFile';
import { fileHasQueuedPair, queueSeparateJobs, runAsapTail } from './separateJobs';
import { CostCenterSelect } from './CostCenterSelect';
import type {
  AssignmentMode,
  FilamentReqsData,
  PrintModalProps,
  PrintOptions,
  ScheduleOptions,
  ScheduleType,
} from './types';
import { DEFAULT_PRINT_OPTIONS, DEFAULT_SCHEDULE_OPTIONS } from './types';
import { NumberInput } from '../NumberInput';
import { hasGcodeSnippets, useUiSettings } from '../../hooks/useUiSettings';
import { supportsNozzleOffsetCali } from '../../utils/printerModel';
import { feedsSlicedHotend, namesSlicedHotend } from '../../utils/rackHotend';

/** Same filament: type ignoring case, colour as RRGGBB ignoring `#`, case and alpha. */
function isSameFilament(a: { type: string; color: string }, b: { type: string; color: string }): boolean {
  const hex = (c: string) => (c || '').replace('#', '').toLowerCase().slice(0, 6);
  return (a.type || '').toUpperCase() === (b.type || '').toUpperCase() && hex(a.color) === hex(b.color);
}

/**
 * The variant id a slot's override is sent with. An inventory pick carries its own.
 * The dialog keeps any other override as type + colour only, so an entry that comes
 * back unchanged gets the variant id the item already carried re-attached. A
 * virtual printer writes force-colour entries with the 3MF's tray_info_idx to
 * tell Basic, Matte and Silk PLA apart (#2650); saving the item — which a
 * specific-printer edit now does for the overrides too (#3133) — must not
 * quietly drop that pin. A changed entry is a swap and has no idx to keep.
 */
function sentVariant(
  override: FilamentOverrideEntry | undefined,
  stored: QueueFilamentOverride | undefined,
  filament: { type: string; color: string },
): string | undefined {
  if (override?.tray_info_idx) return override.tray_info_idx;
  if (override?.fromInventory) return undefined;
  return stored?.tray_info_idx && isSameFilament(stored, filament) ? stored.tray_info_idx : undefined;
}

/**
 * The filament list as the tray matcher should see it: each overridden slot
 * asks for the override's type and colour, not the 3MF's (#3133). Mirrors the
 * scheduler's `_apply_filament_overrides` for a manual override — the 3MF's
 * `tray_info_idx` names the replaced spool's SKU, so it is dropped and matching
 * falls back to type + colour. An entry naming the slot's own filament is no
 * swap — a virtual printer's force-colour entries are exactly that — so the
 * slot keeps its idx and with it the PLA-variant pin (#2650). Slots with no
 * override pass through unchanged. When a slot has further approved colours, the
 * forced slots also carry the colours they accept, as sent with the job (#3721).
 */
function withFilamentOverrides(
  reqs: FilamentReqsData | undefined,
  overrides: Record<number, FilamentOverrideEntry>,
  sent: QueueFilamentOverride[],
): FilamentReqsData | undefined {
  const isSwap = (f: FilamentReqsData['filaments'][number]) => {
    const override = overrides[f.slot_id];
    return !!override && !isSameFilament(override, f);
  };
  const forced = new Map(sent.filter((o) => o.force_color_match).map((o) => [o.slot_id, acceptedColors(o)]));
  const hasChoice = [...forced.values()].some((colors) => colors.length > 1);
  if (!reqs?.filaments || !(hasChoice || reqs.filaments.some(isSwap))) return reqs;
  return {
    ...reqs,
    filaments: reqs.filaments.map((f) => {
      const filament = isSwap(f)
        ? { ...f, type: overrides[f.slot_id].type, color: overrides[f.slot_id].color, tray_info_idx: '' }
        : f;
      const accepted = hasChoice ? forced.get(f.slot_id) : undefined;
      return accepted ? { ...filament, accepted } : filament;
    }),
  };
}

/**
 * Unified PrintModal component that handles queue item creation and editing.
 * - 'create': Create a print queue item from an archive or library file
 * - 'edit-queue-item': Edit existing queue item
 *
 * Both archiveId and libraryFileId are supported. Library files are archived at
 * print start time by the scheduler, not when queued.
 */
export function PrintModal({
  mode,
  archiveId,
  libraryFileId,
  archiveName,
  queueItem,
  initialSelectedPrinterIds,
  preselectPlateId,
  onClose,
  onSuccess,
  projectId,
  cleanupLibraryAfterDispatch,
  variantFiles,
  separateJobsAllowed,
  resumeSeparateJobs,
  onSeparateJobsProgress,
}: PrintModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission, hasAnyPermission, canModify, user } = useAuth();
  const filamentPolicies = useFilamentPolicies();
  // Their jobs wait for someone to start them (#1620); the server enforces it,
  // this keeps the request and the dialog honest about it.
  const needsReview = !hasAnyPermission('queue:start_unreviewed', 'queue:update_all');

  // Determine if we're printing a library file
  const isLibraryFile = !!libraryFileId && !archiveId;
  const isEditing = mode === 'edit-queue-item';

  // The rest of a separate-jobs run closed after a refusal (#3471 review).
  const resumed = mode === 'create' && !!separateJobsAllowed && !!resumeSeparateJobs && (variantFiles?.length ?? 0) > 0;
  // What that run was submitted with: the reopened dialog starts from it, so
  // a quick Print finishes the run the way it began (#3471 review).
  const resumedSettings = resumed ? resumeSeparateJobs!.settings : undefined;
  // Several sliced files at once. One file is not a choice, so a single-entry
  // list behaves exactly like an ordinary print, unless it is the last file of
  // a resumed run: one printer may already have it, and only the separate-jobs
  // path knows to skip that pair.
  const isMultiFile = mode === 'create' && ((variantFiles?.length ?? 0) > 1 || resumed);
  // What those files become (#3462): one job with a candidate per file (#671),
  // or one queue item per file. Only a selection made in the File Manager may
  // be split into separate jobs; a version group is the same job sliced for
  // different printers, so without `separateJobsAllowed` it stays alternatives
  // and the dialog behaves exactly as before.
  const [multiFileMode, setMultiFileMode] = useState<MultiFileMode>(() =>
    resumed ? 'separate' : separateJobsAllowed && isMultiFile ? defaultMultiFileMode(variantFiles!) : 'alternatives',
  );
  // Cross-model alternatives (#671).
  const isCrossModel = isMultiFile && multiFileMode === 'alternatives';
  const isSeparateJobs = isMultiFile && multiFileMode === 'separate';
  // Set once separate jobs were partly queued and the rest is still listed,
  // or once plates of an alternatives job were (#3812).
  // The rest is the remainder of those jobs, so the mode is no longer offered:
  // as alternatives it could be a job of one candidate, or one whose filament
  // panel describes a file that has already been queued and left the list.
  const [partlyQueued, setPartlyQueued] = useState(resumed);
  // File and printer pairs earlier submits of a partly queued run got into the
  // queue. The next submit skips them, so a file one printer took and another
  // refused is not queued on the first printer again.
  const [queuedPairs, setQueuedPairs] = useState<ReadonlySet<string>>(
    () => new Set(resumed ? resumeSeparateJobs!.queuedPairs : []),
  );
  // ASAP positions the run has taken so far. The backend moves everything at
  // or below an inserted position down, so a second submit that restarted at 1
  // would put the rest ahead of what is already queued.
  const [asapPositionsTaken, setAsapPositionsTaken] = useState(resumed ? resumeSeparateJobs!.asapInserted : 0);
  // The run's own queue items and batches, to find where its ASAP items end
  // in the queue as it is at the next submit.
  const [runItemIds, setRunItemIds] = useState<number[]>(() => (resumed ? resumeSeparateJobs!.queuedItemIds ?? [] : []));
  const [runBatchIds, setRunBatchIds] = useState<number[]>(() => (resumed ? resumeSeparateJobs!.queuedBatchIds ?? [] : []));
  const showModeToggle = isMultiFile && !!separateJobsAllowed && !partlyQueued;
  // Editing an already-queued cross-model item. The candidates are shown so the
  // dialog doesn't misrepresent the job as a plain "Any H2D" — which is what it
  // did before, offering a printer picker whose Save would have left a row with
  // both variants and a printer_id. They are not editable here: changing the
  // set after queueing needs a variant-level API that doesn't exist, and the
  // backend refuses the printer/model change either way.
  const editingVariants: VariantCandidate[] =
    mode === 'edit-queue-item' && (queueItem?.variants?.length ?? 0) > 1
      ? queueItem!.variants!.map((v) => ({
          id: v.library_file_id,
          filename: v.filename,
          sliced_for_model: v.target_model,
          clears_plate: v.clears_plate,
          external_spool_only: v.external_spool_only,
          plate_id: v.plate_id,
          filament_overrides: v.filament_overrides,
        }))
      : [];
  const hasEditingVariants = editingVariants.length > 0;
  const [candidates, setCandidates] = useState<VariantCandidate[]>(variantFiles ?? []);
  // file id -> clears_plate the user toggled on that alternative (#3576).
  const [candidateClearsPlate, setCandidateClearsPlate] = useState<Record<number, boolean>>({});
  // Likewise for "External spool only" (#4128).
  const [candidateExternalSpool, setCandidateExternalSpool] = useState<Record<number, boolean>>({});
  const [candidatePlates, setCandidatePlates] = useState<Record<number, number | null>>(
    () => resumedSettings?.plateByFile ?? {},
  );
  // Whether every listed file's plates are known and chosen (#3471 review).
  // Before that a quick Print would send plate_id null: the whole file's time
  // and cost, and plate 1 printing.
  const [candidatePlatesReady, setCandidatePlatesReady] = useState(false);
  // What the plate grid of an alternatives job has queued so far (#3812):
  // plate -> runs. A refusal leaves the dialog open with the rest; these
  // plates leave the grid and are never sent again.
  const [altQueuedRuns, setAltQueuedRuns] = useState<Record<number, number>>({});
  // The run's batch and its own queue items, for a second Print after a
  // refusal: the rest joins the same batch, and ASAP jobs go in behind the
  // ones already queued.
  const altRun = useRef<{ batchId: number | null; itemIds: number[]; batchIds: number[] }>({
    batchId: null,
    itemIds: [],
    batchIds: [],
  });

  type FilamentWarningItem = {
    printerId: number;
    printerName: string;
    slotLabel: string;
    requiredGrams: number;
    remainingGrams: number;
    /** True when AMS Filament Backup pooled more than one spool for this slot;
     *  `requiredGrams` / `remainingGrams` are then the pooled totals. */
    pooled?: boolean;
  };

  // Multiple printer selection (used for all modes now)
  const [selectedPrinters, setSelectedPrinters] = useState<number[]>(() => {
    // Initialize with the queue item's printer if editing
    if (mode === 'edit-queue-item' && queueItem?.printer_id) {
      return [queueItem.printer_id];
    }
    if (initialSelectedPrinterIds?.length) {
      return initialSelectedPrinterIds;
    }
    if (resumedSettings) return resumedSettings.printerIds;
    return [];
  });

  // Multi-select plates: create mode users can pick a subset of plates
  const [selectedPlates, setSelectedPlates] = useState<Set<number>>(() => {
    if (mode === 'edit-queue-item' && queueItem?.plate_id != null) {
      return new Set([queueItem.plate_id]);
    }
    // Several files choose their plates in the candidate list, in either mode.
    if (mode === 'create' && !isMultiFile && preselectPlateId != null) {
      return new Set([preselectPlateId]);
    }
    return new Set();
  });

  // Derived single-plate value for filament queries and single-select contexts
  const selectedPlate = selectedPlates.size === 1 ? [...selectedPlates][0] : null;

  // Quantity — number of copies (creates a batch if > 1)
  const [quantity, setQuantity] = useState(() => resumedSettings?.quantity ?? 1);

  // Per-plate quantities for multi-plate files (#342). Keyed by plate index;
  // a plate with no entry means one run. Only used in create mode on a
  // multi-plate file, where it replaces the single global Quantity field.
  const [plateQuantities, setPlateQuantities] = useState<Record<number, number>>({});

  const [printOptions, setPrintOptions] = useState<PrintOptions>(() => {
    if (mode === 'edit-queue-item' && queueItem) {
      return {
        bed_levelling: queueItem.bed_levelling ?? DEFAULT_PRINT_OPTIONS.bed_levelling,
        flow_cali: queueItem.flow_cali ?? DEFAULT_PRINT_OPTIONS.flow_cali,
        vibration_cali: queueItem.vibration_cali ?? DEFAULT_PRINT_OPTIONS.vibration_cali,
        layer_inspect: queueItem.layer_inspect ?? DEFAULT_PRINT_OPTIONS.layer_inspect,
        timelapse: queueItem.timelapse ?? DEFAULT_PRINT_OPTIONS.timelapse,
        nozzle_offset_cali: queueItem.nozzle_offset_cali ?? DEFAULT_PRINT_OPTIONS.nozzle_offset_cali,
        confirm_outcome: queueItem.confirm_outcome ?? DEFAULT_PRINT_OPTIONS.confirm_outcome,
        clears_plate: queueItem.clears_plate ?? DEFAULT_PRINT_OPTIONS.clears_plate,
        external_spool_only: queueItem.external_spool_only ?? DEFAULT_PRINT_OPTIONS.external_spool_only,
        preheat_override: queueItem.preheat_override ?? DEFAULT_PRINT_OPTIONS.preheat_override,
        preheat_chamber_target_override: queueItem.preheat_chamber_target_override ?? DEFAULT_PRINT_OPTIONS.preheat_chamber_target_override,
      };
    }
    return resumedSettings?.printOptions ?? DEFAULT_PRINT_OPTIONS;
  });

  const [scheduleOptions, setScheduleOptions] = useState<ScheduleOptions>(() => {
    if (mode === 'edit-queue-item' && queueItem) {
      let scheduleType: ScheduleType = 'queue';
      if (queueItem.scheduled_time && !isPlaceholderDate(queueItem.scheduled_time)) {
        scheduleType = 'scheduled';
      }

      let scheduledTime = '';
      if (queueItem.scheduled_time && !isPlaceholderDate(queueItem.scheduled_time)) {
        const date = parseUTCDate(queueItem.scheduled_time) ?? new Date();
        // Use toDateTimeLocalValue to convert UTC to local time for datetime-local input
        scheduledTime = toDateTimeLocalValue(date);
      }

      return {
        scheduleType,
        scheduledTime,
        requireManualStart: queueItem.manual_start,
        requirePreviousSuccess: queueItem.require_previous_success,
        autoOffAfter: queueItem.auto_off_after,
        gcodeInjection: queueItem.gcode_injection ?? false,
        label: queueItem.label ?? '',
        staggerEnabled: false,
        staggerGroupSize: DEFAULT_SCHEDULE_OPTIONS.staggerGroupSize,
        staggerIntervalMinutes: DEFAULT_SCHEDULE_OPTIONS.staggerIntervalMinutes,
      };
    }
    return resumedSettings?.scheduleOptions ?? DEFAULT_SCHEDULE_OPTIONS;
  });

  // Manual slot overrides: slot_id (1-indexed) -> globalTrayId (default mapping for single printer or all printers)
  const [manualMappings, setManualMappings] = useState<Record<number, number>>(() => {
    if (mode === 'edit-queue-item' && queueItem?.ams_mapping && Array.isArray(queueItem.ams_mapping)) {
      const mappings: Record<number, number> = {};
      queueItem.ams_mapping.forEach((globalTrayId, idx) => {
        if (globalTrayId !== -1) {
          mappings[idx + 1] = globalTrayId;
        }
      });
      return mappings;
    }
    return {};
  });

  // The printer `manualMappings` were resolved against (#2799). Its entries are
  // global tray IDs, which mean nothing on any other machine, so they follow
  // this one printer instead of every selected one. Seeded when editing an
  // existing item, whose stored mapping belongs to the printer it is queued on.
  const [sharedMappingPrinterId, setSharedMappingPrinterId] = useState<number | null>(() =>
    mode === 'edit-queue-item' ? queueItem?.printer_id ?? null : null,
  );

  // Per-printer override configs (for multi-printer selection)
  const [perPrinterConfigs, setPerPrinterConfigs] = useState<Record<number, PerPrinterConfig>>({});

  // Assignment mode: 'printer' (specific) or 'model' (any of model)
  const [assignmentMode, setAssignmentMode] = useState<AssignmentMode>(() => {
    // Cross-model alternatives are model-based by definition — naming one
    // printer would defeat the point of offering the other file.
    if (isCrossModel) {
      return 'model';
    }
    // Initialize from queue item if editing with target_model
    if (mode === 'edit-queue-item' && queueItem?.target_model) {
      return 'model';
    }
    return resumedSettings?.assignmentMode ?? 'printer';
  });

  // Target model for model-based assignment
  const [targetModel, setTargetModel] = useState<string | null>(() => {
    if (mode === 'edit-queue-item' && queueItem?.target_model) {
      return queueItem.target_model;
    }
    return resumedSettings?.targetModel ?? null;
  });

  // More models the job may also run on, from the target's G-code family (#2590)
  const [extraModels, setExtraModels] = useState<string[]>(() => {
    if (mode === 'edit-queue-item' && queueItem?.target_model) {
      return queueItem.extra_target_models ?? [];
    }
    return resumedSettings?.extraModels ?? [];
  });

  // Target location for model-based assignment (optional filter)
  const [targetLocation, setTargetLocation] = useState<string | null>(() => {
    if (mode === 'edit-queue-item' && queueItem?.target_location) {
      return queueItem.target_location;
    }
    return resumedSettings?.targetLocation ?? null;
  });

  const [selectedCostCenterId, setSelectedCostCenterId] = useState<number | null>(() =>
    mode === 'edit-queue-item' ? queueItem?.cost_center_id ?? null : resumedSettings?.costCenterId ?? null
  );
  const [estimatedCost, setEstimatedCost] = useState<number | null>(queueItem?.estimated_cost ?? null);
  const [estimatedCostsByPlate, setEstimatedCostsByPlate] = useState<Record<number, number | null>>({});

  // Filament overrides for model-based assignment: slot_id -> {type, color}
  const [filamentOverrides, setFilamentOverrides] = useState<Record<number, FilamentOverrideEntry>>(() => {
    if (mode === 'edit-queue-item' && queueItem?.filament_overrides) {
      const overrides: Record<number, FilamentOverrideEntry> = {};
      for (const o of queueItem.filament_overrides) {
        // The variant id and the colour name are kept so an inventory pick survives an edit (#3590).
        overrides[o.slot_id] = {
          type: o.type,
          color: o.color,
          ...(o.tray_info_idx ? { tray_info_idx: o.tray_info_idx } : {}),
          ...(o.color_name ? { colorName: o.color_name } : {}),
        };
      }
      return overrides;
    }
    return {};
  });

  // Per-slot force color match flags. Default is false (opt-in).
  const [forceColorMatch, setForceColorMatch] = useState<Record<number, boolean>>(() => {
    if (mode === 'edit-queue-item' && queueItem?.filament_overrides) {
      const flags: Record<number, boolean> = {};
      for (const o of queueItem.filament_overrides) {
        flags[o.slot_id] = o.force_color_match === true;
      }
      return flags;
    }
    return {};
  });

  // Further colours a forced slot accepts, in order of preference (#3721). Kept apart
  // from the overrides: a slot forced on its sliced colour has no entry there.
  const [approvedColors, setApprovedColors] = useState<Record<number, ApprovedColor[]>>(() => {
    const stored = mode === 'edit-queue-item' ? queueItem?.filament_overrides ?? [] : [];
    return Object.fromEntries(stored.flatMap((o) => (o.alt_colors?.length ? [[o.slot_id, o.alt_colors]] : [])));
  });

  // Slots whose force-colour tick was set by an inventory pick, not by the user (#3590).
  const autoForcedSlots = useRef<Set<number>>(new Set());
  const handleForceColorMatchChange = (slotId: number, value: boolean, auto?: boolean) => {
    // A manual change takes the slot over; an automatic one is remembered.
    if (auto) autoForcedSlots.current.add(slotId);
    else autoForcedSlots.current.delete(slotId);
    setForceColorMatch((prev) => ({ ...prev, [slotId]: value }));
  };
  const handleApprovedColorsChange = (slotId: number, colors: ApprovedColor[]) => {
    // The list needs the tick, so the tick is the user's own from here on.
    autoForcedSlots.current.delete(slotId);
    setApprovedColors((prev) => ({ ...prev, [slotId]: colors }));
  };
  // Reset / switch to a loaded row: untick again, unless the user touched the box since.
  const releaseAutoForceColor = (slotId: number) => {
    if (!autoForcedSlots.current.delete(slotId)) return;
    setForceColorMatch((prev) => ({ ...prev, [slotId]: false }));
  };

  // Track initial values for clearing mappings on change (edit mode only)
  const [initialPrinterIds] = useState(() => (mode === 'edit-queue-item' && queueItem?.printer_id ? [queueItem.printer_id] : []));
  const [initialPlateId] = useState(() => (mode === 'edit-queue-item' && queueItem ? queueItem.plate_id : null));

  // Submission state for multi-printer
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitProgress, setSubmitProgress] = useState({ current: 0, total: 0 });

  const [filamentWarningItems, setFilamentWarningItems] = useState<FilamentWarningItem[] | null>(null);

  // Track which printers have had the "Expand custom mapping by default" setting applied
  // This ensures the setting only affects initial state, not preventing unchecking
  const [initialExpandApplied, setInitialExpandApplied] = useState<Set<number>>(new Set());

  // Printer counts and effective printer for filament mapping
  const effectivePrinterCount = selectedPrinters.length;
  // For filament mapping, use first selected printer (mapping applies to all)
  const effectivePrinterId = selectedPrinters.length > 0 ? selectedPrinters[0] : null;

  // Queries
  const { data: settings } = useUiSettings();

  // Sync print option defaults from settings once available
  const printDefaultsApplied = useRef(false);
  useEffect(() => {
    // A resumed run keeps the options it was submitted with.
    if (!settings || printDefaultsApplied.current || mode === 'edit-queue-item' || resumedSettings) return;
    printDefaultsApplied.current = true;
    setPrintOptions((prev) => ({
      bed_levelling: settings.default_bed_levelling ?? DEFAULT_PRINT_OPTIONS.bed_levelling,
      flow_cali: settings.default_flow_cali ?? DEFAULT_PRINT_OPTIONS.flow_cali,
      vibration_cali: settings.default_vibration_cali ?? DEFAULT_PRINT_OPTIONS.vibration_cali,
      layer_inspect: settings.default_layer_inspect ?? DEFAULT_PRINT_OPTIONS.layer_inspect,
      timelapse: settings.default_timelapse ?? DEFAULT_PRINT_OPTIONS.timelapse,
      nozzle_offset_cali: settings.default_nozzle_offset_cali ?? DEFAULT_PRINT_OPTIONS.nozzle_offset_cali,
      confirm_outcome: settings.default_confirm_outcome ?? DEFAULT_PRINT_OPTIONS.confirm_outcome,
      // Not a settings default: seeded from the file or archive below (#3576).
      clears_plate: prev.clears_plate,
      external_spool_only: prev.external_spool_only, // likewise (#4128)
      preheat_override: DEFAULT_PRINT_OPTIONS.preheat_override,
      preheat_chamber_target_override: DEFAULT_PRINT_OPTIONS.preheat_chamber_target_override,
    }));
  }, [settings, mode, resumedSettings]);

  // Sync stagger defaults from settings once available
  const staggerDefaultsApplied = useRef(false);
  useEffect(() => {
    if (!settings || staggerDefaultsApplied.current || mode === 'edit-queue-item' || resumedSettings) return;
    staggerDefaultsApplied.current = true;
    setScheduleOptions((prev) => ({
      ...prev,
      staggerGroupSize: settings.stagger_group_size ?? prev.staggerGroupSize,
      staggerIntervalMinutes: settings.stagger_interval_minutes ?? prev.staggerIntervalMinutes,
    }));
  }, [settings, mode, resumedSettings]);

  const currencySymbol = getCurrencySymbol(settings?.currency || 'USD');
  const defaultCostPerKg = settings?.default_filament_cost ?? 0;
  const billingEnabled = settings?.billing_enabled === true;

  const { data: printers, isLoading: loadingPrinters } = useQuery({
    queryKey: ['printers'],
    queryFn: api.getPrinters,
  });

  // An admin may bill any active center (as the server allows), so editing a
  // job offers them all (#4026). Adding a print keeps their own list: its
  // default is the private center, and the full list holds everyone's.
  const listsAllCostCenters = mode === 'edit-queue-item' && user?.is_admin === true;
  const { data: myCostCenters, isLoading: loadingCostCenters } = useQuery({
    queryKey: listsAllCostCenters ? ['finance', 'cost-centers', 'active'] : ['finance', 'cost-centers', 'mine'],
    queryFn: listsAllCostCenters ? () => api.listCostCenters() : api.getMyCostCenters,
    enabled: !!user && billingEnabled,
  });

  const printableCostCenters = useMemo(
    () => (myCostCenters || []).filter((center: CostCenterSummary) => center.can_print && center.is_active),
    [myCostCenters],
  );
  const selectedCostCenter = useMemo(
    () => printableCostCenters.find((center) => center.id === selectedCostCenterId) ?? null,
    [printableCostCenters, selectedCostCenterId],
  );
  // Editing keeps the job on its cost center until the user picks another
  // (#4026), also one the editor may not bill themselves: it stays an
  // option, by the name the queue item carries.
  const itemCostCenterId = mode === 'edit-queue-item' ? queueItem?.cost_center_id ?? null : null;
  const keepsItemCostCenter = itemCostCenterId != null && selectedCostCenterId === itemCostCenterId;
  const itemCostCenterOption = useMemo(
    () =>
      itemCostCenterId != null && !printableCostCenters.some((center) => center.id === itemCostCenterId)
        ? { id: itemCostCenterId, name: queueItem?.cost_center_name ?? `#${itemCostCenterId}` }
        : null,
    [itemCostCenterId, printableCostCenters, queueItem?.cost_center_name],
  );
  // A second printer makes a new job next to the edited one, and the server
  // refuses that on a center the editor may not bill: only the edited job
  // stays there.
  const addsJobsOnItemCostCenter =
    billingEnabled
    && !loadingCostCenters
    && keepsItemCostCenter
    && itemCostCenterOption != null
    && assignmentMode === 'printer'
    && selectedPrinters.length > 1;
  // Sent on an edit only when changed: the server checks the editor's right
  // to the center only then.
  const editCostCenterId =
    billingEnabled && selectedCostCenterId !== (queueItem?.cost_center_id ?? null) ? selectedCostCenterId : undefined;

  useEffect(() => {
    if (keepsItemCostCenter) return;
    if (printableCostCenters.length === 0) return;
    if (selectedCostCenterId != null && printableCostCenters.some((center) => center.id === selectedCostCenterId)) {
      return;
    }
    if (listsAllCostCenters) {
      // The admin's full list holds everyone's private centers: only their own
      // is a default. Without one they choose, so nobody else is billed unasked.
      const own = printableCostCenters.find((center) => center.is_private && center.owner_user_id === user?.id);
      setSelectedCostCenterId(own?.id ?? null);
      return;
    }
    const preferredPrivate = printableCostCenters.find((center) => center.is_private);
    setSelectedCostCenterId(preferredPrivate?.id ?? printableCostCenters[0].id);
  }, [keepsItemCostCenter, listsAllCostCenters, printableCostCenters, selectedCostCenterId, user?.id]);

  // Fetch per-printer Map<globalTrayId, gramsRemaining> via the dedicated
  // backend endpoint (#1766). Server-side mirrors `_build_inventory_remain_overrides`
  // so internal and Spoolman modes both work uniformly, VT/external slots are
  // excluded, and negative grams are clamped — single source of truth between
  // the client-side preview and dispatch-time picks.
  const inventoryRemainQueries = useQueries({
    queries: selectedPrinters.map((printerId) => ({
      queryKey: ['printer-inventory-remain', printerId],
      queryFn: () => api.getInventoryRemain(printerId),
      staleTime: 30 * 1000,
      // Same key, same reason as FilamentMapping's copy — see the note there.
      // Concurrent mounts dedupe, so opening the dialog costs one fetch per
      // printer however many plate panels are on screen.
      refetchOnMount: 'always',
      enabled: selectedPrinters.length > 0,
    })),
  });
  const inventoryByTrayIdPerPrinter = useMemo(() => {
    const result = new Map<number, Map<number, number>>();
    selectedPrinters.forEach((printerId, idx) => {
      const data = inventoryRemainQueries[idx]?.data?.inventory_remain_g;
      if (!data) return;
      const printerMap = new Map<number, number>();
      Object.entries(data).forEach(([key, grams]) => {
        const gtid = Number(key);
        if (!Number.isNaN(gtid)) printerMap.set(gtid, grams);
      });
      result.set(printerId, printerMap);
    });
    return result;
  }, [selectedPrinters, inventoryRemainQueries]);

  // Same endpoint, the other half of its payload: every inventory-bound slot on
  // the printer with the backend's material identity and extruder side. The
  // pre-flight filament check groups on these instead of resolving spools
  // itself, which is what makes it agree with the dispatcher and work in
  // Spoolman mode (where the modal has no assignment rows of its own).
  const slotMaterialsPerPrinter = useMemo(() => {
    const result = new Map<number, Map<number, SlotMaterial>>();
    selectedPrinters.forEach((printerId, idx) => {
      const slots = inventoryRemainQueries[idx]?.data?.slot_materials;
      if (!slots) return;
      const printerMap = new Map<number, SlotMaterial>();
      slots.forEach((slot) => printerMap.set(slot.global_tray_id, slot));
      result.set(printerId, printerMap);
    });
    return result;
  }, [selectedPrinters, inventoryRemainQueries]);

  // Fetch archive details to get sliced_for_model
  const { data: archiveDetails, isError: archiveDetailsFailed, isFetchedAfterMount: archiveDetailsFresh } = useQuery({
    queryKey: ['archive', archiveId],
    queryFn: () => api.getArchive(archiveId!),
    enabled: !!archiveId && !isLibraryFile,
    // Always refetch on mount: the "clears plate" seed needs fresh data, and the
    // app-wide staleTime would otherwise serve a cached copy without a fetch.
    refetchOnMount: 'always',
  });

  // Fetch library file details to get sliced_for_model
  const { data: libraryFileDetails, isError: libraryFileDetailsFailed, isFetchedAfterMount: libraryDetailsFresh } = useQuery({
    queryKey: ['library-file', libraryFileId],
    queryFn: () => api.getLibraryFile(libraryFileId!),
    enabled: isLibraryFile && !!libraryFileId,
    refetchOnMount: 'always',
  });

  // "Remove from File Manager once it has started printing" (#3880): opt-in, off by default, for a single sliced
  // library file. Uses the queue's cleanup_library_after_dispatch (the archive keeps a copy). Hidden where it would
  // do nothing or isn't the user's call: a user who may not delete this file (same check as the File Manager's
  // Delete), external files (the scheduler never deletes those), multi-file / variant jobs, and the Direct-Print
  // flow, which already sets cleanup itself when the user may delete the file.
  const [removeAfterStart, setRemoveAfterStart] = useState(false);
  const offerLibraryCleanup =
    mode === 'create' &&
    isLibraryFile &&
    !isMultiFile &&
    !cleanupLibraryAfterDispatch &&
    !!libraryFileDetails &&
    !libraryFileDetails.is_external &&
    isSlicedLibraryFile(libraryFileDetails) &&
    canModify('library', 'delete', libraryFileDetails.created_by_id);
  // Unchanged when the box isn't ticked: the prop's own value (usually undefined, so the field is omitted).
  const cleanupAfterDispatch = offerLibraryCleanup && removeAfterStart ? true : cleanupLibraryAfterDispatch;

  // "Clears plate automatically" is decided once it was seeded from the single
  // file / archive / queue item it applies to, or the user touched the pill.
  // Until then the create payloads omit it, so the backend falls back to each
  // file's own flag: a value copied from one file must never reach another (#3576).
  const [clearsPlateDecided, setClearsPlateDecided] = useState(mode === 'edit-queue-item');
  useEffect(() => {
    if (clearsPlateDecided || isMultiFile || mode === 'edit-queue-item' || resumedSettings) return;
    const details = isLibraryFile ? libraryFileDetails : archiveDetails;
    const fresh = isLibraryFile ? libraryDetailsFresh : archiveDetailsFresh;
    // Only fresh data: a stale cached value must not latch.
    if (!details || !fresh) return;
    setClearsPlateDecided(true);
    if (details.clears_plate) {
      setPrintOptions((prev) => ({ ...prev, clears_plate: true }));
    }
  }, [clearsPlateDecided, isMultiFile, mode, resumedSettings, isLibraryFile, libraryFileDetails, archiveDetails, libraryDetailsFresh, archiveDetailsFresh]);
  // Sent explicitly only when decided; otherwise the backend decides per file.
  // Until decided, show what the backend will apply (the file's own flag).
  const clearsPlateShown =
    clearsPlateDecided || isMultiFile
      ? printOptions.clears_plate
      : ((isLibraryFile ? libraryFileDetails : archiveDetails)?.clears_plate ?? printOptions.clears_plate);
  const clearsPlatePayload = clearsPlateDecided && !isMultiFile ? printOptions.clears_plate : undefined;
  // Switching it on needs the permission that confirms a cleared plate. A job
  // whose file, archive or stored value already has it can be switched off
  // and back on (#3576).
  const canSetClearsPlate = hasPermission('printers:clear_plate');
  const clearsPlateInherited =
    mode === 'edit-queue-item'
      ? !!queueItem?.clears_plate
      : !!(isLibraryFile ? libraryFileDetails : archiveDetails)?.clears_plate;
  const clearsPlateLocked = !canSetClearsPlate && !clearsPlateInherited && !clearsPlateShown;

  // "External spool only" (#4128) is seeded, shown and sent by the same rules.
  // It takes no permission, and the filament panels below match by it.
  const [externalSpoolDecided, setExternalSpoolDecided] = useState(mode === 'edit-queue-item');
  useEffect(() => {
    if (externalSpoolDecided || isMultiFile || mode === 'edit-queue-item' || resumedSettings) return;
    const details = isLibraryFile ? libraryFileDetails : archiveDetails;
    if (!details || !(isLibraryFile ? libraryDetailsFresh : archiveDetailsFresh)) return;
    setExternalSpoolDecided(true);
    if (details.external_spool_only) {
      setPrintOptions((prev) => ({ ...prev, external_spool_only: true }));
    }
  }, [externalSpoolDecided, isMultiFile, mode, resumedSettings, isLibraryFile, libraryFileDetails, archiveDetails, libraryDetailsFresh, archiveDetailsFresh]);
  const externalSpoolShown =
    externalSpoolDecided || isMultiFile
      ? printOptions.external_spool_only
      : ((isLibraryFile ? libraryFileDetails : archiveDetails)?.external_spool_only ?? printOptions.external_spool_only);
  const externalSpoolPayload = externalSpoolDecided && !isMultiFile ? printOptions.external_spool_only : undefined;

  // Get sliced_for_model from archive or library file
  const slicedForModel = archiveDetails?.sliced_for_model || libraryFileDetails?.sliced_for_model || null;
  // Until the file's details are in, the model it was sliced for is unknown.
  const sourceDetailsPending =
    (!!archiveId && !isLibraryFile && !archiveDetails && !archiveDetailsFailed) ||
    (isLibraryFile && !libraryFileDetails && !libraryFileDetailsFailed);
  // The model the printer picker filters on, pre-selects and offers as "Any X".
  // Separate jobs print every listed file, not just the first one the dialog
  // was opened with (which may already be queued and gone from the list after
  // a refusal), so they offer the model all of them share, or none.
  const selectorModel = isSeparateJobs ? commonModel(candidates) : slicedForModel;
  // The model gate (#2578) per file: each separate job runs its own file, and
  // the backend refuses each one sliced for an incompatible model. A file that
  // names no model passes, as a single file does.
  const separateJobsIncompatible = useMemo(
    () => (isSeparateJobs && assignmentMode === 'model' ? filesIncompatibleWith(candidates, targetModel) : []),
    [isSeparateJobs, assignmentMode, candidates, targetModel],
  );

  // Picked printers that can't run the file (#3843): refused like a model
  // target (#2578), since a printer runs whatever G-code it is sent. Separate
  // jobs name the files each printer can't run; one file, none.
  const printersIncompatible = useMemo(() => {
    if (assignmentMode !== 'printer') return [];
    return selectedPrinters.flatMap((id) => {
      const printer = printers?.find((p) => p.id === id);
      if (!printer?.model) return [];
      const files = isSeparateJobs
        ? filesIncompatibleWith(candidates, printer.model).map((f) => f.filename)
        : [];
      if (isSeparateJobs ? files.length === 0 : isGcodeCompatible(slicedForModel, printer.model)) return [];
      return [{ name: printer.name, model: printer.model, files }];
    });
  }, [assignmentMode, selectedPrinters, printers, isSeparateJobs, candidates, slicedForModel]);

  // Each mode starts from the assignment it is built on, as when the dialog
  // opens in it: the alternatives job is model-based with no printer chosen
  // (#671), separate jobs start at the printer picker. Nothing picked for one
  // mode rides along unseen into the other; the alternatives request always
  // carries target_location, and no control in that mode shows it.
  const handleMultiFileModeChange = (next: MultiFileMode) => {
    if (next === multiFileMode) return;
    // Not while the files are being queued: a refusal mid-run hides the
    // toggle, and the rest would then be queued in a mode nobody chose for it.
    // The toggle is disabled meanwhile; this keeps the mode in step with it.
    if (isSubmitting) return;
    // Two files for one model can't be alternatives; the toggle disables the
    // choice, and this keeps the mode from ever disagreeing with it.
    if (next === 'alternatives' && duplicateModel(candidates) != null) return;
    setMultiFileMode(next);
    setAssignmentMode(next === 'alternatives' ? 'model' : 'printer');
    setTargetModel(null);
    setTargetLocation(null);
    if (next === 'alternatives') setSelectedPrinters([]);
  };

  // The archive's own saved AMS-slot pick from the slicer (see the "Save AMS
  // mapping" virtual-printer setting) — undefined for library files or
  // archives that predate the feature / had it off at print time, and
  // deliberately undefined unless the selected printer is the one the mapping
  // was resolved against. See `resolveArchiveSlicerAmsMapping`.
  // While editing a virtual printer's queue job, the pick the job keeps (it
  // has no archive until it prints). See `resolveSlicerAmsMapping`.
  const editedQueueItem = isEditing ? queueItem : undefined;
  const archiveSlicerAmsMapping = useMemo(
    () =>
      resolveSlicerAmsMapping({
        queueItem: editedQueueItem,
        isLibraryFile,
        archiveExtraData: archiveDetails?.extra_data,
        printerId: effectivePrinterId,
      }),
    [editedQueueItem, isLibraryFile, archiveDetails?.extra_data, effectivePrinterId],
  );

  // Fetch plates for archives
  const { data: archivePlatesData, isError: archivePlatesError } = useQuery({
    queryKey: ['archive-plates', archiveId],
    queryFn: () => api.getArchivePlates(archiveId!),
    enabled: !!archiveId && !isLibraryFile,
    retry: false,
  });

  // Fetch plates for library files
  const { data: libraryPlatesData } = useQuery({
    queryKey: ['library-file-plates', libraryFileId],
    queryFn: () => api.getLibraryFilePlates(libraryFileId!),
    enabled: isLibraryFile && !!libraryFileId,
  });

  // Combine plates data from either source
  const platesData = isLibraryFile ? libraryPlatesData : archivePlatesData;

  // Fetch filament requirements for archives
  const { data: archiveFilamentReqs, isError: archiveFilamentReqsError } = useQuery({
    queryKey: ['archive-filaments', archiveId, selectedPlate],
    queryFn: () => api.getArchiveFilamentRequirements(archiveId!, selectedPlate ?? undefined),
    enabled: !!archiveId && !isLibraryFile && (selectedPlate !== null || !platesData?.is_multi_plate),
    retry: false,
  });

  // Fetch filament requirements for library files (with plate support)
  const { data: libraryFilamentReqs } = useQuery({
    queryKey: ['library-file-filaments', libraryFileId, selectedPlate],
    queryFn: () => api.getLibraryFileFilamentRequirements(libraryFileId!, selectedPlate ?? undefined),
    enabled: isLibraryFile && !!libraryFileId && (selectedPlate !== null || !platesData?.is_multi_plate),
  });

  // Track if archive data couldn't be loaded (archive deleted or file missing)
  const archiveDataMissing = !isLibraryFile && (archivePlatesError || archiveFilamentReqsError);

  // Combine filament requirements from either source
  const effectiveFilamentReqs = isLibraryFile ? libraryFilamentReqs : archiveFilamentReqs;

  // The overrides as the job is sent with them, for the checks before that: a
  // changed slot, and a ticked "Force color match" wherever the box is saved,
  // with the variant id `buildFilamentOverridesArray` sends.
  const storedOverrideBySlot = useMemo(
    () => new Map((mode === 'edit-queue-item' ? queueItem?.filament_overrides ?? [] : []).map((o) => [o.slot_id, o])),
    [mode, queueItem],
  );
  const ticksSaved = assignmentMode === 'model' || selectedPrinters.length === 1;
  const sentOverrides = useCallback(
    (reqs: FilamentReqsData | undefined): QueueFilamentOverride[] =>
      (reqs?.filaments ?? []).flatMap((req) => {
        const swap = filamentOverrides[req.slot_id];
        const forced = forceColorMatch[req.slot_id] ?? false;
        if (!swap && !(forced && ticksSaved)) return [];
        const filament = { type: swap?.type ?? req.type, color: swap?.color ?? req.color };
        return [{
          slot_id: req.slot_id,
          ...filament,
          tray_info_idx: sentVariant(swap, storedOverrideBySlot.get(req.slot_id), filament),
          force_color_match: forced,
          alt_colors: approvedColors[req.slot_id],
        }];
      }),
    [storedOverrideBySlot, ticksSaved, filamentOverrides, forceColorMatch, approvedColors],
  );

  // What the tray matching works from. An override chosen in model mode stays
  // in force when the job is moved to a specific printer (#3133), so that
  // printer's trays are matched against the requested filament rather than the
  // one the 3MF was sliced with. The override panel keeps the original list —
  // it shows "sliced brown, print Bone White".
  const mappingFilamentReqs = useMemo(
    () => withFilamentOverrides(effectiveFilamentReqs, filamentOverrides, sentOverrides(effectiveFilamentReqs)),
    [effectiveFilamentReqs, filamentOverrides, sentOverrides],
  );

  // Fetch available filaments for model-based assignment (for filament override UI)
  // Preset id -> name, to store a colour name within its product line (SN-C9)
  const filamentNameByIdx = useFilamentNameByIdx();
  const { data: availableFilaments } = useQuery({
    queryKey: ['available-filaments', targetModel, targetLocation, externalSpoolShown],
    queryFn: () => api.getAvailableFilaments(targetModel!, targetLocation ?? undefined, externalSpoolShown),
    enabled: assignmentMode === 'model' && !!targetModel,
  });

  // A cross-model job (#671) has no single target model, so the query above is
  // disabled and the override UI would silently vanish — leaving less control
  // than the ordinary "Any X1C" flow offers. Ask each candidate's model instead
  // and offer the union: the job can land on any of them, so anything loaded on
  // any of them is a legitimate choice. Picking one only some models have is
  // allowed and meaningful — it narrows which candidates can match.
  const candidateModels = useMemo(
    () => Array.from(new Set(candidates.map((c) => c.sliced_for_model).filter((m): m is string => !!m))),
    [candidates],
  );
  const candidateIsExternal = (c: VariantCandidate) => candidateExternalSpool[c.id] ?? !!c.external_spool_only;
  const candidateFilamentQueries = useQueries({
    queries: isCrossModel
      ? candidateModels.map((model) => {
          // What is in the AMS is no choice where every file for the model is for the external spool only (#4128).
          const externalOnly = candidates.filter((c) => c.sliced_for_model === model).every(candidateIsExternal);
          return {
            queryKey: ['available-filaments', model, targetLocation, externalOnly],
            queryFn: () => api.getAvailableFilaments(model, targetLocation ?? undefined, externalOnly),
          };
        })
      : [],
  });
  const crossModelFilaments = useMemo(() => {
    const merged = new Map<string, NonNullable<typeof availableFilaments>[number]>();
    for (const query of candidateFilamentQueries) {
      for (const filament of query.data ?? []) {
        // Same type+colour loaded on two models is one choice, not two. It takes
        // the first assigned spool's name, as the list of one model does (#4093).
        const key = `${filament.type}|${filament.color}|${filament.tray_info_idx}`;
        const known = merged.get(key);
        if (!known) merged.set(key, filament);
        else if (!known.color_name && filament.color_name) merged.set(key, { ...known, color_name: filament.color_name });
      }
    }
    return [...merged.values()];
  }, [candidateFilamentQueries]);

  const effectiveAvailableFilaments = isCrossModel ? crossModelFilaments : availableFilaments;

  // The inventory, offered next to the loaded filaments as override choices
  // with a stock hint (#3590), built-in or Spoolman (#4170). Only while the
  // install-wide setting is on: off (the default) the dialog is as before, with
  // no request and loaded rows only. An unreachable Spoolman answers
  // inventory_available=false and the picker then shows "Loaded now" only. The
  // list is the inventory's stock, so the route also asks for inventory:read:
  // without it nothing is requested or offered.
  const canReadInventory = hasPermission('inventory:read');
  const inventoryEnabled = !!settings?.filament_override_inventory && canReadInventory;
  const { data: inventoryFilamentsData } = useQuery({
    queryKey: ['inventory-filaments'],
    queryFn: () => api.getInventoryFilaments(),
    enabled: assignmentMode === 'model' && inventoryEnabled,
  });
  const inventoryFilaments = useMemo(
    () => (inventoryEnabled && inventoryFilamentsData?.inventory_available ? inventoryFilamentsData.filaments : []),
    [inventoryEnabled, inventoryFilamentsData],
  );

  // The switch lives here at the maintainer's request (#3590); the Settings card
  // is the other way in. Optimistic, so the list reacts at once; both settings
  // caches (full and ui-only) follow, and a reopened dialog reads the saved value.
  const canChangeSettings = hasPermission('settings:update');
  const inventoryColoursMutation = useMutation({
    mutationFn: (value: boolean) => api.updateSettings({ filament_override_inventory: value }),
    onMutate: async (value) => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: ['settings'] }),
        queryClient.cancelQueries({ queryKey: ['ui-settings'] }),
      ]);
      const previous = (['settings', 'ui-settings'] as const).map((key) => [key, queryClient.getQueryData<UiSettings>([key])] as const);
      for (const [key, data] of previous) {
        if (data) queryClient.setQueryData<UiSettings>([key], { ...data, filament_override_inventory: value });
      }
      return { previous };
    },
    onError: (_err, _value, context) => {
      for (const [key, data] of context?.previous ?? []) queryClient.setQueryData([key], data);
      showToast(t('errors.saveFailed', 'Failed to save changes'), 'error');
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['settings'] });
      queryClient.invalidateQueries({ queryKey: ['ui-settings'] });
    },
  });

  // Only fetch printer status when single printer selected (for filament mapping)
  const { data: printerStatus, isLoading: printerStatusLoading } = useQuery({
    queryKey: ['printer-status', effectivePrinterId],
    queryFn: () => api.getPrinterStatus(effectivePrinterId!),
    enabled: !!effectivePrinterId,
  });

  // What the mapping may use of it: the external spools alone for such a job (#4128).
  const matchedStatus = useMemo(
    () => externalSpoolStatus(printerStatus, externalSpoolShown),
    [printerStatus, externalSpoolShown],
  );

  // Single-printer flow: gate prefer_lowest on this printer's backup state.
  // Multi-printer flow gates per-printer inside the hook (different printers
  // may have different backup states), so we pass the raw setting down.
  const singlePrinterPreferLowest = effectivePreferLowest(
    settings?.prefer_lowest_filament,
    printerStatus?.ams_filament_backup,
  );

  const asapToastShouldPromiseLaterStart = async (): Promise<boolean> => {
    if (scheduleOptions.scheduleType !== 'asap' || assignmentMode !== 'printer') return false;
    if (selectedPrinters.length === 0) return false;

    try {
      const statuses = await Promise.all(
        selectedPrinters.map((printerId) =>
          queryClient.fetchQuery({
            queryKey: ['printer-status', printerId],
            queryFn: () => api.getPrinterStatus(printerId),
            staleTime: 0,
          }),
        ),
      );
      return statuses.some((status) => !isPrinterCurrentlyDispatchable(status));
    } catch {
      return true;
    }
  };

  /** The success toast of a create submit that queued `count` items. */
  const showQueuedToast = async (count: number) => {
    const waitForIdleToast = await asapToastShouldPromiseLaterStart();
    if (waitForIdleToast) {
      showToast(t('queue.printQueuedWillStartWhenIdle'));
    } else if (count === 1) {
      showToast(assignmentMode === 'model' ? t('printModal.queuedForAnyModel', { model: targetModel }) : t('queue.printQueued'));
    } else {
      showToast(t('queue.itemsQueued', { count }));
    }
  };

  // Get AMS mapping from hook (only when single printer selected)
  const { amsMapping } = useFilamentMapping(
    mappingFilamentReqs,
    matchedStatus,
    manualMappings,
    singlePrinterPreferLowest,
    effectivePrinterId ? inventoryByTrayIdPerPrinter.get(effectivePrinterId) : undefined,
    undefined,
    filamentPolicies,
  );

  // One plate grid for every version (#3812). When all versions hold the same
  // plates (same plate numbers and names), plate N of one is plate N of the
  // others, so the dialog offers the single-file plate grid instead of a
  // dropdown per version, and the grid is the dialog's own plate selection:
  // the plates of the file it opened with, which its filament panels describe.
  // Several plates ticked then work as for one file (a filament panel per
  // plate, each plate's filaments checked, a quantity per plate), and each
  // ticked plate becomes its own alternatives job. Versions whose plates
  // differ keep the dropdowns. The queries share their keys with the
  // candidate list's, so nothing is fetched twice.
  const candidatePlateQueries = useQueries({
    queries: isCrossModel
      ? candidates.map((c) => ({
          queryKey: ['library-file-plates', c.id],
          queryFn: () => api.getLibraryFilePlates(c.id),
          staleTime: 60_000,
        }))
      : [],
  });
  const useAltPlateGrid = useMemo(
    () =>
      isCrossModel &&
      candidates.some((c) => c.id === libraryFileId) &&
      sharedPlates(candidatePlateQueries.map((q) => q.data)) != null,
    // Keyed on each query's last update stamp, as `perPlateReqs` below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [isCrossModel, candidates, libraryFileId, candidatePlateQueries.map((q) => q.dataUpdatedAt).join('|')],
  );

  // --- Per-plate filament mapping (multi-plate submissions) ---------------
  // Each plate prints its own subset of the file's slots and needs its own AMS
  // mapping. `effectiveFilamentReqs` above is keyed on `selectedPlate`, which is
  // null the moment two plates are picked, so it holds the union of every plate's
  // filaments — matching against that union lets two plates that share a colour
  // on different slots compete for the same tray, and sends the loser to a worse
  // tray or to none. So when several plates are selected we fetch each plate's
  // requirements and map them separately (#2551 follow-up).
  const selectedPlateIds = useMemo(() => [...selectedPlates].sort((a, b) => a - b), [selectedPlates]);
  // Several files choose their plates in the candidate list, unless the
  // versions share the plate grid. A grid choice left over from Alternatives
  // means nothing to separate jobs.
  const isMultiPlateSelection = selectedPlates.size > 1 && (!isMultiFile || useAltPlateGrid);

  const perPlateReqQueries = useQueries({
    queries: (isMultiPlateSelection ? selectedPlateIds : []).map((plateId) => ({
      queryKey: isLibraryFile
        ? ['library-file-filaments', libraryFileId, plateId]
        : ['archive-filaments', archiveId, plateId],
      queryFn: () =>
        isLibraryFile
          ? api.getLibraryFileFilamentRequirements(libraryFileId!, plateId)
          : api.getArchiveFilamentRequirements(archiveId!, plateId),
      enabled: isLibraryFile ? !!libraryFileId : !!archiveId,
      // Same policy as the single-plate query above: these keys are shared, and a
      // retrying observer would leave the plate looking merely slow for seconds.
      retry: false,
    })),
  });

  // A plate that has not answered yet and a plate whose 3MF cannot be read look
  // identical from here — both are simply absent from `perPlateReqs`. Neither may
  // be treated as "this plate needs no filament": that would queue it with no
  // mapping and no force-colour overrides, and it would print in whatever happens
  // to be loaded. Both states gate submission instead (see `canSubmit`).
  // `isPending` is "no data yet", not "a request is in flight" — a background
  // refetch of a plate we already have must not disable the button under the user.
  const perPlateReqsPending = perPlateReqQueries.some((q) => q.isPending);
  const perPlateReqsFailed = perPlateReqQueries.some((q) => q.isError);

  const perPlateReqs = useMemo(() => {
    const byPlate = new Map<number, FilamentReqsData>();
    selectedPlateIds.forEach((plateId, i) => {
      const data = perPlateReqQueries[i]?.data;
      if (data) byPlate.set(plateId, data);
    });
    return byPlate;
    // Keyed on each query's last update stamp, not on the query objects (fresh every
    // render) and not on a spread of their data (a dep array whose *length* changes
    // with the plate count, which React treats as always-changed and warns about).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedPlateIds, perPlateReqQueries.map((q) => q.dataUpdatedAt).join('|')]);

  // Per-plate twin of `mappingFilamentReqs`: slot ids are global to the file, so
  // one override applies to every plate that prints that slot (#3133).
  const mappingPerPlateReqs = useMemo(() => {
    const byPlate = new Map<number, FilamentReqsData>();
    for (const [plateId, reqs] of perPlateReqs) {
      byPlate.set(plateId, withFilamentOverrides(reqs, filamentOverrides, sentOverrides(reqs)) ?? reqs);
    }
    return byPlate;
  }, [perPlateReqs, filamentOverrides, sentOverrides]);

  // Manual slot overrides are per plate: slot 3 of plate 1 and slot 3 of plate 2
  // are different prints and may want different trays.
  const [manualMappingsByPlate, setManualMappingsByPlate] = useState<Record<number, Record<number, number>>>({});
  // Rack position per filament group (#1784), and one set per plate for the
  // per-plate panels — each plate has its own groups.
  const [nozzleRackChoice, setNozzleRackChoice] = useState<Record<number, number>>(() => {
    // Re-opening an item shows the positions it was queued with, so editing
    // one filament does not silently drop the rest.
    if (mode === 'edit-queue-item' && queueItem?.nozzle_rack_choice) {
      const seeded: Record<number, number> = {};
      for (const [groupId, position] of Object.entries(queueItem.nozzle_rack_choice)) {
        const group = Number(groupId);
        if (Number.isInteger(group) && Number.isInteger(position)) seeded[group] = position;
      }
      return seeded;
    }
    return {};
  });
  const [nozzleRackChoiceByPlate, setNozzleRackChoiceByPlate] =
    useState<Record<number, Record<number, number>>>({});

  // Only ever computed for a single target printer: a tray id means nothing on a
  // different printer, so a fan-out across printers must not reuse these.
  const perPlateAmsMappings = useMemo(() => {
    const byPlate = new Map<number, number[] | undefined>();
    if (!isMultiPlateSelection || !effectivePrinterId || selectedPrinters.length !== 1) return byPlate;

    const loaded = buildLoadedFilaments(matchedStatus, undefined, filamentPolicies);
    const ftsActive = matchedStatus?.fila_switch?.installed === true;
    const inventoryByTrayId = inventoryByTrayIdPerPrinter.get(effectivePrinterId);

    for (const plateId of selectedPlateIds) {
      const reqs = mappingPerPlateReqs.get(plateId);
      if (!reqs) continue;
      const comparison = buildFilamentComparison(
        reqs,
        loaded,
        manualMappingsByPlate[plateId] ?? {},
        singlePrinterPreferLowest,
        inventoryByTrayId,
        ftsActive,
      );
      byPlate.set(plateId, buildAmsMapping(comparison));
    }
    return byPlate;
  }, [
    isMultiPlateSelection,
    effectivePrinterId,
    matchedStatus,
    inventoryByTrayIdPerPrinter,
    selectedPlateIds,
    mappingPerPlateReqs,
    manualMappingsByPlate,
    singlePrinterPreferLowest,
    selectedPrinters.length,
    filamentPolicies,
  ]);

  // Multi-printer filament mapping (for per-printer configuration)
  const multiPrinterMapping = useMultiPrinterFilamentMapping(
    selectedPrinters,
    printers,
    mappingFilamentReqs,
    manualMappings,
    perPrinterConfigs,
    setPerPrinterConfigs,
    settings?.prefer_lowest_filament,
    inventoryByTrayIdPerPrinter,
    sharedMappingPrinterId,
    filamentPolicies,
    externalSpoolShown,
  );

  // Auto-select first plate when plates load (single or multi-plate). A plate
  // chosen before the plates were known (a reprint's or a queue item's) that
  // the file doesn't have, because the file changed since, is dropped: left
  // selected, it would be printed or keep the selection from ever falling
  // back to a plate the file has (#3395).
  // Plates of an alternatives job already queued (#3812) are no longer on
  // offer, so neither is kept nor falls back to one of them.
  useEffect(() => {
    const list = platesData?.plates?.filter((p) => !(p.index in altQueuedRuns));
    if (!list?.length) return;
    setSelectedPlates((prev) => {
      const kept = [...prev].filter((index) => list.some((p) => p.index === index));
      if (kept.length > 0 && kept.length === prev.size) return prev;
      return new Set(kept.length > 0 ? kept : [list[0].index]);
    });
  }, [platesData, selectedPlates.size, altQueuedRuns]);

  // Cross-model: the candidate list owns plate choice, and `platesData` is the
  // primary file's. `selectedPlate` still keys the filament-requirements query,
  // so it has to follow that file's dropdown — otherwise the override panel
  // describes plate 1 while the job runs plate 3 (#3101). An untouched dropdown
  // renders its first plate, which is what the auto-select above already set.
  // Versions sharing the plate grid (#3812) have no dropdowns: the grid is the
  // selection, and the plates picked per file stay as they were for Separate.
  useEffect(() => {
    if (!isCrossModel || !libraryFileId || useAltPlateGrid) return;
    const chosen = candidatePlates[libraryFileId];
    if (chosen == null) return;
    setSelectedPlates((prev) => (prev.size === 1 && prev.has(chosen) ? prev : new Set([chosen])));
  }, [isCrossModel, libraryFileId, candidatePlates, useAltPlateGrid]);

  // Auto-select the default printer (Settings), else the only one available.
  // The default is offered once per opening: deselecting it to pick another
  // printer must not bring it back, and neither may settings that arrive after
  // a printer was already chosen. It is not offered where the printer list is
  // hidden (several variants, or printing to a model), nor when the file was
  // sliced for another model.
  const defaultPrinterOffered = useRef(false);
  useEffect(() => {
    // Skip auto-select for edit mode (already initialized from queueItem)
    if (mode === 'edit-queue-item') return;
    if (selectedPrinters.length > 0) {
      defaultPrinterOffered.current = true;
      return;
    }
    const activePrinters = printers?.filter(p => p.is_active) || [];
    const defaultId = settings?.default_printer_id;
    const preferred =
      defaultId != null && !isCrossModel && assignmentMode === 'printer' && !sourceDetailsPending
        ? activePrinters.find(p => p.id === defaultId && (!selectorModel || p.model === selectorModel))
        : undefined;
    if (preferred && !defaultPrinterOffered.current) {
      defaultPrinterOffered.current = true;
      setSelectedPrinters([preferred.id]);
    } else if (activePrinters.length === 1) {
      setSelectedPrinters([activePrinters[0].id]);
    }
  }, [mode, printers, selectedPrinters.length, settings?.default_printer_id, isCrossModel, assignmentMode, selectorModel, sourceDetailsPending]);

  // Clear manual mappings and per-printer configs when printer or plate changes.
  // The per-plate mappings go with them: a manual override holds a global tray id,
  // which names a different spool on a different printer.
  useEffect(() => {
    if (mode === 'edit-queue-item') {
      // For edit mode, clear mappings if printer selection or plate changed from initial
      const printersChanged = JSON.stringify(selectedPrinters.sort()) !== JSON.stringify(initialPrinterIds.sort());
      if (printersChanged || selectedPlate !== initialPlateId) {
        setManualMappings({});
        setManualMappingsByPlate({});
        setPerPrinterConfigs({});
        setInitialExpandApplied(new Set());
      }
      // Rack positions name slots of the queued printer's nozzle rack.
      if (printersChanged) {
        setNozzleRackChoice({});
        setNozzleRackChoiceByPlate({});
      }
    } else {
      setManualMappings({});
      setManualMappingsByPlate({});
      setPerPrinterConfigs({});
      setInitialExpandApplied(new Set());
    }
  }, [mode, selectedPrinters, selectedPlate, initialPrinterIds, initialPlateId]);

  // Clear filament overrides when target model or plate changes (but not on initial mount for edit mode).
  // `prevTargetModel` is the last model actually targeted, so it skips nulls:
  // "Any P2S" -> "Specific Printer" empties targetModel without naming another
  // model, and the override is the job's filament, not a tray on some printer —
  // it survives the switch and is matched against the chosen printer (#3133).
  // Going P2S -> (none) -> X1C still compares P2S with X1C and clears.
  const [prevTargetModel, setPrevTargetModel] = useState(targetModel);
  const [prevPlateForOverrides, setPrevPlateForOverrides] = useState(selectedPlate);
  useEffect(() => {
    const modelChanged = targetModel !== null && targetModel !== prevTargetModel;
    const plateChanged = selectedPlate !== prevPlateForOverrides;
    if (!modelChanged && !plateChanged) return;
    if (modelChanged) setPrevTargetModel(targetModel);
    if (plateChanged) setPrevPlateForOverrides(selectedPlate);
    // A first model after none is a choice, not a change: nothing was picked
    // against another model's filaments. That also covers the initial render in
    // edit mode, where the values are initialized from queueItem.
    if (modelChanged && !plateChanged && prevTargetModel === null) return;
    if (mode !== 'edit-queue-item' || prevTargetModel !== null) {
      setFilamentOverrides({});
      // Picked from the old model's filaments, so they go with it (#3721). They stay
      // on a plate change, like the ticks: a plate reads only the slots it prints.
      if (modelChanged) setApprovedColors({});
      // A tick the user set stays: slot ids are global to the file and the tick
      // does not depend on the model, so clearing it silently queued the job
      // without it (#3733). A tick an inventory pick set goes with that pick.
      const autoForced = autoForcedSlots.current;
      if (autoForced.size > 0) {
        setForceColorMatch((prev) => {
          const next = { ...prev };
          for (const slotId of autoForced) delete next[slotId];
          return next;
        });
      }
      autoForcedSlots.current = new Set();
    }
  }, [targetModel, selectedPlate, prevTargetModel, prevPlateForOverrides, mode]);

  // The sliced-for metadata loads async. If the user switched to model mode
  // before it arrived, the target is still empty (we never silently default
  // to another model, #2578) — fill it with the sliced-for model once known,
  // provided an active printer of that model exists.
  useEffect(() => {
    if (assignmentMode !== 'model' || targetModel || !selectorModel) return;
    if (printers?.some((p) => p.is_active && p.model === selectorModel)) {
      setTargetModel(selectorModel);
    }
  }, [assignmentMode, targetModel, selectorModel, printers]);

  // Auto-expand per-printer mapping when setting is enabled and multiple printers selected
  // Only applies once per printer on initial selection, not when user unchecks
  useEffect(() => {
    if (!settings?.per_printer_mapping_expanded) return;
    if (selectedPrinters.length <= 1) return;

    // Only auto-configure printers that:
    // 1. Haven't had initial expand applied yet
    // 2. Have their status loaded (so auto-configure will actually work)
    const printersReadyForExpand = selectedPrinters.filter(printerId => {
      if (initialExpandApplied.has(printerId)) return false;

      // Check if this printer has status loaded
      const result = multiPrinterMapping.printerResults.find(r => r.printerId === printerId);
      return result && result.status && !result.isLoading;
    });

    if (printersReadyForExpand.length > 0) {
      // Mark these printers as having been initially expanded
      setInitialExpandApplied(prev => {
        const next = new Set(prev);
        printersReadyForExpand.forEach(id => next.add(id));
        return next;
      });

      // Auto-configure printers
      printersReadyForExpand.forEach(printerId => {
        multiPrinterMapping.autoConfigurePrinter(printerId);
      });
    }
  }, [settings?.per_printer_mapping_expanded, selectedPrinters, initialExpandApplied, multiPrinterMapping]);

  // Close on Escape key
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !isSubmitting) onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose, isSubmitting]);

  const isMultiPlate = platesData?.is_multi_plate ?? false;
  const plates = platesData?.plates ?? [];
  // The plates that will print, beside the buttons: in a long plate list the
  // selected card can be far out of view (#3395). Several files choose theirs
  // in the candidate list, where they are in view.
  const selectedPlatesSummary =
    !isMultiFile && isMultiPlate && plates.length > 1
      ? plates
          .filter((p) => selectedPlates.has(p.index))
          .map((p) => {
            const label = t('printModal.plateN', 'Plate {{n}}', { n: p.index });
            const name = p.name?.trim();
            return name && name !== label ? `${label} – ${name}` : label;
          })
          .join(', ')
      : '';

  const filamentWarningMessage = useMemo(() => {
    if (!filamentWarningItems || filamentWarningItems.length === 0) return '';
    const lines = filamentWarningItems.map((item) =>
      // Under AMS Filament Backup the shortfall is against the pooled spools,
      // not the one slot — quoting that slot's remaining next to a pooled
      // requirement reads as a contradiction ("needs 1441g, remaining 1000g"
      // while a second full spool sits next to it).
      item.pooled
        ? t('printModal.insufficientFilamentLinePooled', {
            printer: item.printerName,
            slot: item.slotLabel,
            required: Math.round(item.requiredGrams),
            remaining: Math.round(item.remainingGrams),
          })
        : t('printModal.insufficientFilamentLine', {
            printer: item.printerName,
            slot: item.slotLabel,
            required: Math.round(item.requiredGrams),
            remaining: Math.round(item.remainingGrams),
          })
    );
    return [t('printModal.insufficientFilamentMessage'), ...lines].join('\n');
  }, [filamentWarningItems, t]);

  // Add to queue mutation (single printer)
  const addToQueueMutation = useMutation({
    mutationFn: (data: PrintQueueItemCreate) => api.addToQueue(data),
  });

  // Update queue item mutation. The submit handler reports the outcome and
  // closes, once for the whole save: an edit can add entries for further
  // printers after this runs.
  const updateQueueMutation = useMutation({
    mutationFn: (data: PrintQueueItemUpdate) => api.updateQueueItem(queueItem!.id, data),
  });

  // Get mapping for a specific printer (per-printer override or default).
  // A multi-plate submission maps each plate on its own — `amsMapping` and the
  // per-printer mappings are both derived from the union of every selected
  // plate's filaments, which is not this plate's print (#2551 follow-up).
  // Without a per-plate mapping we send none at all and let the scheduler
  // compute one at dispatch, which it already does per plate; a union mapping
  // would be used verbatim and could feed a slot from the wrong tray.
  const getMappingForPrinter = (printerId: number, plateId: number | null): number[] | undefined => {
    if (isMultiPlateSelection) {
      // Fanning several plates across several printers would be a mapping per
      // plate *per printer*; those items go out without one and the scheduler
      // maps each plate against the printer it actually picks.
      if (plateId === null || selectedPrinters.length !== 1) return undefined;
      return perPlateAmsMappings.get(plateId);
    }
    // For multi-printer selection every printer maps against its own AMS.
    // A mapping is a list of global tray IDs, which only mean something on the
    // printer they were resolved against, so `amsMapping` — computed against
    // the first selected printer — cannot be reused on the rest: the slot index
    // still resolves, so nothing looks wrong, and the job prints from whatever
    // sits in that tray on the other machine (#2799).
    //
    // `getFinalMapping` is the single source of truth here: the hook decides
    // per printer which overrides legitimately apply (its own, the shared ones
    // if they were authored against it, otherwise none), and the match badge is
    // derived from that same decision, so the panel cannot promise one mapping
    // while another is submitted. Undefined while a printer's status loads —
    // send none and let the scheduler map it at dispatch, as the multi-plate
    // path above already does.
    if (selectedPrinters.length > 1) {
      return multiPrinterMapping.getFinalMapping(printerId);
    }
    // The single-printer path says the same thing, explicitly. `amsMapping`
    // folds in `manualMappings`, so it is this printer's mapping only while this
    // printer is the one those overrides were authored against. In practice the
    // effect above clears them whenever the selection changes, but that leaves
    // the rule enforced in one place and merely implied in the other — a thin
    // thing to rest on the next time that effect is edited.
    if (sharedMappingPrinterId !== null && sharedMappingPrinterId !== printerId) {
      return multiPrinterMapping.getFinalMapping(printerId);
    }
    return amsMapping;
  };

  // Whether `mapping` sends a slot to a tray of another material (#2799). Only
  // the user can have done that: neither this dialog's matcher nor the
  // scheduler's maps across types. The scheduler re-checks every stored mapping
  // against the printer before dispatch, and a slot on a tray of the wrong type
  // is exactly what a mapping meant for another printer looks like, so it would
  // replace the user's pick. skip_filament_check is the acknowledgement it
  // leaves alone. Same type rule as the scheduler, and a tray or requirement
  // with no type is not judged, as there. A slot on another rack hotend than
  // the file was sliced for (#3883) is kept the same way.
  //
  // Editing seeds the picks from the stored mapping, which may itself be a
  // mapping made for another printer, queued before this check existed. A slot
  // still on the tray the dialog opened with is not a pick made here, so it is
  // left to the scheduler to judge.
  const openedWithTray = (printerId: number, plateId: number | null, slotId: number): number | undefined => {
    if (mode !== 'edit-queue-item' || !Array.isArray(queueItem?.ams_mapping)) return undefined;
    if (printerId !== queueItem.printer_id || plateId !== initialPlateId) return undefined;
    return queueItem.ams_mapping[slotId - 1];
  };
  // The live status the mapping of this printer was matched against.
  const statusForPrinter = (printerId: number) =>
    selectedPrinters.length > 1
      ? multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.status
      : printerStatus;
  const mappingSubstitutesMaterial = (
    printerId: number,
    plateId: number | null,
    mapping: number[] | undefined,
  ): boolean => {
    if (!mapping) return false;
    const reqs = isMultiPlateSelection
      ? plateId != null ? mappingPerPlateReqs.get(plateId)?.filaments : undefined
      : mappingFilamentReqs?.filaments;
    if (!reqs) return false;
    const loaded = buildLoadedFilaments(statusForPrinter(printerId));
    return reqs.some((req) => {
      const slotId = req.slot_id ?? 0;
      const tray = slotId > 0 ? mapping[slotId - 1] : undefined;
      if (tray == null || tray < 0) return false;
      if (openedWithTray(printerId, plateId, slotId) === tray) return false;
      const filament = loaded.find((f) => f.globalTrayId === tray);
      if (!filament) return false;
      // A slot on another rack hotend than the file was sliced for (#3883) is
      // a pick only the user makes too, and the scheduler would replace it.
      if (namesSlicedHotend(req) && !feedsSlicedHotend(req, filament)) return true;
      return !!filament.type && !!req.type && !filamentTypesCompatible(filament.type, req.type);
    });
  };

  // Saving an existing job: Queue and Schedule both show the manual-start
  // checkbox, opened with the job's own value, so a job that waits keeps
  // waiting unless it is unticked -- a student's job waits for review (#1620),
  // and editing it must not start it. Schedule used to keep the old value with
  // no checkbox to clear it, so a virtual printer's job never started at its
  // time (#3819).
  const editManualStart =
    needsReview || (scheduleOptions.scheduleType !== 'asap' && scheduleOptions.requireManualStart);

  // `acknowledgedPrinters`: the printers whose filament warning the user
  // answered with "Print Anyway". Only their jobs skip the scheduler's check;
  // another printer in the same submit was never checked against.
  const handleSubmit = async (
    e?: React.FormEvent,
    options?: { skipFilamentCheck?: boolean; acknowledgedPrinters?: number[] },
  ) => {
    e?.preventDefault();

    if (billingEnabled && selectedCostCenter == null && !keepsItemCostCenter) {
      showToast(t('printModal.noPrintableCostCenters'), 'error');
      return;
    }

    // Separate jobs skip it: it weighs the filaments of the dialog's one file,
    // and each job prints its own. The scheduler's check at dispatch (#1496)
    // still holds any of them back that is short of filament.
    if (
      !options?.skipFilamentCheck &&
      !settings?.disable_filament_warnings &&
      !isEditing &&
      !isSeparateJobs &&
      assignmentMode === 'printer'
    ) {
      const warningItems: FilamentWarningItem[] = [];

      // The spool check follows what is actually dispatched: one job per selected
      // plate, each with the mapping that plate's queue item carries. Two plates
      // can also draw on the same spool, so the demand is summed per tray before
      // it is weighed against what is left on it — 60 g left does not cover two
      // plates of 40 g, even though it covers either one of them (#2551).
      const plateJobs = isMultiPlateSelection
        ? selectedPlateIds.map((plateId) => ({ plateId, reqs: perPlateReqs.get(plateId)?.filaments ?? [] }))
        : [{ plateId: selectedPlate, reqs: effectiveFilamentReqs?.filaments ?? [] }];

      if (plateJobs.some((job) => job.reqs.length > 0) && slotMaterialsPerPrinter.size > 0) {
        for (const printerId of selectedPrinters) {
          const printerStatusForWarning = selectedPrinters.length > 1
            ? multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.status
            : printerStatus;

          // The slot labels name an external input by its user-given name (#3874);
          // the mapping hook fetched the names for every selected printer.
          const externalSlotsForWarning = multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.externalSlots;
          const loadedFilaments = buildLoadedFilaments(printerStatusForWarning, undefined, undefined, externalSlotsForWarning);
          const slotLabelByTray = new Map(loadedFilaments.map((f) => [f.globalTrayId, f.label]));
          // Slots the backend could price. A slot missing here is one with no
          // inventory binding, or one whose Spoolman spool it could not read —
          // both mean "nothing to weigh", never "empty".
          const slotMaterials = slotMaterialsPerPrinter.get(printerId);
          const printerName = printers?.find((p) => p.id === printerId)?.name ?? t('printModal.printerN', { id: printerId });

          if (!slotMaterials || slotMaterials.size === 0) continue;

          const gramsByTray = new Map<number, number>();
          for (const job of plateJobs) {
            // No mapping means the scheduler picks the trays at dispatch, against
            // an AMS state we cannot see from here — nothing to weigh.
            const printerMapping = getMappingForPrinter(printerId, job.plateId);
            if (!printerMapping) continue;

            job.reqs.forEach((req) => {
              if (!req.slot_id || req.slot_id <= 0) return;
              const globalTrayId = printerMapping[req.slot_id - 1];
              if (!Number.isFinite(globalTrayId) || globalTrayId < 0) return;
              gramsByTray.set(globalTrayId, (gramsByTray.get(globalTrayId) ?? 0) + req.used_grams);
            });
          }

          // With AMS Filament Backup ON the firmware switches to any other slot
          // holding the same material, so the print is only short when the whole
          // pool is (#1762). The dispatcher has accounted for this since #1762 —
          // this check did not, and blocked prints the dispatcher would have run.
          // Dual-extruder printers pool per side: the firmware cannot cross
          // nozzles even with the backup bit set, which is why `extruder` is part
          // of the key the backend hands us.
          // A job for the external spool only has nothing in the AMS to switch to (#4128).
          const backupOn = printerStatusForWarning?.ams_filament_backup === true && !externalSpoolShown;
          const poolKey = (slot: SlotMaterial) => `${slot.material_key}#${slot.extruder}`;

          const pooledGrams = new Map<string, number>();
          const pooledSlotCount = new Map<string, number>();
          const pooledRequired = new Map<string, number>();
          if (backupOn) {
            slotMaterials.forEach((slot) => {
              const key = poolKey(slot);
              pooledGrams.set(key, (pooledGrams.get(key) ?? 0) + slot.remaining_g);
              pooledSlotCount.set(key, (pooledSlotCount.get(key) ?? 0) + 1);
            });
            for (const [globalTrayId, requiredGrams] of gramsByTray) {
              const slot = slotMaterials.get(globalTrayId);
              if (!slot) continue;
              const key = poolKey(slot);
              pooledRequired.set(key, (pooledRequired.get(key) ?? 0) + requiredGrams);
            }
          }

          for (const [globalTrayId, requiredGrams] of gramsByTray) {
            const slot = slotMaterials.get(globalTrayId);
            if (!slot) continue;

            const slotLabel = slotLabelByTray.get(globalTrayId) ?? t('printModal.trayN', { id: globalTrayId });

            if (backupOn) {
              const key = poolKey(slot);
              const available = pooledGrams.get(key) ?? 0;
              const needed = pooledRequired.get(key) ?? 0;
              if (available >= needed) continue;
              warningItems.push({
                printerId,
                printerName,
                slotLabel,
                requiredGrams: needed,
                remainingGrams: available,
                // A pool of one is just the slot itself — same numbers, so use
                // the plain wording rather than talk about spools that aren't there.
                pooled: (pooledSlotCount.get(key) ?? 1) > 1,
              });
              continue;
            }

            if (slot.remaining_g >= requiredGrams) continue;
            warningItems.push({
              printerId,
              printerName,
              slotLabel,
              requiredGrams,
              remainingGrams: slot.remaining_g,
            });
          }
        }
      }

      if (warningItems.length > 0) {
        setFilamentWarningItems(warningItems);
        return;
      }
    }

    // Validate printer/model selection
    if (assignmentMode === 'printer' && selectedPrinters.length === 0) {
      showToast(t('printModal.selectAtLeastOnePrinter'), 'error');
      return;
    }
    // A cross-model job has no single target model — each candidate carries its
    // own, and the backend gates each of them separately. Both checks below are
    // about the one-model case only.
    if (!isCrossModel && assignmentMode === 'model' && !targetModel) {
      showToast(t('printModal.selectTargetModel'), 'error');
      return;
    }
    // Cross-model safety gate (#2578) — mirrors the backend's 400 so the user
    // gets inline feedback instead of a failed request. Separate jobs are
    // gated per file below; the dialog's own file may no longer be listed.
    if (!isMultiFile && assignmentMode === 'model' && !isGcodeCompatible(slicedForModel, targetModel)) {
      showToast(t('printModal.crossModelBlocked', { sliced: slicedForModel, target: targetModel }), 'error');
      return;
    }
    if (printersIncompatible.length > 0) {
      const [first] = printersIncompatible;
      showToast(
        first.files.length > 0
          ? t('printModal.multiFile.incompatible', { model: first.model, files: first.files.join(', ') })
          : t('printModal.printerIncompatible', { sliced: slicedForModel, name: first.name, model: first.model }),
        'error',
      );
      return;
    }
    if (separateJobsIncompatible.length > 0) {
      showToast(
        t('printModal.multiFile.incompatible', {
          model: targetModel,
          files: separateJobsIncompatible.map((f) => f.filename).join(', '),
        }),
        'error',
      );
      return;
    }


    setIsSubmitting(true);
    // Calculate total API calls: plates × printers (or 1 for model-based)
    const platesToQueue = selectedPlates.size > 1
      ? plates.filter(p => selectedPlates.has(p.index))
      : [null];
    const totalCount = assignmentMode === 'model'
      ? platesToQueue.length
      : selectedPrinters.length * platesToQueue.length;
    setSubmitProgress({ current: 0, total: totalCount });

    const results: { success: number; failed: number; errors: string[] } = {
      success: 0,
      failed: 0,
      errors: [],
    };

    // Convert filament overrides from Record to array format for API.
    // Include all slots that either have a user override or have force_color_match enabled
    // (which is the default for model-based assignment).
    // `alt_colors` of an entry, left out for a slot with one colour (#3721).
    const withApprovedColors = (entry: QueueFilamentOverride): QueueFilamentOverride => {
      const others = acceptedColors({ ...entry, alt_colors: approvedColors[entry.slot_id] }).slice(1);
      return others.length > 0 ? { ...entry, alt_colors: others } : entry;
    };

    const buildFilamentOverridesArray = (reqs: FilamentReqsData | undefined) => {
      const entries: QueueFilamentOverride[] = [];

      // Process all slots from filament requirements (to capture force_color_match defaults)
      if (reqs?.filaments) {
        for (const req of reqs.filaments) {
          const userOverride = filamentOverrides[req.slot_id];
          const isForceColor = forceColorMatch[req.slot_id] ?? false;
          const effectiveType = userOverride?.type ?? req.type;
          const effectiveColor = userOverride?.color ?? req.color;

          // Include slot if user changed the filament OR force_color_match is enabled
          if (userOverride || isForceColor) {
            const variant = sentVariant(userOverride, storedOverrideBySlot.get(req.slot_id), { type: effectiveType, color: effectiveColor });
            // A slot left as sliced keeps its own preset; a swapped one only a stored matching one.
            const preset = variant ?? (userOverride ? undefined : req.tray_info_idx);
            // An inventory pick is saved under the entry's own colour name, a stored
            // override under the one it came with; otherwise the hex is named (#3590).
            const colorName = userOverride?.colorName || getColorName(effectiveColor, productLineOf(preset, effectiveType, filamentNameByIdx));
            entries.push(withApprovedColors({ slot_id: req.slot_id, type: effectiveType, color: effectiveColor, color_name: colorName, ...(variant ? { tray_info_idx: variant } : {}), force_color_match: isForceColor }));
          }
        }
      } else {
        // Fallback: no filament requirements data — only include explicit user overrides
        for (const [slotId, override] of Object.entries(filamentOverrides)) {
          const { type, color, colorName: ownName } = override;
          const id = parseInt(slotId, 10);
          const isForceColor = forceColorMatch[id] ?? false;
          const variant = sentVariant(override, storedOverrideBySlot.get(id), override);
          const colorName = ownName || getColorName(color, productLineOf(variant, type, filamentNameByIdx));
          entries.push(withApprovedColors({ slot_id: id, type, color, color_name: colorName, ...(variant ? { tray_info_idx: variant } : {}), force_color_match: isForceColor }));
        }
      }

      return entries.length > 0 ? entries : undefined;
    };

    const filamentOverridesArray = buildFilamentOverridesArray(effectiveFilamentReqs);

    // A plate only carries the slots it prints (#2552). Slot ids are global to the
    // file, so an override on slot 3 means the same filament in every plate that
    // uses slot 3 — the per-plate list is a subset of the shared state, not a
    // rewrite of it. No fallback to the whole-file list: it holds slots this plate
    // never prints, and submission is gated on every selected plate having answered,
    // so a plate is never missing here.
    const overridesForPlate = (plateId: number | null) =>
      isMultiPlateSelection && plateId !== null
        ? buildFilamentOverridesArray(perPlateReqs.get(plateId))
        : filamentOverridesArray;

    // A specific-printer job carries the slots the user actually changed
    // (#3133): the tray mapping was matched against them, and they are what the
    // scheduler needs if it has to recompute that mapping at dispatch. And the
    // slots ticked "Force color match" (#3445), which were dropped on save, so a
    // recompute fell back to the sliced colour and took any spool of the type.
    //
    // A ticked slot set to a tray of the user's choosing asks for that tray's
    // filament: it is the alternative picked for the slot. Only a tray chosen
    // in this panel, or the one the job was saved with: one the dialog matched
    // on its own may be a stand-in of another colour, and ticking the box there
    // means wait for the colour asked for. A job opened with a forced entry
    // keeps it while its slot stays on the tray it was saved with, whatever
    // that tray holds now (it may have been reloaded since). Everything else
    // keeps the filament the dialog asks for.
    //
    // With several printers each one has its own editor, and a tray picked
    // there is that printer's choice just the same (#3711): a job queued
    // forced (a VP with "Force color match") and sent to three printers with
    // a spool picked on each kept the sliced colour, and the scheduler then
    // threw the picks away waiting for it. Only slots the user picked count,
    // not the trays auto-configure filled in. Several plates on several
    // printers carry no mapping at all, so nothing was picked there.
    const chosenTray = (printerId: number, plateId: number | null, slotId: number): number | undefined => {
      if (selectedPrinters.length > 1) {
        if (isMultiPlateSelection) return undefined;
        const config = perPrinterConfigs[printerId];
        if (!config || config.useDefault || !config.pickedSlots?.includes(slotId)) return undefined;
        return config.manualMappings[slotId];
      }
      if (selectedPrinters.length !== 1) return undefined;
      const picks = isMultiPlateSelection
        ? plateId != null ? manualMappingsByPlate[plateId] : undefined
        : sharedMappingPrinterId === null || sharedMappingPrinterId === printerId ? manualMappings : undefined;
      const tray = picks?.[slotId];
      if (tray == null) return undefined;
      const keptForced =
        storedOverrideBySlot.get(slotId)?.force_color_match === true && openedWithTray(printerId, plateId, slotId) === tray;
      return keptForced ? undefined : tray;
    };
    const printerOverridesForPlate = (printerId: number | null, plateId: number | null) => {
      const loaded = printerId != null ? buildLoadedFilaments(statusForPrinter(printerId)) : [];
      // The box is only on screen with one printer selected; a tick left over
      // from before more were added is not saved.
      const ticksShown = selectedPrinters.length === 1;
      const entries = overridesForPlate(plateId)
        ?.flatMap((o) => {
          const changed = !!filamentOverrides[o.slot_id];
          if (!changed && !(o.force_color_match && ticksShown)) return [];
          const tray = o.force_color_match && printerId != null ? chosenTray(printerId, plateId, o.slot_id) : undefined;
          if (tray == null) return [o];
          const filament = loaded.find((f) => f.globalTrayId === tray);
          // A chosen tray that can't be read now (printer off, tray emptied)
          // says nothing about the filament wanted: asking for the sliced one
          // would hold the job against the user's own pick. Saved unforced,
          // as before #3445.
          if (!filament) return changed ? [{ ...o, force_color_match: false, alt_colors: undefined }] : [];
          // One of the approved colours: the mapping names the tray, the list stays (#3721).
          if (
            o.alt_colors &&
            filamentTypesCompatible(filament.type, o.type) &&
            fitsAccepted(acceptedColors(o), filament.color, filament.trayInfoIdx)
          ) {
            return [o];
          }
          return [{
            slot_id: o.slot_id,
            type: filament.type,
            color: filament.color,
            color_name: filament.colorName,
            ...(filament.trayInfoIdx ? { tray_info_idx: filament.trayInfoIdx } : {}),
            force_color_match: true,
          }];
        });
      return entries && entries.length > 0 ? entries : undefined;
    };

    // Cross-model alternatives (#671): ONE item carrying a candidate per file,
    // in the order the user arranged. This returns before the plate/printer
    // fan-out below because it deliberately fans out to nothing — the whole
    // point is that exactly one of these candidates ever runs.
    //
    // Filament overrides are shared rather than per-candidate, matching how
    // single-model assignment already behaves: the printer is unknown at queue
    // time, so what is expressed here is "this job needs PETG", which is true of
    // every slice of the same job. The AMS mapping is likewise absent — the
    // scheduler computes it against the printer it actually picks.
    //
    // Versions sharing the plate grid (#3812) make one such job per ticked
    // plate, each carrying that plate of every version (the grid only shows
    // when their plate numbers agree), that plate's own quantity and the
    // overrides of that plate's panel, as several plates of one file do. The
    // job itself names the plate too, so an order can count its runs by it:
    // the plates go into one batch, with a target per plate, as for one file.
    // As there, a refused plate does not stop the others, and the toast says
    // what went in. The plates that did leave the grid and the dialog stays
    // open, so a second Print sends only the rest, into the same batch, whose
    // targets always list what the run has actually queued.
    if (isCrossModel) {
      // The selection never holds a plate already queued: the plate
      // auto-select effect drops them as soon as they are.
      const gridPlates: Array<number | null> = useAltPlateGrid ? selectedPlateIds : [null];
      const severalPlates = gridPlates.length > 1;
      const run = altRun.current;
      const runsOf = (plateId: number | null) => (plateId != null ? quantityForPlate(plateId) : quantity);
      const plateLabel = (plateId: number | null) =>
        plateId == null
          ? ''
          : plates.find((p) => p.index === plateId)?.name || t('printModal.plateN', 'Plate {{n}}', { n: plateId });
      // The batch's targets: what is queued already, then what this Print sends.
      const targetsFor = (runs: Record<number, number>) =>
        Object.keys(runs)
          .map(Number)
          .sort((a, b) => a - b)
          .map((plateId, index) => ({
            plate_id: plateId,
            plate_name: plates.find((p) => p.index === plateId)?.name || null,
            quantity_target: runs[plateId],
            sort_order: index,
          }));
      const sending: Record<number, number> = {};
      for (const plateId of gridPlates) if (plateId != null) sending[plateId] = runsOf(plateId);
      const wanted = { ...altQueuedRuns, ...sending };
      const wantedRuns = Object.values(wanted).reduce((sum, runs) => sum + runs, 0);
      if (useAltPlateGrid && (Object.keys(wanted).length > 1 || wantedRuns > 1)) {
        if (run.batchId != null) {
          // The batch of an earlier Print takes the rest, unless it is gone
          // or closed (cancelled in the meantime): then a new one does.
          // Without the right to edit it the batch keeps its targets, and
          // the rest still joins it.
          try {
            const batch = await api.updateBatch(run.batchId, { plates: targetsFor(wanted) });
            if (batch.status !== 'active' && batch.status !== 'failed') run.batchId = null;
          } catch (error) {
            if (error instanceof ApiError && error.status === 404) run.batchId = null;
          }
        }
        const fresh = run.batchId == null ? targetsFor(sending) : [];
        if (fresh.length > 1 || fresh.some((target) => target.quantity_target > 1)) {
          try {
            // Named as for one file: after the job's name, whatever the order.
            const baseName = (archiveName || '').replace(/\.gcode\.3mf$/i, '').replace(/\.3mf$/i, '');
            const totalRuns = fresh.reduce((sum, target) => sum + target.quantity_target, 0);
            const batch = await api.createBatch({
              name: fresh.length > 1
                ? `${baseName || 'Batch'} · ${fresh.length} plates`
                : `${baseName || 'Batch'} ×${totalRuns}`,
              plates: fresh,
            });
            run.batchId = batch.id;
            run.batchIds.push(batch.id);
          } catch {
            // Non-fatal, as for one file: the jobs are queued ungrouped.
          }
        }
      }

      // ASAP jobs go to the top in the order they are sent, as for one file;
      // after a refusal, right behind the run's jobs as the queue stands now.
      const asap = scheduleOptions.scheduleType === 'asap';
      let asapInserted = 0;
      if (asap && run.itemIds.length > 0) {
        try {
          asapInserted = runAsapTail(await api.getQueue(undefined, 'pending'), run.itemIds, run.batchIds);
        } catch {
          // Behind nothing, then: the top of the queue.
        }
      }

      const queuedNow: Record<number, number> = {};
      const errors: string[] = [];
      let progress = 0;
      setSubmitProgress({ current: 0, total: gridPlates.length });
      for (const gridPlate of gridPlates) {
        const runs = runsOf(gridPlate);
        try {
          const item = await api.addToQueue({
            variants: candidates.map((c) => ({
              library_file_id: c.id,
              plate_id: gridPlate ?? candidatePlates[c.id] ?? null,
              filament_overrides: overridesForPlate(gridPlate),
              // The displayed value, always explicit: what the checkbox shows is what the backend applies (#3576).
              clears_plate: candidateClearsPlate[c.id] ?? !!c.clears_plate,
              external_spool_only: candidateIsExternal(c),
            })),
            plate_id: gridPlate ?? undefined,
            batch_id: useAltPlateGrid ? run.batchId ?? undefined : undefined,
            target_location: targetLocation,
            require_previous_success: scheduleOptions.requirePreviousSuccess,
            auto_off_after: scheduleOptions.autoOffAfter,
            gcode_injection: scheduleOptions.gcodeInjection,
            label: scheduleOptions.label ?? '',
            manual_start: needsReview || (scheduleOptions.scheduleType !== 'asap' && scheduleOptions.requireManualStart),
            scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
              ? new Date(scheduleOptions.scheduledTime).toISOString()
              : undefined,
            quantity: runs,
            ...(asap ? { insert_at_top: true, insert_position: asapInserted + 1 } : {}),
            ...printOptions,
            clears_plate: clearsPlatePayload,
            external_spool_only: externalSpoolPayload,
            project_id: projectId ?? undefined,
            cost_center_id: billingEnabled ? selectedCostCenterId : undefined,
          });
          if (asap) asapInserted += runs;
          run.itemIds.push(item.id);
          if (item.batch_id != null && !run.batchIds.includes(item.batch_id)) run.batchIds.push(item.batch_id);
          if (gridPlate != null) queuedNow[gridPlate] = runs;
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          const label = plateLabel(gridPlate);
          errors.push(label ? `${label}: ${message}` : message);
        }
        setSubmitProgress({ current: ++progress, total: gridPlates.length });
      }
      setIsSubmitting(false);

      if (errors.length === 0) {
        showToast(
          severalPlates
            ? t('queue.itemsQueued', { count: gridPlates.length })
            : t('printModal.variants.queued', { count: candidates.length }),
          'success',
        );
        queryClient.invalidateQueries({ queryKey: ['queue'] });
        onSuccess?.();
        onClose();
        return;
      }

      const succeeded = Object.keys(queuedNow).length;
      const queuedRuns = { ...altQueuedRuns, ...queuedNow };
      if (run.batchId != null) {
        // The batch lists what the run has queued, not plates the queue
        // refused: one left unqueued would read as owed for good. Nothing
        // queued at all leaves the batch with nothing to do.
        try {
          await api.updateBatch(
            run.batchId,
            Object.keys(queuedRuns).length > 0 ? { plates: targetsFor(queuedRuns) } : { status: 'cancelled' },
          );
        } catch {
          // Without the right to edit it, the batch keeps its targets.
        }
        if (Object.keys(queuedRuns).length === 0) run.batchId = null;
      }
      if (succeeded > 0) {
        setAltQueuedRuns(queuedRuns);
        // One plate left has no grid, so the Quantity field takes over: with
        // the number it had in the grid.
        const left = plates.filter((p) => !(p.index in queuedRuns));
        if (left.length === 1) setQuantity(runsOf(left[0].index));
        // The rest belongs to this run: switching to separate jobs now would
        // queue the plates already in again.
        setPartlyQueued(true);
        queryClient.invalidateQueries({ queryKey: ['queue'] });
        showToast(t('printModal.submitPartial', { succeeded, failed: errors.length }), 'error');
      } else {
        showToast(t('printModal.submitFailed', { error: errors[0] }), 'error');
      }
      return;
    }

    // Separate jobs (#3462): one ordinary queue item per listed file, files in
    // list order and the selected printers inside each, through the same
    // POST /queue/ the multi-plate fan-out below uses. Returns before that
    // fan-out, which is built around the dialog's one file (its batch, its
    // per-plate quantities and mappings).
    //
    // Each item carries only what is true of every file: printer or model,
    // schedule, options, cost centre. No ams_mapping and no filament_overrides:
    // the mapping and override panels describe the first file's filaments,
    // which are not the others'. Without a mapping the scheduler resolves one at
    // dispatch from the item's own 3MF and the printer's loaded trays
    // (`_ensure_ams_mapping`), as it already does for model-based items. Also
    // left out: estimated_cost (a display hint, the server prices each item
    // itself), skip_filament_check (the spool warning was never shown),
    // nozzle_rack_choice (picked against the first file's filament groups) and
    // batch_id (a batch belongs to one source file; quantity > 1 still makes
    // the server batch each file on its own).
    //
    // The first refused file stops the run: queueing the rest would put them
    // ahead of it, and stopping lets a resubmit carry on from that file
    // without queueing anything twice. What did go in leaves the list, so the
    // list is always exactly what is still to be queued.
    if (isSeparateJobs) {
      const printerIds = assignmentMode === 'printer' ? selectedPrinters : [null];
      // The stagger of the printer fan-out below, per file.
      const useStagger = assignmentMode === 'printer' && scheduleOptions.staggerEnabled && selectedPrinters.length > 1;
      const staggerBaseTime = useStagger
        ? (scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
          ? new Date(scheduleOptions.scheduledTime).getTime()
          : Date.now())
        : 0;
      const asap = scheduleOptions.scheduleType === 'asap';
      setSubmitProgress({ current: 0, total: candidates.length * printerIds.length });
      try {
        // The rest of a partly queued run goes in right behind the run's own
        // ASAP items as the queue stands now: since the refusal, items may have
        // been added, moved or started, and the count of positions taken would
        // then point somewhere else (#3471 review). The count is the fallback
        // when the queue can't be read.
        let asapInsertedBefore = asapPositionsTaken;
        if (asap && (runItemIds.length > 0 || runBatchIds.length > 0)) {
          try {
            const pending = await api.getQueue(undefined, 'pending');
            asapInsertedBefore = runAsapTail(pending, runItemIds, runBatchIds);
          } catch {
            // Keep the count.
          }
        }
        const outcome = await queueSeparateJobs({
          files: candidates,
          plateByFile: candidatePlates,
          printerIds,
          alreadyQueued: queuedPairs,
          asapInsertedBefore,
          quantity: effectiveQuantity,
          asap,
          buildItem: (file, plateId, printerId, printerIndex) => {
            const item: PrintQueueItemCreate = {
              library_file_id: file.id,
              plate_id: plateId,
              printer_id: assignmentMode === 'printer' ? printerId : null,
              target_model: assignmentMode === 'model' ? targetModel : null,
              extra_target_models: assignmentMode === 'model' && extraModels.length ? extraModels : undefined,
              target_location: assignmentMode === 'model' ? targetLocation : null,
              require_previous_success: scheduleOptions.requirePreviousSuccess,
              auto_off_after: scheduleOptions.autoOffAfter,
              gcode_injection: scheduleOptions.gcodeInjection,
              label: scheduleOptions.label ?? '',
              manual_start: needsReview || (scheduleOptions.scheduleType !== 'asap' && scheduleOptions.requireManualStart),
              scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                ? new Date(scheduleOptions.scheduledTime).toISOString()
                : undefined,
              ...printOptions,
              clears_plate: clearsPlatePayload,
              external_spool_only: externalSpoolPayload,
              project_id: projectId ?? undefined,
              cost_center_id: billingEnabled ? selectedCostCenterId : undefined,
              cleanup_library_after_dispatch: cleanupAfterDispatch,
            };
            if (useStagger) {
              const groupIndex = Math.floor(printerIndex / scheduleOptions.staggerGroupSize);
              if (groupIndex > 0) {
                const offsetMs = groupIndex * scheduleOptions.staggerIntervalMinutes * 60_000;
                item.scheduled_time = new Date(staggerBaseTime + offsetMs).toISOString();
              }
            }
            return item;
          },
          addToQueue: (data) => addToQueueMutation.mutateAsync(data),
          onProgress: (current, total) => setSubmitProgress({ current, total }),
        });

        setAsapPositionsTaken(outcome.asapInserted);
        const allItemIds = [...runItemIds, ...outcome.queuedItemIds];
        const allBatchIds = [...runBatchIds, ...outcome.queuedBatchIds];
        setRunItemIds(allItemIds);
        setRunBatchIds(allBatchIds);
        if (outcome.failure) {
          const allQueued = new Set([...queuedPairs, ...outcome.queuedPairs]);
          setQueuedPairs(allQueued);
          // What is in the queue: the files queued on every printer, and the
          // refused file itself when a printer took it, in this submit or an
          // earlier one, also on a printer that has been deselected since.
          const refusedId = outcome.failure.file.id;
          const refusedFileQueued = fileHasQueuedPair(allQueued, refusedId);
          const queuedIds = refusedFileQueued
            ? [...outcome.queuedFileIds, refusedId]
            : outcome.queuedFileIds;
          const queued = candidates.filter((c) => queuedIds.includes(c.id)).map((c) => c.filename);
          showToast(
            t('printModal.multiFile.failed', {
              filename: outcome.failure.file.filename,
              message: outcome.failure.message,
              queued: queued.length > 0 ? queued.join(', ') : t('common.none'),
            }),
            'error',
          );
          // Only files queued on every printer leave the list; the refused one
          // stays, even if a printer before the refusal took it.
          const remaining = candidates.filter((c) => !outcome.queuedFileIds.includes(c.id));
          setCandidates(remaining);
          // Any item in the queue makes this run partly queued, also one of
          // the refused file on an earlier printer.
          if (outcome.itemsCreated > 0) setPartlyQueued(true);
          // The opener keeps this if the dialog is closed now: without it the
          // same selection would open empty-handed and queue them again.
          if (allQueued.size > 0) {
            const remainingIds = remaining.map((c) => c.id);
            onSeparateJobsProgress?.({
              queuedPairs: [...allQueued],
              asapInserted: outcome.asapInserted,
              queuedItemIds: allItemIds,
              queuedBatchIds: allBatchIds,
              settings: {
                plateByFile: candidatePlates,
                assignmentMode,
                printerIds: selectedPrinters,
                targetModel,
                extraModels,
                targetLocation,
                quantity,
                printOptions,
                scheduleOptions,
                costCenterId: selectedCostCenterId,
              },
              queuedFileIds: (variantFiles ?? []).map((f) => f.id).filter((id) => !remainingIds.includes(id)),
              remainingFileIds: remainingIds,
            });
          }
          queryClient.invalidateQueries({ queryKey: ['queue'] });
          return;
        }

        // Nothing posted means every remaining pair was already queued (a
        // refusing printer deselected since): a success, but "0 items queued"
        // would say otherwise.
        if (outcome.itemsCreated > 0) await showQueuedToast(outcome.itemsCreated);
        queryClient.invalidateQueries({ queryKey: ['queue'] });
        onSuccess?.();
        onClose();
      } catch (error) {
        // queueSeparateJobs reports refusals itself; this is anything else.
        showToast(error instanceof Error ? error.message : String(error), 'error');
      } finally {
        setIsSubmitting(false);
      }
      return;
    }

    // Batch order (#342): a create submission that produces more than one run
    // from one source is pre-created as a batch carrying per-plate targets,
    // and its id is passed to each subsequent addToQueue call. The targets are
    // what make the order able to say a failed run is still owed — without
    // them the batch only knows what it happened to queue. Only for
    // single-target submissions; multi-printer fan-out keeps the old per-item
    // shape, where "how many" is answered by the printer count.
    const plateTargets = platesToQueue.map((plate, index) => {
      const plateIndex = plate ? plate.index : selectedPlate;
      return {
        plate_id: plateIndex,
        plate_name: plate ? (plate.name || null) : null,
        quantity_target: quantityForPlate(plateIndex),
        sort_order: index,
      };
    });
    const totalRuns = plateTargets.reduce((sum, target) => sum + target.quantity_target, 0);
    const shouldAutoBatch =
      mode === 'create'
      && (platesToQueue.length > 1 || totalRuns > 1)
      && (assignmentMode === 'model' || selectedPrinters.length === 1);
    let autoBatchId: number | null = null;
    if (shouldAutoBatch) {
      try {
        const baseName = (archiveName || '').replace(/\.gcode\.3mf$/i, '').replace(/\.3mf$/i, '');
        const batchName = platesToQueue.length > 1
          ? `${baseName || 'Batch'} · ${platesToQueue.length} plates`
          : `${baseName || 'Batch'} ×${totalRuns}`;
        const batch = await api.createBatch({
          name: batchName,
          archive_id: isLibraryFile ? undefined : archiveId,
          library_file_id: isLibraryFile ? libraryFileId : undefined,
          plates: plateTargets,
        });
        autoBatchId = batch.id;
      } catch {
        // Non-fatal: fall back to ungrouped items so the queue still works.
        // The server still creates a plain batch when quantity > 1, so the
        // queue grouping survives even when the order layer doesn't.
        autoBatchId = null;
      }
    }

    // ASAP items go to the top of the queue in the order this submit creates
    // them. One counter for the whole submit: positions are a single sequence
    // across every printer and model (#3200), so a per-printer counter would put
    // each printer's first item at position 1 and shuffle them.
    let asapInserted = 0;

    const applyAsapInsertion = (queueData: PrintQueueItemCreate, itemCount = 1) => {
      if (scheduleOptions.scheduleType !== 'asap') return;
      queueData.insert_at_top = true;
      queueData.insert_position = asapInserted + 1;
      asapInserted += itemCount;
    };

    // Common queue data for create and edit modes
    // One panel per plate when several are selected, one shared panel
    // otherwise -- the same split the AMS mappings use above.
    const rackChoiceForPlate = (plateId: number | null): Record<number, number> | undefined => {
      const choice = plateId != null && isMultiPlateSelection
        ? nozzleRackChoiceByPlate[plateId]
        : nozzleRackChoice;
      return choice && Object.keys(choice).length > 0 ? choice : undefined;
    };

    const getQueueData = (printerId: number | null, plateOverride?: number | null): PrintQueueItemCreate => {
      const plateId = plateOverride !== undefined ? plateOverride : selectedPlate;
      const plateEstimatedCost =
        plateId != null && isMultiPlateSelection ? estimatedCostsByPlate[plateId] ?? null : estimatedCost;
      return {
      printer_id: assignmentMode === 'printer' ? printerId : null,
      target_model: assignmentMode === 'model' ? targetModel : null,
      extra_target_models: assignmentMode === 'model' && extraModels.length ? extraModels : undefined,
      target_location: assignmentMode === 'model' ? targetLocation : null,
      filament_overrides: assignmentMode === 'model' ? overridesForPlate(plateId) : printerOverridesForPlate(printerId, plateId),
      // Use library_file_id for library files, archive_id for archives
      archive_id: isLibraryFile ? undefined : archiveId,
      library_file_id: isLibraryFile ? libraryFileId : undefined,
      require_previous_success: scheduleOptions.requirePreviousSuccess,
      auto_off_after: scheduleOptions.autoOffAfter,
      gcode_injection: scheduleOptions.gcodeInjection,
      label: scheduleOptions.label ?? '',
      manual_start: needsReview || (scheduleOptions.scheduleType !== 'asap' && scheduleOptions.requireManualStart),
      // When the user clicks "Print Anyway" on the frontend deficit warning,
      // persist that acknowledgement so the scheduler doesn't immediately
      // re-flag the item on its first dispatch tick (#1698-followup).
      skip_filament_check:
        (printerId != null && options?.acknowledgedPrinters?.includes(printerId)) ||
        (printerId != null && mappingSubstitutesMaterial(printerId, plateId, getMappingForPrinter(printerId, plateId)))
          ? true
          : undefined,
      ams_mapping: printerId ? getMappingForPrinter(printerId, plateId) : undefined,
      // Rack positions per filament group (#1784). Only sent in printer mode:
      // in model mode the target printer is not known yet, and the rack it
      // will be dispatched to cannot be validated against here. The dispatcher
      // assigns them itself in that case.
      nozzle_rack_choice: printerId ? rackChoiceForPlate(plateId) : undefined,
      plate_id: plateId,
      scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
        ? new Date(scheduleOptions.scheduledTime).toISOString()
        : undefined,
      ...printOptions,
      clears_plate: clearsPlatePayload,
      external_spool_only: externalSpoolPayload,
      project_id: projectId ?? undefined,
      cost_center_id: billingEnabled ? selectedCostCenterId : undefined,
      estimated_cost: billingEnabled && selectedCostCenterId != null ? plateEstimatedCost : undefined,
      batch_id: autoBatchId ?? undefined,
      cleanup_library_after_dispatch: cleanupAfterDispatch,
      };
    };

    // Model-based assignment
    if (assignmentMode === 'model') {
      let progressCounter = 0;
      for (const plate of platesToQueue) {
        progressCounter++;
        setSubmitProgress({ current: progressCounter, total: totalCount });
        const plateId = plate ? plate.index : selectedPlate;

        try {
          if (mode === 'edit-queue-item' && !plate) {
            // Edit mode - update with target_model (only for single plate)
            const updateData: PrintQueueItemUpdate = {
              printer_id: null,
              target_model: targetModel,
              extra_target_models: extraModels,
              target_location: targetLocation,
              filament_overrides: filamentOverridesArray || null,
              require_previous_success: scheduleOptions.requirePreviousSuccess,
              auto_off_after: scheduleOptions.autoOffAfter,
              gcode_injection: scheduleOptions.gcodeInjection,
              label: scheduleOptions.label ?? '',
              manual_start: editManualStart,
              ams_mapping: undefined,
              plate_id: plateId,
              scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                ? new Date(scheduleOptions.scheduledTime).toISOString()
                : null,
              ...printOptions,
              cost_center_id: editCostCenterId,
              estimated_cost: billingEnabled && selectedCostCenterId != null ? estimatedCost : undefined,
            };
            if (hasEditingVariants) {
              delete updateData.clears_plate;
              delete updateData.external_spool_only;
            }
            await updateQueueMutation.mutateAsync(updateData);
          } else {
            // Add-to-queue mode with model-based assignment
            const queueData = getQueueData(null, plateId);
            const plateQuantity = quantityForPlate(plateId);
            if (plateQuantity > 1) queueData.quantity = plateQuantity;
            applyAsapInsertion(queueData, plateQuantity);
            await addToQueueMutation.mutateAsync(queueData);
          }
          results.success++;
        } catch (error) {
          results.failed++;
          const plateName = plate ? (plate.name || t('printModal.plateN', 'Plate {{n}}', { n: plate.index })) : '';
          results.errors.push(plateName ? `${plateName}: ${(error as Error).message}` : (error as Error).message);
        }
      }
    } else {
      // Printer-based assignment: loop through plates × printers
      // Compute stagger base time once before the loop
      const useStagger = scheduleOptions.staggerEnabled
        && !isEditing
        && selectedPrinters.length > 1;
      const staggerBaseTime = useStagger
        ? (scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
          ? new Date(scheduleOptions.scheduledTime).getTime()
          : Date.now())
        : 0;

      let progressCounter = 0;
      for (const plate of platesToQueue) {
        const plateId = plate ? plate.index : selectedPlate;

        for (let i = 0; i < selectedPrinters.length; i++) {
          const printerId = selectedPrinters[i];
          progressCounter++;
          setSubmitProgress({ current: progressCounter, total: totalCount });

          try {
            if (isEditing && progressCounter === 1) {
              // Edit mode - update the original queue item for the first entry
              const printerMapping = getMappingForPrinter(printerId, plateId);
              const updateData: PrintQueueItemUpdate = {
                printer_id: printerId,
                target_model: null,
                target_location: null,
                // null, not undefined: omitting the field left a model job's
                // overrides on the row after it moved to a printer, whatever the
                // user did with them here (#3133).
                filament_overrides: printerOverridesForPlate(printerId, plateId) ?? null,
                require_previous_success: scheduleOptions.requirePreviousSuccess,
                auto_off_after: scheduleOptions.autoOffAfter,
                gcode_injection: scheduleOptions.gcodeInjection,
                label: scheduleOptions.label ?? '',
                manual_start: editManualStart,
                ams_mapping: printerMapping,
                // Only ever set here, never cleared: an earlier "Print Anyway"
                // stays acknowledged across an edit on the same printer. On
                // another printer the backend drops it unless sent here.
                skip_filament_check: mappingSubstitutesMaterial(printerId, plateId, printerMapping) ? true : undefined,
                // null, not undefined: an operator who cleared their picks
                // means "assign these again", and undefined would leave the
                // stale ones on the row (#1784).
                nozzle_rack_choice: rackChoiceForPlate(plateId) ?? null,
                plate_id: plateId,
                scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                  ? new Date(scheduleOptions.scheduledTime).toISOString()
                  : null,
                ...printOptions,
                cost_center_id: editCostCenterId,
                estimated_cost: billingEnabled && selectedCostCenterId != null
                  ? (plateId != null && isMultiPlateSelection
                    ? estimatedCostsByPlate[plateId] ?? null
                    : estimatedCost)
                  : undefined,
              };
              if (hasEditingVariants) {
                delete updateData.clears_plate;
                delete updateData.external_spool_only;
              }
              await updateQueueMutation.mutateAsync(updateData);
            } else {
              // New print mode, staggered print, or edit mode with additional entries
              const queueData = getQueueData(printerId, plateId);
              const plateQuantity = quantityForPlate(plateId);
              if (plateQuantity > 1) queueData.quantity = plateQuantity;
              applyAsapInsertion(queueData, plateQuantity);
              // Apply stagger offset for groups after the first
              if (useStagger) {
                const groupIndex = Math.floor(i / scheduleOptions.staggerGroupSize);
                if (groupIndex > 0) {
                  const offsetMs = groupIndex * scheduleOptions.staggerIntervalMinutes * 60_000;
                  queueData.scheduled_time = new Date(staggerBaseTime + offsetMs).toISOString();
                }
                // Group 0 with ASAP: no scheduled_time (start immediately)
                // Group 0 with scheduled: keeps the scheduled_time from getQueueData
              }
              await addToQueueMutation.mutateAsync(queueData);
            }
            results.success++;
          } catch (error) {
            results.failed++;
            const printerName = printers?.find(p => p.id === printerId)?.name || t('printModal.printerN', { id: printerId });
            const plateName = plate ? (plate.name || t('printModal.plateN', 'Plate {{n}}', { n: plate.index })) : '';
            const label = plateName ? `${printerName} (${plateName})` : printerName;
            results.errors.push(`${label}: ${(error as Error).message}`);
          }
        }
      }
    }

    setIsSubmitting(false);

    // Show result toast
    if (results.failed === 0) {
      if (isEditing) {
        if (mode === 'edit-queue-item') {
          showToast(t('printModal.queueItemUpdated'));
        }
      } else {
        await showQueuedToast(results.success);
      }
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      onSuccess?.();
      onClose();
    } else if (results.success === 0) {
      showToast(t('printModal.submitFailed', { error: results.errors[0] }), 'error');
    } else {
      showToast(t('printModal.submitPartial', { succeeded: results.success, failed: results.failed }), 'error');
      queryClient.invalidateQueries({ queryKey: ['queue'] });
    }
  };

  const isPending = isSubmitting || updateQueueMutation.isPending;

  // A single-printer AMS job must wait for the printer's live status before it
  // can resolve the filament mapping. Submitting mid-load matched against zero
  // known trays and serialized an all-[-1] mapping, which dispatched the print
  // to the empty external feed (#2589). Separate jobs send no mapping at all
  // (the scheduler maps each against its own file at dispatch), so they have
  // nothing to wait for.
  const waitingForAmsStatus =
    !isSeparateJobs && assignmentMode === 'printer' && selectedPrinters.length === 1 && printerStatusLoading;

  // Filaments the file needs that the user's group may not print with (#3522).
  // The server refuses the job (403) on the file's filaments with the job's
  // overrides applied (`judgedFilaments`, as the scheduler applies them), so
  // this reads the plate's requirements, or each selected plate's, with the
  // overrides the job will be sent with (`sentOverrides`). The mapping panels are
  // handed these same lists for their banner, so a disabled Print always has
  // its reason on screen. Separate jobs skip it, as the spool check does: these
  // are the first file's filaments only, and the server judges each job by its
  // own file.
  const blockedFilamentsSinglePlate = useMemo(
    () =>
      blockedFilamentNames(
        judgedFilaments(effectiveFilamentReqs?.filaments, sentOverrides(effectiveFilamentReqs)),
        filamentPolicies,
      ),
    [effectiveFilamentReqs, sentOverrides, filamentPolicies],
  );
  const blockedFilamentsByPlate = useMemo(() => {
    const byPlate = new Map<number, string[]>();
    for (const [plateId, reqs] of perPlateReqs) {
      byPlate.set(plateId, blockedFilamentNames(judgedFilaments(reqs.filaments, sentOverrides(reqs)), filamentPolicies));
    }
    return byPlate;
  }, [perPlateReqs, sentOverrides, filamentPolicies]);
  const blockedFileFilaments = useMemo(() => {
    if (isSeparateJobs) return [];
    if (!isMultiPlateSelection) return blockedFilamentsSinglePlate;
    return [...new Set([...blockedFilamentsByPlate.values()].flat())];
  }, [isSeparateJobs, isMultiPlateSelection, blockedFilamentsSinglePlate, blockedFilamentsByPlate]);

  const canSubmit = useMemo(() => {
    if (isPending) return false;

    // Billing requires a server-authorized cost center. Wait for the query and
    // keep submission disabled when the user has no printable center, rather
    // than letting the API fail with an unexplained 400.
    if (billingEnabled && (loadingCostCenters || (selectedCostCenter == null && !keepsItemCostCenter))) return false;
    if (addsJobsOnItemCostCenter) return false;

    // Need valid printer/model selection
    if (assignmentMode === 'printer' && selectedPrinters.length === 0) return false;
    // Both are about the single-model case. A cross-model job has no one target
    // model, and each candidate is gated against its own by the backend (#671).
    if (!isCrossModel && assignmentMode === 'model' && !targetModel) return false;
    // Cross-model mismatch cannot be queued (#2578); separate jobs per file.
    if (!isMultiFile && assignmentMode === 'model' && !isGcodeCompatible(slicedForModel, targetModel)) return false;
    if (separateJobsIncompatible.length > 0) return false;
    if (printersIncompatible.length > 0) return false;
    // Each listed file's plate comes from the list, in either mode.
    if (isMultiFile && !candidatePlatesReady) return false;

    // For multi-plate files, need at least one plate selected. Separate jobs
    // take each file's plate from the candidate list, not from this selection.
    if (!isSeparateJobs && isMultiPlate && selectedPlates.size === 0) return false;

    // Every selected plate has to have answered before we can queue it: a plate
    // still in flight would be sent with no mapping and no overrides, and one that
    // failed to load cannot be mapped at all. Deselect the failing plate to queue
    // the rest — the banner above says which state we are in.
    if (perPlateReqsPending || perPlateReqsFailed) return false;

    // The printer's live status first (#2589, see waitingForAmsStatus).
    if (waitingForAmsStatus) return false;

    // Saves the round-trip to a 403 (#3522); the banner says which filament.
    if (blockedFileFilaments.length > 0) return false;

    return true;
  }, [
    blockedFileFilaments,
    selectedPrinters.length,
    assignmentMode,
    targetModel,
    slicedForModel,
    isMultiPlate,
    selectedPlates.size,
    isPending,
    perPlateReqsPending,
    perPlateReqsFailed,
    waitingForAmsStatus,
    isCrossModel,
    isMultiFile,
    isSeparateJobs,
    separateJobsIncompatible,
    printersIncompatible,
    candidatePlatesReady,
    billingEnabled,
    loadingCostCenters,
    selectedCostCenter,
    keepsItemCostCenter,
    addsJobsOnItemCostCenter,
  ]);

  // Quantity only applies for single-printer or model-based assignment (not multi-printer)
  const effectiveQuantity = (assignmentMode === 'printer' && selectedPrinters.length > 1) ? 1 : quantity;

  // On a multi-plate file the per-plate steppers own the quantity and the
  // global field is hidden (#342) — the reporter's case is "plate 1 once,
  // plate 2 twice", which one shared number cannot express. Single-plate
  // files, and edit mode, keep the single field exactly as before.
  // Several files are excluded, alternatives and separate jobs alike: their
  // plate choice is per candidate and lives in VariantCandidates, so there are
  // no per-plate steppers to own the number and the global Quantity field
  // below is the only one there is (#3101).
  // Versions sharing the plate grid (#3812) have its steppers, as one file.
  // The grid of an alternatives job no longer offers the plates it queued
  // (#3812); with one left there is no grid, and the Quantity field shows.
  const offeredPlates = plates.filter((p) => !(p.index in altQueuedRuns));

  const usePerPlateQuantities =
    mode === 'create' && (!isMultiFile || useAltPlateGrid) && isMultiPlate && offeredPlates.length > 1;

  /** Runs to queue for one plate. `null` = the single-plate / whole-file case. */
  const quantityForPlate = (plateIndex: number | null): number => {
    if (!usePerPlateQuantities || plateIndex == null) return effectiveQuantity;
    // Multi-printer fan-out already means one copy per printer; multiplying by
    // a per-plate count on top would silently produce plates × printers × n.
    if (assignmentMode === 'printer' && selectedPrinters.length > 1) return 1;
    return Math.max(1, plateQuantities[plateIndex] ?? 1);
  };

  // Clear gcode_injection if the admin removes all snippets while the modal
  // is open — the checkbox itself hides via hasGcodeSnippets in
  // ScheduleOptions, but the boolean would otherwise stay true and ship to
  // the API. The previous gate also reset the flag whenever effectiveQuantity
  // dropped to <= 1, which silently un-ticked the checkbox on every single-
  // print create flow (#1852). The scheduler reads item.gcode_injection per
  // queue item regardless of batch size, so there's no underlying reason for
  // the quantity-1 case to be blocked.
  useEffect(() => {
    if (mode === 'create' && scheduleOptions.gcodeInjection && !hasGcodeSnippets(settings)) {
      setScheduleOptions((opts) => ({ ...opts, gcodeInjection: false }));
    }
  }, [mode, settings, scheduleOptions.gcodeInjection]);

  // Modal title and action button text based on mode
  const getModalConfig = () => {
    if (!isEditing) {
      return {
        title: t('common.print'),
        icon: Printer,
        submitText: t('common.print'),
        submitIcon: Printer,
        loadingText: submitProgress.total > 1
          ? t('queue.addingProgress', { current: submitProgress.current, total: submitProgress.total })
          : t('queue.adding'),
      };
    }
    // edit-queue-item mode
    return {
      title: t('queue.editQueueItem'),
      icon: Pencil,
      submitText: t('common.save'),
      submitIcon: Pencil,
      loadingText: submitProgress.total > 1
        ? t('queue.savingProgress', { current: submitProgress.current, total: submitProgress.total })
        : t('common.saving'),
    };
  };

  const modalConfig = getModalConfig();
  const TitleIcon = modalConfig.icon;
  const SubmitIcon = modalConfig.submitIcon;

  // Show filament mapping when:
  // - Single printer selected
  // - For archives: plate is selected (for multi-plate) or not required (single-plate)
  // - For library files: always show (no plate selection)
  // Never for separate jobs: the panel maps the first file's filaments, and
  // each job is mapped against its own file at dispatch.
  const showFilamentMapping = !isSeparateJobs && effectivePrinterId && selectedPlates.size <= 1 && (
    isLibraryFile || (isMultiPlate ? selectedPlate !== null : true)
  );

  useEffect(() => {
    if (!showFilamentMapping || archiveDataMissing || selectedPrinters.length !== 1) {
      setEstimatedCost(null);
    }
  }, [archiveDataMissing, selectedPrinters.length, showFilamentMapping]);

  // Several plates on one printer: one mapping panel per plate, each mapping only
  // the slots its own plate prints. Multi-printer fan-out would be a panel per
  // plate *per printer*, so those items ship without a mapping and the scheduler
  // computes one per plate when it picks the printer.
  const showPerPlateFilamentMapping =
    !isSeparateJobs && !!effectivePrinterId && isMultiPlateSelection && selectedPrinters.length === 1;
  // The two FilamentMapping render sites below, decided once: whether a panel
  // is on screen is also whether a blocked filament already has its banner
  // there (#3522).
  const singleMappingPanelShown = !!showFilamentMapping && !archiveDataMissing && selectedPrinters.length === 1;
  // A reopened job keeps its forced colour on a slot still on the tray it was
  // saved with (`chosenTray` in handleSubmit), so that slot waits for the
  // colour just like one the dialog filled itself (#3711).
  const keptForcedSlots = useMemo(() => {
    if (mode !== 'edit-queue-item' || !singleMappingPanelShown || isMultiPlateSelection || effectivePrinterId == null) {
      return [];
    }
    if (sharedMappingPrinterId !== null && sharedMappingPrinterId !== effectivePrinterId) return [];
    return (queueItem?.filament_overrides ?? [])
      .filter((o) => o.force_color_match === true)
      .map((o) => o.slot_id)
      .filter((slotId) => {
        const tray = manualMappings[slotId];
        return tray != null && openedWithTray(effectivePrinterId, selectedPlate, slotId) === tray;
      });
    // openedWithTray reads only mode, queueItem and initialPlateId.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, singleMappingPanelShown, isMultiPlateSelection, effectivePrinterId, sharedMappingPrinterId, queueItem, manualMappings, selectedPlate, initialPlateId]);
  const perPlateMappingPanelsShown = showPerPlateFilamentMapping && !archiveDataMissing;
  const mappingPanelShown = singleMappingPanelShown || perPlateMappingPanelsShown;

  // Model mode has no printer and so no trays to map onto; what it offers instead
  // is the filament each slot must be printed in, which the scheduler matches
  // against whatever printer of the model it picks. Needs the model's loaded
  // filaments to offer as alternatives.
  // Cross-model items have no targetModel by design — their candidates each
  // carry their own — so gate on having somewhere to source choices from.
  // Separate jobs send no overrides: the slots listed are the first file's.
  const showFilamentOverride =
    assignmentMode === 'model'
    && !isSeparateJobs
    && (isCrossModel || !!targetModel)
    && (((effectiveAvailableFilaments?.length ?? 0) > 0) || (inventoryEnabled && inventoryFilaments.length > 0));

  // Only once the settings are known: before that the box would flash unchecked and enabled.
  // Not for a user who may not read the inventory: the box would offer colours
  // the dialog cannot list for them.
  const inventoryOption = !settings || !canReadInventory
    ? undefined
    : {
        checked: inventoryEnabled,
        disabled: !canChangeSettings || inventoryColoursMutation.isPending,
        title: canChangeSettings
          ? undefined
          : t('printModal.showInventoryColoursNoPermission', 'Only users who may change settings can switch this.'),
        onChange: (value: boolean) => inventoryColoursMutation.mutate(value),
      };

  // Total grams needed per inventory entry: every selected plate x its copies,
  // over all slots that picked the same entry, so two slots (or plates) drawing
  // on one stock are warned about together (#3590).
  const inventoryDemand: Record<string, number> = {};
  if (showFilamentOverride) {
    const sources: Array<{ reqs: FilamentReqsData | undefined; copies: number }> = isMultiPlateSelection
      ? selectedPlateIds.map((plateId) => ({ reqs: perPlateReqs.get(plateId), copies: quantityForPlate(plateId) }))
      : [{ reqs: effectiveFilamentReqs, copies: effectiveQuantity }];
    for (const { reqs, copies } of sources) {
      for (const req of reqs?.filaments ?? []) {
        const picked = filamentOverrides[req.slot_id];
        if (!picked) continue;
        // By design a loaded row counts against its matching inventory entry too:
        // the loaded spool is part of that stock (#3590). A stored variant matches exactly.
        const entry = findStoredMatch(inventoryFilaments, picked);
        if (!entry) continue;
        const key = `${entry.type}|${entry.color}|${entry.tray_info_idx}`;
        inventoryDemand[key] = (inventoryDemand[key] ?? 0) + req.used_grams * copies;
      }
    }
  }

  // Gate for the Nozzle Offset Calibration toggle (#1682): two-nozzle
  // printers and the H3C / P3C (#3886). Model-based assignment goes by the
  // model; printer mode also by the `nozzle_count` detected from MQTT.
  const showDualNozzleOptions = useMemo(() => {
    if (assignmentMode === 'model') return supportsNozzleOffsetCali(targetModel);
    if (!printers || selectedPrinters.length === 0) return false;
    return selectedPrinters.some(id => {
      const printer = printers.find(p => p.id === id);
      return !!printer && supportsNozzleOffsetCali(printer.model, printer.nozzle_count);
    });
  }, [assignmentMode, targetModel, printers, selectedPrinters]);

  return (
    <div
      className="fixed inset-0 bg-black/70 flex items-center justify-center z-50 p-4"
      onClick={isSubmitting ? undefined : onClose}
    >
      {/* 4xl rather than the 2xl this was: the filament rows carry the most
          horizontal content in the dialog — a required name, a nozzle picker on
          rack machines, and an AMS slot dropdown naming type, colour and
          remaining weight — and anything narrower truncated the name to
          "Bamb..." (#1784). 4xl is 896px, so it still fits a 1024-wide laptop
          with the surrounding padding, and `w-full` keeps it fluid below that. */}
      <Card
        className="w-full max-w-4xl max-h-[90vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <CardContent className="p-0">
          {/* Header */}
          <div className="flex items-center justify-between p-4 border-b border-bambu-dark-tertiary">
            <div className="flex items-center gap-2">
              <TitleIcon className="w-5 h-5 text-bambu-green" />
              <h2 className="text-lg font-semibold text-white">{modalConfig.title}</h2>
            </div>
            <Button variant="ghost" size="sm" onClick={onClose} disabled={isSubmitting}>
              <X className="w-5 h-5" />
            </Button>
          </div>

          <form onSubmit={handleSubmit} className="p-4 space-y-4">
            {/* Archive name */}
            <p className="text-sm text-bambu-gray">
              <span className="block text-bambu-gray mb-1">{t('printModal.printJob')}</span>
              <span className="text-white font-medium truncate block">{archiveName}</span>
            </p>

            {/* Build-plate badge for the selected (or sole) plate — surfaced
                early so the user knows which plate to mount before scheduling
                (#1281). PlateSelector renders its own per-plate badges for
                multi-plate files; this badge covers the single-plate case and
                the multi-plate case where exactly one plate is selected.
                Not for separate jobs: it would name the first file's plate. */}
            {(() => {
              if (isSeparateJobs || !plates.length) return null;
              const target = selectedPlate != null
                ? plates.find(p => p.index === selectedPlate)
                : plates[0];
              const bed = getBedTypeInfo(target?.bed_type);
              if (!bed) return null;
              return (
                <p className="flex items-center gap-1.5 text-xs text-bambu-gray -mt-2" title={bed.label}>
                  <img src={bed.icon} alt="" className="w-4 h-4 object-contain flex-shrink-0" />
                  <span className="truncate">{bed.label}</span>
                </p>
              );
            })()}

            {/* Plate selection - first so users know filament requirements before
                selecting printers. Cross-model has no use for it: the plate is
                chosen per candidate in the list below, and this selector's own
                choice never reached the request — it only decided which plate
                the filament panel described (#3101). Separate jobs likewise.
                Unless every version holds the same plates (#3812): they share
                this grid, the plates of the file the dialog opened with. */}
            {(!isMultiFile || useAltPlateGrid) && (
              <PlateSelector
                plates={offeredPlates}
                isMultiPlate={isMultiPlate}
                selectedPlates={selectedPlates}
                onToggle={(plateIndex) => {
                  setSelectedPlates(prev => {
                    const next = new Set(prev);
                    if (!isEditing) {
                      // Multi-select: toggle the plate
                      if (next.has(plateIndex)) {
                        next.delete(plateIndex);
                      } else {
                        next.add(plateIndex);
                      }
                    } else {
                      // Single-select: replace selection
                      next.clear();
                      next.add(plateIndex);
                    }
                    return next;
                  });
                }}
                onSelectAll={!isEditing ? () => setSelectedPlates(new Set(offeredPlates.map(p => p.index))) : undefined}
                onDeselectAll={!isEditing ? () => setSelectedPlates(new Set()) : undefined}
                multiSelect={!isEditing}
                quantities={usePerPlateQuantities ? plateQuantities : undefined}
                onQuantityChange={usePerPlateQuantities
                  ? (plateIndex, value) => setPlateQuantities(prev => ({ ...prev, [plateIndex]: value }))
                  : undefined}
              />
            )}

            {/* What the marked files become (#3462). Only for a selection made
                in the File Manager: a version group is one job sliced for
                different printers, for which only alternatives make sense.
                Its hint, or why Alternatives is blocked, is the one
                explanation of the mode, so the list below shows none. */}
            {showModeToggle && (
              <MultiFileModeToggle
                value={multiFileMode}
                onChange={handleMultiFileModeChange}
                blockedModel={duplicateModel(candidates)}
                disabled={isPending}
              />
            )}

            {/* Cross-model alternatives (#671) replace the printer picker entirely:
                the user already answered "which printer" by choosing these files,
                and the remaining question is only which they'd rather have.
                Separate jobs use the same list for their queue order and keep
                the printer picker below. */}
            {isMultiFile && (
              <VariantCandidates
                candidates={candidates}
                onReorder={setCandidates}
                plateByFile={candidatePlates}
                hidePlatePickers={useAltPlateGrid}
                onPlateChange={(fileId, plateId) =>
                  setCandidatePlates((prev) => ({ ...prev, [fileId]: plateId }))
                }
                onPlatesReadyChange={setCandidatePlatesReady}
                clearsPlateByFile={candidateClearsPlate}
                canSetClearsPlate={canSetClearsPlate}
                onClearsPlateChange={
                  isSeparateJobs
                    ? undefined
                    : (fileId, value) => setCandidateClearsPlate((prev) => ({ ...prev, [fileId]: value }))
                }
                externalSpoolByFile={candidateExternalSpool}
                onExternalSpoolChange={
                  isSeparateJobs
                    ? undefined
                    : (fileId, value) => setCandidateExternalSpool((prev) => ({ ...prev, [fileId]: value }))
                }
                title={isSeparateJobs ? t('printModal.multiFile.orderTitle') : undefined}
                help={showModeToggle ? '' : isSeparateJobs ? t('printModal.multiFile.separateHint') : undefined}
              />
            )}

            {hasEditingVariants && (
              <VariantCandidates
                candidates={editingVariants}
                readOnly
                readOnlyNote={t('printModal.variants.editNote')}
                onReorder={() => {}}
                plateByFile={{}}
                onPlateChange={() => {}}
              />
            )}

            {/* Printer selection with per-printer mapping — hidden when printer is pre-selected via props */}
            {!isCrossModel && !hasEditingVariants && !initialSelectedPrinterIds?.length && (
              <PrinterSelector
                printers={printers || []}
                selectedPrinterIds={selectedPrinters}
                onMultiSelect={setSelectedPrinters}
                isLoading={loadingPrinters}
                allowMultiple={true}
                showInactive={mode === 'edit-queue-item'}
                disableBusy={false}
                printerMappingResults={multiPrinterMapping.printerResults}
                // The per-printer tray editor inside the selector maps one filament
                // list onto each printer. Several plates have several lists, and a
                // fan-out across printers ships no mapping at all (the scheduler maps
                // each plate against the printer it picks), so the editor would be
                // collecting tray choices it then throws away. Withhold its input.
                // Separate jobs alike: those are the first file's filaments, and
                // every job ships without a mapping.
                filamentReqs={isMultiPlateSelection || isSeparateJobs ? undefined : mappingFilamentReqs}
                onAutoConfigurePrinter={multiPrinterMapping.autoConfigurePrinter}
                onUpdatePrinterConfig={multiPrinterMapping.updatePrinterConfig}
                assignmentMode={assignmentMode}
                onAssignmentModeChange={setAssignmentMode}
                targetModel={targetModel}
                onTargetModelChange={setTargetModel}
                extraModels={extraModels}
                onExtraModelsChange={setExtraModels}
                targetLocation={targetLocation}
                onTargetLocationChange={setTargetLocation}
                slicedForModel={selectorModel}
              />
            )}

            {/* "Any X" for separate jobs: each file is gated on its own (#2578),
                and the backend would refuse these one by one. */}
            {separateJobsIncompatible.length > 0 && (
              <div className="p-3 mb-2 bg-red-50 dark:bg-red-500/10 border border-red-300 dark:border-red-500/30 rounded-lg flex items-center gap-2">
                <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 flex-shrink-0" />
                <span className="text-sm text-red-700 dark:text-red-400">
                  {t('printModal.multiFile.incompatible', {
                    model: targetModel,
                    files: separateJobsIncompatible.map((f) => f.filename).join(', '),
                  })}
                </span>
              </div>
            )}

            {/* Filament override - shown in model mode when filament requirements are available */}
            {showFilamentOverride && !isMultiPlateSelection && effectiveFilamentReqs && (
              <FilamentOverride
                filamentReqs={effectiveFilamentReqs}
                availableFilaments={effectiveAvailableFilaments ?? []}
                inventoryFilaments={inventoryFilaments}
                quantity={effectiveQuantity}
                inventoryDemand={inventoryDemand}
                inventoryEnabled={inventoryEnabled}
                inventoryOption={inventoryOption}
                overrides={filamentOverrides}
                onChange={setFilamentOverrides}
                forceColorMatch={forceColorMatch}
                onForceColorMatchChange={handleForceColorMatchChange}
                onAutoForceColorRelease={releaseAutoForceColor}
                approvedColors={approvedColors}
                onApprovedColorsChange={handleApprovedColorsChange}
              />
            )}

            {/* Filament override, one panel per selected plate. `effectiveFilamentReqs`
                is keyed on `selectedPlate`, which is null as soon as two plates are
                picked, so a multi-plate selection used to render this panel from
                whatever the whole-file query had left in the cache — the union of every
                plate's filaments, or nothing at all once the plates query was warm and
                the whole-file query therefore never ran, which is why the section
                vanished on the second open of the dialog (#2552). */}
            {showFilamentOverride && isMultiPlateSelection && selectedPlateIds.map((plateId) => {
              const plate = plates.find((p) => p.index === plateId);
              const plateReqs = perPlateReqs.get(plateId);
              if (!plateReqs) return null;
              // The checkbox and hint go in the first panel that actually renders.
              const isFirstPanel = selectedPlateIds.find((id) => perPlateReqs.has(id)) === plateId;
              return (
                <FilamentOverride
                  key={plateId}
                  plateLabel={plate?.name || t('printModal.plateN', 'Plate {{n}}', { n: plateId })}
                  showHint={isFirstPanel}
                  filamentReqs={plateReqs}
                  // `?? []` is deliberate: the list can be undefined while the panel shows from inventory alone.
                  availableFilaments={effectiveAvailableFilaments ?? []}
                  inventoryFilaments={inventoryFilaments}
                  quantity={quantityForPlate(plateId)}
                  inventoryDemand={inventoryDemand}
                  inventoryEnabled={inventoryEnabled}
                  inventoryOption={inventoryOption}
                  overrides={filamentOverrides}
                  onChange={setFilamentOverrides}
                  forceColorMatch={forceColorMatch}
                  onForceColorMatchChange={handleForceColorMatchChange}
                  onAutoForceColorRelease={releaseAutoForceColor}
                  approvedColors={approvedColors}
                  onApprovedColorsChange={handleApprovedColorsChange}
                />
              );
            })}

            {/* A picked printer that can't run the file: refused (#3843) */}
            {printersIncompatible.map((p) => (
              <div
                key={p.name + p.model}
                className="p-3 mb-2 bg-red-50 dark:bg-red-500/10 border border-red-300 dark:border-red-500/30 rounded-lg flex items-center gap-2"
              >
                <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 flex-shrink-0" />
                <span className="text-sm text-red-700 dark:text-red-400">
                  {p.files.length > 0
                    ? t('printModal.multiFile.incompatible', { model: p.model, files: p.files.join(', ') })
                    : t('printModal.printerIncompatible', { sliced: slicedForModel, name: p.name, model: p.model })}
                </span>
              </div>
            ))}

            {/* Compatibility warning when sliced model doesn't match selected printer
                but its G-code runs there (the X1/P1 family) */}
            {!isSeparateJobs && slicedForModel && assignmentMode === 'printer' && selectedPrinters.length === 1 && printersIncompatible.length === 0 && (() => {
              const selectedPrinter = printers?.find(p => p.id === selectedPrinters[0]);
              if (selectedPrinter && selectedPrinter.model && slicedForModel !== selectedPrinter.model) {
                return (
                  <div className="p-3 mb-2 bg-yellow-50 dark:bg-yellow-500/10 border border-yellow-300 dark:border-yellow-500/30 rounded-lg flex items-center gap-2">
                    <AlertTriangle className="w-4 h-4 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
                    <span className="text-sm text-yellow-700 dark:text-yellow-400">
                      {t('printModal.slicedForOtherModel', { sliced: slicedForModel, model: selectedPrinter.model })}
                    </span>
                  </div>
                );
              }
              return null;
            })()}

            {/* The same warning for separate jobs, naming each file that was
                sliced for another model. Every selected printer gets every
                file, so there is one line per model among them; with mixed
                files the picker shows all printers unfiltered. A warning, not
                a block, as for one file. */}
            {isSeparateJobs && assignmentMode === 'printer' && (() => {
              const printerModels = new Set(
                selectedPrinters
                  .map((id) => printers?.find((p) => p.id === id)?.model)
                  .filter((model): model is string => !!model),
              );
              return [...printerModels].map((printerModel) => {
                // The files it can't run are named in red above.
                const mismatched = filesNotSlicedFor(candidates, printerModel).filter((f) =>
                  isGcodeCompatible(f.sliced_for_model, printerModel),
                );
                if (mismatched.length === 0) return null;
                return (
                  <div
                    key={printerModel}
                    className="p-3 mb-2 bg-yellow-50 dark:bg-yellow-500/10 border border-yellow-300 dark:border-yellow-500/30 rounded-lg flex items-center gap-2"
                  >
                    <AlertTriangle className="w-4 h-4 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
                    <span className="text-sm text-yellow-700 dark:text-yellow-400">
                      {t('printModal.multiFile.notSlicedFor', {
                        model: printerModel,
                        files: mismatched.map((f) => f.filename).join(', '),
                      })}
                    </span>
                  </div>
                );
              });
            })()}

            {/* Warning when archive data couldn't be loaded */}
            {archiveDataMissing && (
              <div className="flex items-start gap-2 p-3 mb-2 bg-orange-50 dark:bg-orange-500/10 border border-orange-300 dark:border-orange-500/30 rounded-lg text-sm">
                <AlertCircle className="w-4 h-4 text-orange-600 dark:text-orange-400 mt-0.5 flex-shrink-0" />
                <p className="text-orange-700 dark:text-orange-400">
                  {t('printModal.archiveDataUnavailable')}
                </p>
              </div>
            )}

            {/* A selected plate whose filaments could not be read cannot be mapped and
                cannot carry its forced colours, so it is not queued silently — say so
                and hold the button until the plate is deselected. */}
            {perPlateReqsFailed && (
              <div className="flex items-start gap-2 p-3 mb-2 bg-orange-50 dark:bg-orange-500/10 border border-orange-300 dark:border-orange-500/30 rounded-lg text-sm">
                <AlertCircle className="w-4 h-4 text-orange-600 dark:text-orange-400 mt-0.5 flex-shrink-0" />
                <p className="text-orange-700 dark:text-orange-400">
                  {t(
                    'printModal.plateFilamentsUnreadable',
                    "The filaments of a selected plate could not be read, so it can't be mapped. Deselect it to queue the others.",
                  )}
                </p>
              </div>
            )}

            {/* Filament mapping - only show when single printer selected */}
            {singleMappingPanelShown && (
              <FilamentMapping
                externalSpoolOnly={externalSpoolShown}
                printerId={effectivePrinterId!}
                filamentReqs={mappingFilamentReqs}
                blockedFilaments={blockedFilamentsSinglePlate}
                manualMappings={manualMappings}
                onManualMappingChange={(next) => {
                  // This panel only renders for a single selected printer, so
                  // its tray IDs belong to that printer alone (#2799).
                  setSharedMappingPrinterId(effectivePrinterId!);
                  setManualMappings(next);
                }}
                onEstimatedCostChange={setEstimatedCost}
                budgetAvailable={billingEnabled ? selectedCostCenter?.budget_available ?? null : null}
                quantity={effectiveQuantity}
                defaultExpanded={!!initialSelectedPrinterIds?.length || (settings?.per_printer_mapping_expanded ?? false)}
                currencySymbol={currencySymbol}
                defaultCostPerKg={defaultCostPerKg}
                forceColorMatch={forceColorMatch}
                onForceColorMatchChange={handleForceColorMatchChange}
                onApprovedColorsChange={handleApprovedColorsChange}
                keptForcedSlots={keptForcedSlots}
                archiveAmsMapping={archiveSlicerAmsMapping}
                nozzleRackChoice={nozzleRackChoice}
                onNozzleRackChoiceChange={setNozzleRackChoice}
              />
            )}

            {/* Filament mapping, one panel per selected plate — each plate is its
                own print with its own slots, so it gets its own AMS mapping. */}
            {perPlateMappingPanelsShown && selectedPlateIds.map((plateId) => {
              const plate = plates.find((p) => p.index === plateId);
              const plateReqs = mappingPerPlateReqs.get(plateId);
              if (!plateReqs) return null;
              return (
                <FilamentMapping
                  key={plateId}
                  externalSpoolOnly={externalSpoolShown}
                  printerId={effectivePrinterId!}
                  plateLabel={plate?.name || t('printModal.plateN', 'Plate {{n}}', { n: plateId })}
                  filamentReqs={plateReqs}
                  blockedFilaments={blockedFilamentsByPlate.get(plateId) ?? []}
                  manualMappings={manualMappingsByPlate[plateId] ?? {}}
                  onManualMappingChange={(mappings) =>
                    setManualMappingsByPlate((prev) => ({ ...prev, [plateId]: mappings }))
                  }
                  onEstimatedCostChange={(cost) =>
                    setEstimatedCostsByPlate((prev) => ({ ...prev, [plateId]: cost }))
                  }
                  budgetAvailable={billingEnabled ? selectedCostCenter?.budget_available ?? null : null}
                  quantity={quantityForPlate(plateId)}
                  defaultExpanded={false}
                  currencySymbol={currencySymbol}
                  defaultCostPerKg={defaultCostPerKg}
                  forceColorMatch={forceColorMatch}
                  onForceColorMatchChange={handleForceColorMatchChange}
                  onApprovedColorsChange={handleApprovedColorsChange}
                  archiveAmsMapping={archiveSlicerAmsMapping}
                  nozzleRackChoice={nozzleRackChoiceByPlate[plateId] ?? {}}
                  onNozzleRackChoiceChange={(choice) =>
                    setNozzleRackChoiceByPlate((prev) => ({ ...prev, [plateId]: choice }))
                  }
                />
              );
            })}

            {/* Print options */}
            {(mode === 'create' || effectivePrinterCount > 0 || (assignmentMode === 'model' && targetModel)) && (
              <PrintOptionsPanel
                options={printOptions}
                onChange={setPrintOptions}
                defaultExpanded={!!initialSelectedPrinterIds?.length}
                showDualNozzleOptions={showDualNozzleOptions}
              />
            )}

            {billingEnabled && (printableCostCenters.length > 0 || itemCostCenterOption) && (
              <CostCenterSelect
                costCenters={printableCostCenters}
                itemCostCenter={itemCostCenterOption}
                selectedCostCenterId={selectedCostCenterId}
                onChange={setSelectedCostCenterId}
              />
            )}
            {addsJobsOnItemCostCenter && (
              <div
                role="alert"
                className="p-3 bg-yellow-100 dark:bg-yellow-500/20 border border-yellow-500/50 rounded-lg text-sm text-yellow-800 dark:text-yellow-300 flex items-start gap-2"
              >
                <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" />
                {t('printModal.costCenterNoNewJobs', { name: itemCostCenterOption?.name })}
              </div>
            )}
            {billingEnabled && !loadingCostCenters && printableCostCenters.length === 0 && !itemCostCenterOption && (
              <div
                role="alert"
                className="p-3 bg-yellow-100 dark:bg-yellow-500/20 border border-yellow-500/50 rounded-lg text-sm text-yellow-800 dark:text-yellow-300 flex items-start gap-2"
              >
                <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" />
                {t('printModal.noPrintableCostCenters')}
              </div>
            )}

            {/* Quantity — create multiple copies (batch). Hidden for multi-printer
                selection, and for multi-plate files where the per-plate steppers
                in PlateSelector own the number instead (#342). */}
            {mode !== 'edit-queue-item' && !usePerPlateQuantities
              && (assignmentMode === 'model' || selectedPrinters.length <= 1) && (
              <div className="flex items-center gap-3">
                <label htmlFor="printQuantity" className="text-sm text-bambu-gray whitespace-nowrap">
                  {t('queue.quantity', 'Quantity')}
                </label>
                <NumberInput
                  id="printQuantity"
                  min={1}
                  max={999}
                  value={quantity}
                  onChange={setQuantity}
                  fallback={1}
                  className="w-20 px-2 py-1 text-sm bg-bambu-dark border border-bambu-dark-tertiary rounded text-white focus:outline-none focus:ring-1 focus:ring-bambu-green"
                />
                {quantity > 1 && (
                  <span className="text-xs text-bambu-gray">
                    {/* Separate jobs post the quantity once per listed file. */}
                    {t('queue.quantityHint', 'Creates {{count}} queue items', {
                      count: isSeparateJobs ? quantity * candidates.length : quantity,
                    })}
                  </span>
                )}
              </div>
            )}

            {offerLibraryCleanup && (
              <label className="flex items-start gap-2 text-sm text-bambu-gray cursor-pointer">
                <input
                  type="checkbox"
                  className="mt-0.5 accent-bambu-green"
                  checked={removeAfterStart}
                  onChange={(e) => setRemoveAfterStart(e.target.checked)}
                  data-testid="remove-after-start"
                />
                <span>
                  {t(
                    'printModal.removeAfterStart',
                    'Remove from File Manager once it has started printing (the archive keeps a copy)',
                  )}
                </span>
              </label>
            )}

            {/* Schedule options */}
            <ScheduleOptionsPanel
              options={scheduleOptions}
              onChange={setScheduleOptions}
              dateFormat={settings?.date_format || 'system'}
              timeFormat={settings?.time_format || 'system'}
              canControlPrinter={hasPermission('printers:control')}
              showStagger={!isEditing && assignmentMode === 'printer' && selectedPrinters.length > 1}
              printerCount={selectedPrinters.length}
              hasGcodeSnippets={hasGcodeSnippets(settings)}
              needsReview={needsReview}
            />

            {/* Outcome prompt (#1898) and clears-plate (#3576) sit outside the
                collapsed Print Options panel so they are discoverable; the
                outcome pill edits the same printOptions field as the row
                inside the panel. */}
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                aria-pressed={printOptions.confirm_outcome}
                title={t('printModal.askForOutcomeTitle')}
                onClick={() => setPrintOptions((prev) => ({ ...prev, confirm_outcome: !prev.confirm_outcome }))}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border text-sm transition-colors ${
                  printOptions.confirm_outcome
                    ? 'bg-bambu-green/20 border-bambu-green text-bambu-green'
                    : 'bg-bambu-dark border-bambu-dark-tertiary text-bambu-gray hover:text-white'
                }`}
              >
                <ThumbsUp className="w-4 h-4" />
                {t('printModal.askForOutcome')}
              </button>

              {/* The file clears its own plate (#3576). Hidden for several files or
                  alternatives: one switch cannot speak for files with different flags. */}
              {!isMultiFile && !hasEditingVariants && (
              <button
                type="button"
                aria-pressed={clearsPlateShown}
                disabled={clearsPlateLocked}
                title={clearsPlateLocked ? t('printers.permission.noControl') : t('printModal.clearsPlateTitle')}
                onClick={() => {
                  setClearsPlateDecided(true);
                  setPrintOptions((prev) => ({ ...prev, clears_plate: !clearsPlateShown }));
                }}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border text-sm transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                  clearsPlateShown
                    ? 'bg-bambu-green/20 border-bambu-green text-bambu-green'
                    : 'bg-bambu-dark border-bambu-dark-tertiary text-bambu-gray hover:text-white'
                }`}
              >
                <Eraser className="w-4 h-4" />
                {t('printModal.clearsPlate')}
              </button>
              )}

              {/* Never from an AMS (#4128). Hidden for the same reason. */}
              {!isMultiFile && !hasEditingVariants && (
              <button
                type="button"
                aria-pressed={externalSpoolShown}
                title={t('printModal.externalSpoolOnlyTitle')}
                onClick={() => {
                  setExternalSpoolDecided(true);
                  setPrintOptions((prev) => ({ ...prev, external_spool_only: !externalSpoolShown }));
                  if (!externalSpoolShown) {
                    // Slots picked by hand may be in the AMS.
                    setManualMappings({});
                    setManualMappingsByPlate({});
                    setPerPrinterConfigs({});
                  }
                }}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border text-sm transition-colors ${
                  externalSpoolShown
                    ? 'bg-bambu-green/20 border-bambu-green text-bambu-green'
                    : 'bg-bambu-dark border-bambu-dark-tertiary text-bambu-gray hover:text-white'
                }`}
              >
                <Spool className="w-4 h-4" />
                {t('printModal.externalSpoolOnly')}
              </button>
              )}
            </div>

            {/* Error message */}
            {updateQueueMutation.isError && (
              <div className="mb-4 p-3 bg-red-100 dark:bg-red-500/20 border border-red-500/50 rounded-lg text-sm text-red-700 dark:text-red-400">
                {(updateQueueMutation.error as Error)?.message || t('printModal.operationFailed')}
              </div>
            )}

            {/* Waiting for the printer's AMS status: submitting now would map
                against zero known trays and dispatch to the empty external feed (#2589). */}
            {waitingForAmsStatus && (
              <div className="mb-4 p-3 bg-blue-100 dark:bg-blue-500/20 border border-blue-500/50 rounded-lg text-sm text-blue-700 dark:text-blue-400 flex items-center gap-2">
                <Loader2 className="w-4 h-4 animate-spin" />
                {t('printModal.waitingForAmsStatus', {
                  printer: printers?.find((p) => p.id === effectivePrinterId)?.name ?? '',
                })}
              </div>
            )}

            {/* The mapping panel names a blocked filament when it is shown. Model
                mode and several printers have no panel, and the disabled
                button still needs a reason (#3522). */}
            {blockedFileFilaments.length > 0 && !mappingPanelShown && (
              <div role="alert" className="mb-4 p-3 bg-red-100 dark:bg-red-500/20 border border-red-500/50 rounded-lg text-sm text-red-700 dark:text-red-400 flex items-start gap-2">
                <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" />
                {t('printModal.filamentBlockedFile', { filaments: blockedFileFilaments.join(', ') })}
              </div>
            )}

            {selectedPlatesSummary && (
              <p
                className="flex items-center gap-1.5 text-sm text-bambu-gray min-w-0"
                title={selectedPlatesSummary}
                data-testid="selected-plates-summary"
              >
                <Layers className="w-4 h-4 flex-shrink-0" />
                <span className="truncate">{selectedPlatesSummary}</span>
              </p>
            )}

            {/* Actions */}
            <div className="flex gap-3 pt-2">
              <Button type="button" variant="secondary" onClick={onClose} className="flex-1" disabled={isSubmitting}>
                {t('common.cancel')}
              </Button>
              <Button
                type="submit"
                disabled={!canSubmit}
                className="flex-1"
              >
                {isPending ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    {modalConfig.loadingText}
                  </>
                ) : (
                  <>
                    <SubmitIcon className="w-4 h-4" />
                    {modalConfig.submitText}
                  </>
                )}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {filamentWarningItems && filamentWarningItems.length > 0 && (
        <ConfirmModal
          title={t('printModal.insufficientFilamentTitle')}
          message={filamentWarningMessage}
          confirmText={t('printModal.printAnyway')}
          cancelText={t('common.cancel')}
          variant="warning"
          onConfirm={() => {
            const acknowledgedPrinters = [...new Set(filamentWarningItems.map((item) => item.printerId))];
            setFilamentWarningItems(null);
            void handleSubmit(undefined, { skipFilamentCheck: true, acknowledgedPrinters });
          }}
          onCancel={() => setFilamentWarningItems(null)}
        />
      )}
    </div>
  );
}

// Re-export types for convenience
export type { PrintModalMode, PrintModalProps } from './types';
