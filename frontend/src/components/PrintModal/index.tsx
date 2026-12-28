import { useMutation, useQueries, useQuery } from '@tanstack/react-query';
import { AlertCircle, AlertTriangle, Loader2, Pencil, Printer, X } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { PrinterStatus, PrintQueueItemCreate, PrintQueueItemUpdate } from '../../api/client';
import { api } from '../../api/client';
import { Card, CardContent } from '../Card';
import { Button } from '../Button';
import { ConfirmModal } from '../ConfirmModal';
import { NumberField, TextField } from '../ui';
import { buildLoadedFilaments, useFilamentMapping } from '../../hooks/useFilamentMapping';
import { useMultiPrinterFilamentMapping } from '../../hooks/useMultiPrinterFilamentMapping';
import { supportsNozzleOffsetCali } from '../../utils/printer';
import { getBedTypeInfo } from '../../utils/bedType';
import { effectivePreferLowest, filamentTypesCompatible } from '../../utils/amsHelpers';
import { FilamentMapping } from './FilamentMapping';
import { FilamentOverride } from './FilamentOverride';
import { buildQueuedFilamentOverrides, fixedPrinterFilamentOverrides } from './filamentOverrides';
import { PlateSelector } from './PlateSelector';
import { SelectedPlatesSummary } from './SelectedPlatesSummary';
import { PrinterSelector } from './PrinterSelector';
import { PrintOptionsPanel } from './PrintOptions';
import { ScheduleOptionsPanel } from './ScheduleOptions';
import { VariantCandidates } from './VariantCandidates';
import { MultiFileModeToggle } from './MultiFileModeToggle';
import { duplicateModel, filesNotSlicedFor } from './multiFile';
import { fileHasQueuedPair, queueSeparateJobs, runAsapTail } from './separateJobs';
import type { PrintModalProps } from './types';
import { computeFilamentWarnings } from './filamentWarnings';

import { usePrintModalSelection, type FilamentWarningItem } from './usePrintModalSelection';

/**
 * Unified PrintModal component that handles queue item creation and editing.
 * - 'create': Create a print queue item from an archive or library file
 * - 'edit-queue-item': Edit existing queue item
 *
 * Both archiveId and libraryFileId are supported. Library files are archived at
 * print start time by the scheduler, not when queued.
 */
export function PrintModal(props: PrintModalProps) {
  const {
    mode, archiveId, libraryFileId, archiveName, queueItem, initialSelectedPrinterIds, onClose,
    onSuccess, projectId, cleanupLibraryAfterDispatch, variantFiles, onSeparateJobsProgress,
  } = props;
  const {
    translateInterface, t, queryClient, showToast, hasPermission, isLibraryFile, isEditing,
    isMultiFile, multiFileMode, isCrossModel, isSeparateJobs, setPartlyQueued, queuedPairs,
    setQueuedPairs, asapPositionsTaken, setAsapPositionsTaken, runItemIds, setRunItemIds,
    runBatchIds, setRunBatchIds, showModeToggle, editingVariants, hasEditingVariants,
    candidates, setCandidates, candidatePlates, setCandidatePlates, candidatePlatesReady,
    setCandidatePlatesReady, selectedPrinters, setSelectedPrinters, selectedPlates,
    setSelectedPlates, selectedPlate, quantity, setQuantity, plateQuantities,
    setPlateQuantities, printOptions, setPrintOptions, scheduleOptions, setScheduleOptions,
    manualMappings, setManualMappings, sharedMappingPrinterId, setSharedMappingPrinterId,
    perPrinterConfigs, setPerPrinterConfigs, assignmentMode, setAssignmentMode, targetModel,
    setTargetModel, targetLocation, setTargetLocation, filamentOverrides, setFilamentOverrides,
    forceColorMatch, setForceColorMatch, initialPrinterIds, initialPlateId, isSubmitting,
    setIsSubmitting, submitProgress, setSubmitProgress, filamentWarningItems,
    setFilamentWarningItems, initialExpandApplied, setInitialExpandApplied,
    effectivePrinterCount, effectivePrinterId, settings, currencySymbol, defaultCostPerKg,
    filamentPresetNames, printers, loadingPrinters, inventoryByTrayIdPerPrinter,
    slotMaterialsPerPrinter, archiveDetailsPending, libraryDetailsPending, slicedForModel,
    selectorModel, separateJobsIncompatible, handleMultiFileModeChange,
  } = usePrintModalSelection(props);
  const [orderLabel, setOrderLabel] = useState(
    queueItem?.label ?? props.resumeSeparateJobs?.settings?.label ?? props.initialOrderLabel ?? '',
  );
  const requiresManualStart = scheduleOptions.scheduleType !== 'asap' && scheduleOptions.requireManualStart;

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

  // Fetch available filaments for model-based assignment (for filament override UI)
  const { data: availableFilaments } = useQuery({
    queryKey: ['available-filaments', targetModel, targetLocation],
    queryFn: () => api.getAvailableFilaments(targetModel!, targetLocation ?? undefined),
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
  const candidateFilamentQueries = useQueries({
    queries: isCrossModel
      ? candidateModels.map((model) => ({
          queryKey: ['available-filaments', model, targetLocation],
          queryFn: () => api.getAvailableFilaments(model, targetLocation ?? undefined),
        }))
      : [],
  });
  const crossModelFilaments = useMemo(() => {
    const seen = new Set<string>();
    const merged: NonNullable<typeof availableFilaments> = [];
    for (const query of candidateFilamentQueries) {
      for (const filament of query.data ?? []) {
        // Same type+colour loaded on two models is one choice, not two.
        const key = `${filament.type}|${filament.color}|${filament.tray_info_idx}`;
        if (!seen.has(key)) {
          seen.add(key);
          merged.push(filament);
        }
      }
    }
    return merged;
  }, [candidateFilamentQueries]);

  const effectiveAvailableFilaments = isCrossModel ? crossModelFilaments : availableFilaments;

  // Only fetch printer status when single printer selected (for filament mapping)
  const { data: printerStatus, isLoading: printerStatusLoading } = useQuery({
    queryKey: ['printer-status', effectivePrinterId],
    queryFn: () => api.getPrinterStatus(effectivePrinterId!),
    enabled: !!effectivePrinterId,
  });

  // Single-printer flow: gate prefer_lowest on this printer's backup state.
  // Multi-printer flow gates per-printer inside the hook (different printers
  // may have different backup states), so we pass the raw setting down.
  const singlePrinterPreferLowest = effectivePreferLowest(
    settings?.prefer_lowest_filament,
    printerStatus?.ams_filament_backup,
  );

  const isPrinterCurrentlyDispatchable = (status: PrinterStatus | undefined): boolean => {
    if (!status?.connected) return false;
    if (status.awaiting_plate_clear) return false;
    if (status.ams?.some((ams) => ams.dry_time > 0)) return false;
    return ['IDLE', 'FINISH', 'FAILED'].includes(status.state ?? '');
  };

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
      showToast(assignmentMode === 'model' ? `Queued for any ${targetModel}` : t('queue.printQueued'));
    } else {
      showToast(t('queue.itemsQueued', { count }));
    }
  };

  // Get AMS mapping from hook (only when single printer selected)
  const { amsMapping } = useFilamentMapping(
    effectiveFilamentReqs,
    printerStatus,
    manualMappings,
    singlePrinterPreferLowest,
    effectivePrinterId ? inventoryByTrayIdPerPrinter.get(effectivePrinterId) : undefined,
  );

  // Multi-printer filament mapping (for per-printer configuration)
  const multiPrinterMapping = useMultiPrinterFilamentMapping(
    selectedPrinters,
    printers,
    effectiveFilamentReqs,
    manualMappings,
    perPrinterConfigs,
    setPerPrinterConfigs,
    settings?.prefer_lowest_filament,
    inventoryByTrayIdPerPrinter,
    sharedMappingPrinterId,
  );

  // Auto-select first plate when plates load (single or multi-plate)
  useEffect(() => {
    const list = platesData?.plates;
    if (!list?.length) return;
    setSelectedPlates((previous) => {
      const kept = [...previous].filter((index) => list.some((plate) => plate.index === index));
      if (kept.length > 0 && kept.length === previous.size) return previous;
      return new Set(kept.length > 0 ? kept : [list[0].index]);
    });
  }, [platesData, selectedPlates.size, setSelectedPlates]);

  const initialPrinterChosen = useRef(false);
  const sourcePending = (isLibraryFile && !!libraryFileId && libraryDetailsPending) || (!!archiveId && !isLibraryFile && archiveDetailsPending);
  useEffect(() => {
    if (mode === 'edit-queue-item' || isCrossModel || assignmentMode !== 'printer') return;
    if (selectedPrinters.length) initialPrinterChosen.current = true;
    if (initialPrinterChosen.current || sourcePending) return;
    const active = printers?.filter(printer => printer.is_active) ?? [];
    const preferred = active.find(printer => printer.id === settings?.default_printer_id
      && (!selectorModel || printer.model === selectorModel));
    const initial = preferred ?? (active.length === 1 ? active[0] : undefined);
    if (initial) {
      initialPrinterChosen.current = true;
      setSelectedPrinters([initial.id]);
    }
  }, [mode, isCrossModel, assignmentMode, selectedPrinters.length, sourcePending, printers, settings?.default_printer_id, selectorModel, setSelectedPrinters]);

  // Clear manual mappings and per-printer configs when printer or plate changes
  useEffect(() => {
    if (mode === 'edit-queue-item') {
      // For edit mode, clear mappings if printer selection or plate changed from initial
      const printersChanged = JSON.stringify(selectedPrinters.sort()) !== JSON.stringify(initialPrinterIds.sort());
      if (printersChanged || selectedPlate !== initialPlateId) {
        setManualMappings({});
        setPerPrinterConfigs({});
        setInitialExpandApplied(new Set());
      }
    } else {
      setManualMappings({});
      setPerPrinterConfigs({});
      setInitialExpandApplied(new Set());
    }
  }, [mode, selectedPrinters, selectedPlate, initialPrinterIds, initialPlateId, setInitialExpandApplied, setManualMappings, setPerPrinterConfigs]);

  // Slot IDs are shared across plates. Only the plate-specific override choices are reset.
  const [prevPlateForOverrides, setPrevPlateForOverrides] = useState(selectedPlate);
  useEffect(() => {
    if (selectedPlate === prevPlateForOverrides) return;
    setPrevPlateForOverrides(selectedPlate);
    if (mode !== 'edit-queue-item' || prevPlateForOverrides !== null) setFilamentOverrides({});
  }, [selectedPlate, prevPlateForOverrides, mode, setFilamentOverrides]);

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
  }, [settings?.per_printer_mapping_expanded, selectedPrinters, initialExpandApplied, multiPrinterMapping, setInitialExpandApplied]);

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


  const filamentWarningMessage = useMemo(() => {
    if (!filamentWarningItems || filamentWarningItems.length === 0) return '';
    const lines = filamentWarningItems.map((item) =>
      t(item.pooled ? 'printModal.insufficientFilamentLinePooled' : 'printModal.insufficientFilamentLine', {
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

  // The submit handler reports the outcome after all requested updates finish.
  const updateQueueMutation = useMutation({
    mutationFn: (data: PrintQueueItemUpdate) => api.updateQueueItem(queueItem!.id, data),
  });

  const handleSubmit = async (e?: React.FormEvent, options?: { skipFilamentCheck?: boolean; acknowledgedPrinters?: number[] }) => {
    e?.preventDefault();
    const label = orderLabel.trim();
    const updatedLabel = label !== (queueItem?.label ?? '') ? label || null : undefined;

    if (
      scheduleOptions.scheduleType === 'scheduled'
      && !(new Date(scheduleOptions.scheduledTime).getTime() > Date.now())
    ) {
      showToast(t('printModal.invalidDateTime'), 'error');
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
      const filamentReqs = effectiveFilamentReqs?.filaments ?? [];

      if (filamentReqs.length > 0 && slotMaterialsPerPrinter.size > 0) {
        for (const printerId of selectedPrinters) {
          const printerMapping = selectedPrinters.length > 1
            ? multiPrinterMapping.getFinalMapping(printerId)
            : amsMapping;
          if (!printerMapping) continue;

          const printerStatusForWarning = selectedPrinters.length > 1
            ? multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.status
            : printerStatus;

          const loadedFilaments = buildLoadedFilaments(printerStatusForWarning);
          const slotLabelByTray = new Map(loadedFilaments.map((f) => [f.globalTrayId, f.label]));
          const slotMaterials = slotMaterialsPerPrinter.get(printerId);
          const printerName = printers?.find((p) => p.id === printerId)?.name ?? `Printer ${printerId}`;

          if (!slotMaterials) continue;
          computeFilamentWarnings(
            filamentReqs,
            printerMapping,
            slotMaterials,
            printerStatusForWarning?.ams_filament_backup === true,
          ).forEach((warning) => {
            warningItems.push({
              printerId,
              printerName,
              slotLabel: slotLabelByTray.get(warning.globalTrayId) ?? `Tray ${warning.globalTrayId}`,
              requiredGrams: warning.requiredGrams,
              remainingGrams: warning.remainingGrams,
              pooled: warning.pooled,
            });
          });
        }
      }

      if (warningItems.length > 0) {
        setFilamentWarningItems(warningItems);
        return;
      }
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

    // Validate printer/model selection
    if (assignmentMode === 'printer' && selectedPrinters.length === 0) {
      showToast('Please select at least one printer', 'error');
      return;
    }
    // A cross-model job has no single target model — each candidate carries its
    // own, and the backend gates each of them separately. Both checks below are
    // about the one-model case only.
    if (!isCrossModel && assignmentMode === 'model' && !targetModel) {
      showToast('Please select a target printer model', 'error');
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

    const getMappingForPrinter = (printerId: number): number[] | undefined => {
      if (selectedPrinters.length > 1 ||
          (sharedMappingPrinterId !== null && sharedMappingPrinterId !== printerId)) {
        return multiPrinterMapping.getFinalMapping(printerId);
      }
      return amsMapping;
    };

    // A new material substitution is an explicit operator choice. Preserve an
    // unchanged stored mapping for dispatch revalidation against live trays.
    const mappingSubstitutesMaterial = (printerId: number, plateId: number | null, mapping: number[] | undefined): boolean => {
      if (!mapping) return false;
      const status = selectedPrinters.length > 1
        ? multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.status
        : printerStatus;
      const loaded = buildLoadedFilaments(status);
      return (effectiveFilamentReqs?.filaments ?? []).some((req) => {
        const tray = mapping[req.slot_id - 1];
        if (tray == null || tray < 0) return false;
        if (mode === 'edit-queue-item' && printerId === queueItem?.printer_id &&
            plateId === initialPlateId && queueItem?.ams_mapping?.[req.slot_id - 1] === tray) return false;
        const filament = loaded.find((f) => f.globalTrayId === tray);
        return !!filament?.type && !!req.type && !filamentTypesCompatible(filament.type, req.type);
      });
    };

    const filamentOverridesArray = buildQueuedFilamentOverrides(
      effectiveFilamentReqs?.filaments, filamentOverrides, forceColorMatch, filamentPresetNames,
    );
    const printerOverridesForPlate = (printerId: number | null, plateId: number | null) => {
      if (plateId !== selectedPlate || printerId == null) return undefined;
      const sameTarget = isEditing && queueItem?.printer_id === printerId && initialPlateId === plateId;
      const config = perPrinterConfigs[printerId];
      const isMultiPrinter = selectedPrinters.length > 1;
      const chosenTrays = isMultiPrinter
        ? Object.fromEntries((config?.pickedSlots ?? []).map((slot) => [slot, config.manualMappings[slot]]))
        : sharedMappingPrinterId == null || sharedMappingPrinterId === printerId ? manualMappings : undefined;
      const status = isMultiPrinter
        ? multiPrinterMapping.printerResults.find((result) => result.printerId === printerId)?.status
        : printerId === effectivePrinterId ? printerStatus : undefined;
      return fixedPrinterFilamentOverrides({
        entries: filamentOverridesArray,
        changes: filamentOverrides,
        forceVisible: selectedPlates.size <= 1 && (Boolean(showFilamentMapping) || sameTarget),
        chosenTrays,
        status,
        saved: sameTarget ? queueItem : undefined,
      });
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
    if (isCrossModel) {
      try {
        let crossModelBatchId: number | undefined;
        if (quantity > 1) {
          const baseName = (archiveName || '').replace(/\.gcode\.3mf$/i, '').replace(/\.3mf$/i, '');
          const batch = await api.createBatch({
            name: `${baseName || 'Batch'} ×${quantity}`,
            // A variant's physical plate number can differ between slices.
            // NULL means "this logical job", independent of which candidate
            // the scheduler resolves for a particular copy.
            plates: [{ plate_id: null, plate_name: null, quantity_target: quantity, sort_order: 0 }],
            project_id: projectId ?? undefined,
          });
          crossModelBatchId = batch.id;
        }
        await api.addToQueue({
          label: label || undefined,
          variants: candidates.map((c) => ({
            library_file_id: c.id,
            plate_id: candidatePlates[c.id] ?? null,
            filament_overrides: filamentOverridesArray,
          })),
          target_location: targetLocation,
          require_previous_success: scheduleOptions.requirePreviousSuccess,
          auto_off_after: scheduleOptions.autoOffAfter,
          gcode_injection: scheduleOptions.gcodeInjection,
          manual_start: requiresManualStart,
          scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
            ? new Date(scheduleOptions.scheduledTime).toISOString()
            : undefined,
          quantity,
          batch_id: crossModelBatchId,
          ...printOptions,
          project_id: projectId ?? undefined,
        });
        showToast(t('printModal.variants.queued', { count: candidates.length }), 'success');
        queryClient.invalidateQueries({ queryKey: ['queue'] });
        onSuccess?.();
        onClose();
      } catch (error) {
        showToast(error instanceof Error ? error.message : String(error), 'error');
      } finally {
        setIsSubmitting(false);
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
              label: label || undefined,
              library_file_id: file.id,
              plate_id: plateId,
              printer_id: assignmentMode === 'printer' ? printerId : null,
              target_model: assignmentMode === 'model' ? targetModel : null,
              target_location: assignmentMode === 'model' ? targetLocation : null,
              require_previous_success: scheduleOptions.requirePreviousSuccess,
              auto_off_after: scheduleOptions.autoOffAfter,
              gcode_injection: scheduleOptions.gcodeInjection,
              manual_start: requiresManualStart,
              scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                ? new Date(scheduleOptions.scheduledTime).toISOString()
                : undefined,
              ...printOptions,
              project_id: projectId ?? undefined,
              cleanup_library_after_dispatch: cleanupLibraryAfterDispatch,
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
                label,
                plateByFile: candidatePlates,
                assignmentMode,
                printerIds: selectedPrinters,
                targetModel,
                targetLocation,
                quantity,
                printOptions,
                scheduleOptions,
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

    let asapInserted = 0;
    const applyAsapInsertion = (queueData: PrintQueueItemCreate, itemCount = 1) => {
      if (scheduleOptions.scheduleType !== 'asap') return;
      queueData.insert_at_top = true;
      queueData.insert_position = asapInserted + 1;
      asapInserted += itemCount;
    };

    // Common queue data for create and edit modes
    const getQueueData = (printerId: number | null, plateOverride?: number | null): PrintQueueItemCreate => ({
      label: label || undefined,
      printer_id: assignmentMode === 'printer' ? printerId : null,
      target_model: assignmentMode === 'model' ? targetModel : null,
      target_location: assignmentMode === 'model' ? targetLocation : null,
      filament_overrides: assignmentMode === 'model'
        ? filamentOverridesArray
        : printerOverridesForPlate(printerId, plateOverride ?? selectedPlate),
      // Use library_file_id for library files, archive_id for archives
      archive_id: isLibraryFile ? undefined : archiveId,
      library_file_id: isLibraryFile ? libraryFileId : undefined,
      require_previous_success: scheduleOptions.requirePreviousSuccess,
      auto_off_after: scheduleOptions.autoOffAfter,
      gcode_injection: scheduleOptions.gcodeInjection,
      manual_start: requiresManualStart,
      // When the user clicks "Print Anyway" on the frontend deficit warning,
      // persist that acknowledgement so the scheduler doesn't immediately
      // re-flag the item on its first dispatch tick (#1698-followup).
      skip_filament_check: printerId != null && (
        options?.acknowledgedPrinters?.includes(printerId) ||
        mappingSubstitutesMaterial(printerId, plateOverride ?? selectedPlate, getMappingForPrinter(printerId))
      ) ? true : undefined,
      ams_mapping: printerId ? getMappingForPrinter(printerId) : undefined,
      plate_id: plateOverride !== undefined ? plateOverride : selectedPlate,
      scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
        ? new Date(scheduleOptions.scheduledTime).toISOString()
        : undefined,
      ...printOptions,
      project_id: projectId ?? undefined,
      batch_id: autoBatchId ?? undefined,
      cleanup_library_after_dispatch: cleanupLibraryAfterDispatch,
    });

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
              label: updatedLabel,
              printer_id: null,
              target_model: targetModel,
              target_location: targetLocation,
              filament_overrides: filamentOverridesArray || null,
              require_previous_success: scheduleOptions.requirePreviousSuccess,
              auto_off_after: scheduleOptions.autoOffAfter,
              gcode_injection: scheduleOptions.gcodeInjection,
              manual_start: requiresManualStart,
              ams_mapping: undefined,
              plate_id: plateId,
              scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                ? new Date(scheduleOptions.scheduledTime).toISOString()
                : null,
              ...printOptions,
            };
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
          const plateName = plate ? (plate.name || `Plate ${plate.index}`) : '';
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
              const printerMapping = getMappingForPrinter(printerId);
              const updateData: PrintQueueItemUpdate = {
                label: updatedLabel,
                printer_id: printerId,
                target_model: null,
                target_location: null,
                filament_overrides: printerOverridesForPlate(printerId, plateId) ?? null,
                require_previous_success: scheduleOptions.requirePreviousSuccess,
                auto_off_after: scheduleOptions.autoOffAfter,
                gcode_injection: scheduleOptions.gcodeInjection,
                manual_start: requiresManualStart,
                ams_mapping: printerMapping,
                skip_filament_check: mappingSubstitutesMaterial(printerId, plateId, printerMapping) ? true : undefined,
                plate_id: plateId,
                scheduled_time: scheduleOptions.scheduleType === 'scheduled' && scheduleOptions.scheduledTime
                  ? new Date(scheduleOptions.scheduledTime).toISOString()
                  : null,
                ...printOptions,
              };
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
            const printerName = printers?.find(p => p.id === printerId)?.name || `Printer ${printerId}`;
            const plateName = plate ? (plate.name || `Plate ${plate.index}`) : '';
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
          showToast(t('queue.editSuccess'));
        }
      } else {
        await showQueuedToast(results.success);
      }
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      onSuccess?.();
      onClose();
    } else if (results.success === 0) {
      showToast(`Failed: ${results.errors[0]}`, 'error');
    } else {
      showToast(`${results.success} succeeded, ${results.failed} failed`, 'error');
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

  const hasValidSchedule = scheduleOptions.scheduleType !== 'scheduled'
    || new Date(scheduleOptions.scheduledTime).getTime() > Date.now();

  const canSubmit = useMemo(() => {
    if (waitingForAmsStatus || separateJobsIncompatible.length || (isMultiFile && !candidatePlatesReady)) return false;
    if (isPending || !hasValidSchedule) return false;

    // Need valid printer/model selection
    if (assignmentMode === 'printer' && selectedPrinters.length === 0) return false;
    // Both are about the single-model case. A cross-model job has no one target
    // model, and each candidate is gated against its own by the backend (#671).
    if (!isCrossModel && assignmentMode === 'model' && !targetModel) return false;

    // For multi-plate files, need at least one plate selected. Separate jobs
    // take each file's plate from the candidate list, not from this selection.
    if (!isSeparateJobs && isMultiPlate && selectedPlates.size === 0) return false;

    return true;
  }, [
    selectedPrinters.length,
    assignmentMode,
    targetModel,
    isMultiPlate,
    selectedPlates.size,
    isPending,
    hasValidSchedule,
    isMultiFile, isSeparateJobs, separateJobsIncompatible, candidatePlatesReady, waitingForAmsStatus,
    isCrossModel,
  ]);

  // Quantity only applies for single-printer or model-based assignment (not multi-printer)
  const effectiveQuantity = (assignmentMode === 'printer' && selectedPrinters.length > 1) ? 1 : quantity;

  // On a multi-plate file the per-plate steppers own the quantity and the
  // global field is hidden (#342) — the reporter's case is "plate 1 once,
  // plate 2 twice", which one shared number cannot express. Single-plate
  // files, and edit mode, keep the single field exactly as before.
  const usePerPlateQuantities = mode === 'create' && !isMultiFile && isMultiPlate && plates.length > 1;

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
    if (mode === 'create' && scheduleOptions.gcodeInjection && !settings?.has_gcode_snippets) {
      setScheduleOptions((opts) => ({ ...opts, gcodeInjection: false }));
    }
  }, [mode, settings?.has_gcode_snippets, scheduleOptions.gcodeInjection, setScheduleOptions]);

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

  // Model mode has no printer and so no trays to map onto; what it offers instead
  // is the filament each slot must be printed in, which the scheduler matches
  // against whatever printer of the model it picks. Needs the model's loaded
  // filaments to offer as alternatives.
  // Cross-model items have no targetModel by design — their candidates each
  // carry their own — so gate on having somewhere to source choices from.
  // Separate jobs send no overrides: the slots listed are the first file's.
  const canPickInventorySpool = !isCrossModel && !!settings && !settings.spoolman_enabled && hasPermission('inventory:read');
  const showFilamentOverride =
    assignmentMode === 'model'
    && !isSeparateJobs
    && (isCrossModel || !!targetModel)
    && (canPickInventorySpool || !!effectiveAvailableFilaments?.length);
  const showNozzleOffsetCali = assignmentMode === 'model'
    ? supportsNozzleOffsetCali({ model: targetModel })
    : (printers ?? []).some(printer => selectedPrinters.includes(printer.id) && supportsNozzleOffsetCali(printer));

  return (
    <div
      className="fixed inset-x-0 top-0 bottom-0 bg-black/70 flex items-center justify-center z-50 pt-[calc(1rem+var(--safe-top))] pb-[calc(1rem+var(--safe-bottom))] pl-[calc(1rem+var(--safe-left))] pr-[calc(1rem+var(--safe-right))]"
      onClick={isSubmitting ? undefined : onClose}
    >
      <Card
        className="w-full max-w-2xl max-h-[calc(100dvh-2rem-var(--safe-top)-var(--safe-bottom))] overflow-y-auto"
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
            <TextField label={t('queue.orderLabel')} value={orderLabel} maxLength={100} onValueChange={setOrderLabel} />
            {/* Archive name */}
            <p className="text-sm text-bambu-gray">
              <span className="block text-bambu-gray mb-1">{translateInterface("orders.runtimeInterface.printJob")}</span>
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

            {/* Plate selection - first so users know filament requirements before selecting printers */}
            <PlateSelector
              plates={plates}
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
              onSelectAll={!isEditing ? () => setSelectedPlates(new Set(plates.map(p => p.index))) : undefined}
              onDeselectAll={!isEditing ? () => setSelectedPlates(new Set()) : undefined}
              multiSelect={!isEditing}
              quantities={usePerPlateQuantities ? plateQuantities : undefined}
              onQuantityChange={usePerPlateQuantities
                ? (plateIndex, value) => setPlateQuantities(prev => ({ ...prev, [plateIndex]: value }))
                : undefined}
            />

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
                onPlateChange={(fileId, plateId) =>
                  setCandidatePlates((prev) => ({ ...prev, [fileId]: plateId }))
                }
                onPlatesReadyChange={setCandidatePlatesReady}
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
                filamentReqs={effectiveFilamentReqs}
                onAutoConfigurePrinter={multiPrinterMapping.autoConfigurePrinter}
                onUpdatePrinterConfig={multiPrinterMapping.updatePrinterConfig}
                assignmentMode={assignmentMode}
                onAssignmentModeChange={setAssignmentMode}
                targetModel={targetModel}
                onTargetModelChange={setTargetModel}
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
            {showFilamentOverride && effectiveFilamentReqs && (
              <FilamentOverride
                filamentReqs={effectiveFilamentReqs}
                availableFilaments={effectiveAvailableFilaments ?? []}
                canPickInventorySpool={canPickInventorySpool}
                overrides={filamentOverrides}
                onChange={setFilamentOverrides}
                forceColorMatch={forceColorMatch}
                onForceColorMatchChange={(slotId, value) =>
                  setForceColorMatch((prev) => ({ ...prev, [slotId]: value }))
                }
              />
            )}

            {/* Compatibility warning when sliced model doesn't match selected printer */}
            {!isSeparateJobs && slicedForModel && assignmentMode === 'printer' && selectedPrinters.length === 1 && (() => {
              const selectedPrinter = printers?.find(p => p.id === selectedPrinters[0]);
              if (selectedPrinter && selectedPrinter.model && slicedForModel !== selectedPrinter.model) {
                return (
                  <div className="p-3 mb-2 bg-yellow-50 dark:bg-yellow-500/10 border border-yellow-300 dark:border-yellow-500/30 rounded-lg flex items-center gap-2">
                    <AlertTriangle className="w-4 h-4 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
                    <span className="text-sm text-yellow-700 dark:text-yellow-400">
                      {translateInterface("orders.runtimeInterface.fileWasSlicedFor")} {slicedForModel}{translateInterface("orders.runtimeInterface.butPrintingOn")} {selectedPrinter.model}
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
                const mismatched = filesNotSlicedFor(candidates, printerModel);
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
                  {translateInterface("orders.runtimeInterface.archiveDataUnavailableTheSourceFileMayHaveBeenDeletedFilamentMappingIs")}
                </p>
              </div>
            )}

            {/* Filament mapping - only show when single printer selected */}
            {showFilamentMapping && !archiveDataMissing && selectedPrinters.length === 1 && (
              <FilamentMapping
                printerId={effectivePrinterId!}
                filamentReqs={effectiveFilamentReqs}
                manualMappings={manualMappings}
                onManualMappingChange={(next) => {
                  setSharedMappingPrinterId(effectivePrinterId!);
                  setManualMappings(next);
                }}
                defaultExpanded={!!initialSelectedPrinterIds?.length || (settings?.per_printer_mapping_expanded ?? false)}
                currencySymbol={currencySymbol}
                defaultCostPerKg={defaultCostPerKg}
                forceColorMatch={forceColorMatch}
                forceRequirements={filamentOverrides}
                savedMapping={queueItem?.printer_id === effectivePrinterId && initialPlateId === selectedPlate
                  ? queueItem.ams_mapping : undefined}
                onForceColorMatchChange={(slotId, value) =>
                  setForceColorMatch((prev) => ({ ...prev, [slotId]: value }))
                }
              />
            )}

            {/* Print options */}
            {(mode === 'create' || effectivePrinterCount > 0 || (assignmentMode === 'model' && targetModel)) && (
              <PrintOptionsPanel
                options={printOptions}
                onChange={setPrintOptions}
                defaultExpanded={!!initialSelectedPrinterIds?.length}
                showNozzleOffsetCali={showNozzleOffsetCali}
              />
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
                <NumberField
                  id="printQuantity"
                  min={1}
                  max={999}
                  value={quantity}
                  onChange={(e) => setQuantity(Math.max(1, Math.min(999, parseInt(e.target.value) || 1)))}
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

            {/* Schedule options */}
            <ScheduleOptionsPanel
              options={scheduleOptions}
              onChange={setScheduleOptions}
              timeFormat={settings?.time_format || 'system'}
              canControlPrinter={hasPermission('printers:control')}
              showStagger={!isEditing && assignmentMode === 'printer' && selectedPrinters.length > 1}
              printerCount={selectedPrinters.length}
              hasGcodeSnippets={!!settings?.has_gcode_snippets}
            />

            {/* Error message */}
            {updateQueueMutation.isError && (
              <div className="mb-4 p-3 bg-red-100 dark:bg-red-500/20 border border-red-500/50 rounded-lg text-sm text-red-700 dark:text-red-400">
                {(updateQueueMutation.error as Error)?.message || translateInterface("orders.runtimeInterface.failedToCompleteOperation")}
              </div>
            )}

            {!isMultiFile && isMultiPlate && plates.length > 1 && (
              <SelectedPlatesSummary plates={plates} selected={selectedPlates} />
            )}

            {waitingForAmsStatus && (
              <div className="mb-4 p-3 bg-blue-100 dark:bg-blue-500/20 border border-blue-500/50 rounded-lg text-sm text-blue-700 dark:text-blue-400 flex items-center gap-2">
                <Loader2 className="w-4 h-4 animate-spin" />
                {t('printModal.waitingForAmsStatus', {
                  printer: printers?.find((p) => p.id === effectivePrinterId)?.name ?? '',
                })}
              </div>
            )}

            {/* Actions */}
            <div className="flex gap-3 pt-2">
              <Button type="button" variant="secondary" onClick={onClose} className="flex-1" disabled={isSubmitting}>
                {translateInterface("common.cancel")}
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
            const acknowledgedPrinters = [...new Set(filamentWarningItems.map(item => item.printerId))];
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
