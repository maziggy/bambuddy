import { useState, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useQueryClient, useQueries } from '@tanstack/react-query';
import {
  Printer as PrinterIcon,
  Loader2,
  AlertCircle,
  AlertTriangle,
  Check,
  Circle,
  RefreshCw,
  Wand2,
  Users,
  Search,
} from 'lucide-react';
import { api, type PrinterStatus } from '../../api/client';
import { getColorName } from '../../utils/colors';
import { isGcodeCompatible } from '../../utils/printer';
import { fitsAccepted, hasColorChoice, joinColorNames } from '../../utils/approvedColors';
import {
  normalizeColorForCompare,
  colorsAreSimilar,
  filamentTypesCompatible,
  filterFilamentsByNozzle,
} from '../../utils/amsHelpers';
import type { PrinterSelectorProps, AssignmentMode } from './types';
import { takesAnyNozzle, type PrinterMappingResult, type PerPrinterConfig } from '../../hooks/useMultiPrinterFilamentMapping';
import { slotTypeLoaded, type FilamentRequirement, type LoadedFilament } from '../../hooks/useFilamentMapping';

interface PrinterSelectorWithMappingProps extends PrinterSelectorProps {
  /** Per-printer mapping results (only used when multiple printers selected) */
  printerMappingResults?: PrinterMappingResult[];
  /** Filament requirements for the print */
  filamentReqs?: { filaments: FilamentRequirement[] };
  /** Callback to auto-configure a printer */
  onAutoConfigurePrinter?: (printerId: number) => void;
  /** Callback to update printer config */
  onUpdatePrinterConfig?: (printerId: number, config: Partial<PerPrinterConfig>) => void;
  /** Current assignment mode */
  assignmentMode?: AssignmentMode;
  /** Handler for assignment mode change */
  onAssignmentModeChange?: (mode: AssignmentMode) => void;
  /** Selected target model (when assignmentMode is 'model') */
  targetModel?: string | null;
  /** Handler for target model change */
  onTargetModelChange?: (model: string | null) => void;
  /** Selected target location (when assignmentMode is 'model') */
  targetLocation?: string | null;
  /** Handler for target location change */
  onTargetLocationChange?: (location: string | null) => void;
  /** Suggested model from sliced file (for pre-selection) */
  slicedForModel?: string | null;
  /** More models a model-targeted job may also run on (#2590) */
  extraModels?: string[];
  /** Handler for the more-models change */
  onExtraModelsChange?: (models: string[]) => void;
}

/** From this many printers on, the list gets a name search (#2590). */
const SEARCH_FROM_PRINTERS = 6;

/** States where the printer is available to accept a new print */
const AVAILABLE_STATES = new Set(['IDLE', 'FINISH', 'FAILED']);

/**
 * Inline AMS mapping editor for a single printer.
 */
function InlineMappingEditor({
  printerResult,
  filamentReqs,
  onUpdateConfig,
}: {
  printerResult: PrinterMappingResult;
  filamentReqs: FilamentRequirement[];
  onUpdateConfig: (config: Partial<PerPrinterConfig>) => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [isRefreshing, setIsRefreshing] = useState(false);

  const handleSlotChange = (slotId: number, value: string) => {
    if (slotId <= 0) return;

    const newMappings = { ...printerResult.config.manualMappings };
    const picked = (printerResult.config.pickedSlots ?? []).filter((id) => id !== slotId);
    if (value === '') {
      delete newMappings[slotId];
    } else {
      newMappings[slotId] = parseInt(value, 10);
      picked.push(slotId);
    }

    onUpdateConfig({
      useDefault: false,
      manualMappings: newMappings,
      autoConfigured: false,
      pickedSlots: picked,
    });
  };

  const handleRefresh = async () => {
    setIsRefreshing(true);
    try {
      await api.refreshPrinterStatus(printerResult.printerId);
      await new Promise((r) => setTimeout(r, 500));
      await queryClient.refetchQueries({ queryKey: ['printer-status', printerResult.printerId] });
    } finally {
      setIsRefreshing(false);
    }
  };

  // Compute current slot assignments
  const slotAssignments = filamentReqs.map((req) => {
    const slotId = req.slot_id || 0;
    const currentMapping = printerResult.config.manualMappings[slotId];

    let loaded: LoadedFilament | undefined;
    let isManual = false;

    if (currentMapping !== undefined) {
      loaded = printerResult.loadedFilaments.find((f) => f.globalTrayId === currentMapping);
      isManual = true;
    } else {
      // The tray the mapping sends for this slot, so the editor shows what is
      // printed: matching each slot on its own let two slots show one tray and
      // missed the two-pass fallback (#3917).
      const trayId = printerResult.finalMapping?.[slotId - 1];
      loaded =
        trayId !== undefined && trayId >= 0
          ? printerResult.loadedFilaments.find((f) => f.globalTrayId === trayId)
          : undefined;
    }

    // Determine status
    let status: 'match' | 'type_only' | 'mismatch' = 'mismatch';
    if (loaded) {
      const typeMatch = filamentTypesCompatible(loaded.type, req.type);
      const colorMatch = hasColorChoice(req)
        ? fitsAccepted(req.accepted, loaded.color, loaded.trayInfoIdx)
        : normalizeColorForCompare(loaded.color) === normalizeColorForCompare(req.color) ||
          colorsAreSimilar(loaded.color, req.color);

      if (typeMatch && colorMatch) {
        status = 'match';
      } else if (typeMatch) {
        status = 'type_only';
      }
    } else if (
      hasColorChoice(req) &&
      slotTypeLoaded(
        req,
        printerResult.loadedFilaments,
        takesAnyNozzle(printerResult.loadedFilaments, printerResult.status?.fila_switch?.installed === true),
      )
    ) {
      // None of the approved colours is loaded, but the type is (#3721).
      status = 'type_only';
    }

    return { req, loaded, status, isManual };
  });

  return (
    <div className="mt-2 bg-bambu-dark rounded-lg p-3 space-y-2">
      <div className="flex items-center justify-between mb-2">
        <span className="text-xs text-bambu-gray">{t('printModal.printerSelector.customSlotMapping')}</span>
        <button
          type="button"
          onClick={handleRefresh}
          className="flex items-center gap-1 px-2 py-0.5 text-xs rounded border border-bambu-gray/30 hover:border-bambu-gray hover:bg-bambu-dark-tertiary transition-colors text-bambu-gray hover:text-white"
          disabled={isRefreshing}
        >
          <RefreshCw className={`w-3 h-3 ${isRefreshing ? 'animate-spin' : ''}`} />
          <span>{t('printModal.reRead')}</span>
        </button>
      </div>

      {slotAssignments.map(({ req, loaded, status, isManual }, idx) => (
        // Below `sm` the slot select gets a line of its own, as on the
        // single-printer mapping row (#3294).
        <div
          key={idx}
          className="grid items-center gap-2 text-xs grid-cols-[16px_minmax(0,1fr)_16px] sm:grid-cols-[16px_minmax(70px,1fr)_auto_2fr_16px]"
        >
          <span
            title={t('printModal.requiredTooltip', {
              name: req.type,
              color: joinColorNames(
                [getColorName(req.color), ...(req.accepted ?? []).slice(1).map((c) => c.color_name || getColorName(c.color))],
                t('queueTodo.or'),
              ),
            })}
          >
            <Circle className="w-3 h-3" fill={req.color} stroke={req.color} />
          </span>
          {/* Only the name truncates; the gram usage is pinned (shrink-0) so
              it never clips on narrow/mobile widths (#2669). */}
          <span className="text-white flex items-center gap-1 min-w-0 col-span-2 sm:col-span-1">
            <span className="truncate min-w-0" title={req.type}>{req.type}</span>
            <span className="text-bambu-gray shrink-0 whitespace-nowrap">({req.used_grams}g)</span>
          </span>
          <span className="text-bambu-gray">→</span>
          <select
            value={loaded?.globalTrayId ?? ''}
            onChange={(e) => handleSlotChange(req.slot_id || 0, e.target.value)}
            className={`flex-1 min-w-0 px-2 py-1 rounded border text-xs bg-bambu-dark-secondary focus:outline-none focus:ring-1 focus:ring-bambu-green ${
              status === 'match'
                ? 'border-bambu-green/50 text-bambu-green'
                : status === 'type_only'
                ? 'border-yellow-500 dark:border-yellow-400/50 text-yellow-700 dark:text-yellow-400'
                : 'border-orange-500 dark:border-orange-400/50 text-orange-700 dark:text-orange-400'
            } ${isManual ? 'ring-1 ring-blue-400/50' : ''}`}
            title={isManual ? t('printModal.manuallySelected') : t('printModal.autoMatched')}
          >
            <option value="" className="bg-bambu-dark text-bambu-gray">
              {t('printModal.printerSelector.selectSlotOption')}
            </option>
            {filterFilamentsByNozzle(printerResult.loadedFilaments, req.nozzle_id)
              .map((f) => (
              // Listed but not selectable: the group may not use it (#3522).
              <option key={f.globalTrayId} value={f.globalTrayId} disabled={f.blocked} className="bg-bambu-dark text-white">
                {f.label}: {f.traySubBrands || f.type} ({f.colorName})
              </option>
            ))}
          </select>
          {status === 'match' ? (
            <Check className="w-3 h-3 text-bambu-green" />
          ) : status === 'type_only' ? (
            <span title={t('printModal.sameTypeDifferentColor')}>
              <AlertTriangle className="w-3 h-3 text-yellow-600 dark:text-yellow-400" />
            </span>
          ) : (
            <span title={t('printModal.filamentTypeNotLoaded')}>
              <AlertTriangle className="w-3 h-3 text-orange-600 dark:text-orange-400" />
            </span>
          )}
        </div>
      ))}
    </div>
  );
}

/**
 * Printer selection component with grid-based UI.
 * Supports single or multi-select modes.
 * When multiple printers are selected, shows per-printer mapping overrides.
 */
export function PrinterSelector({
  printers,
  selectedPrinterIds,
  onMultiSelect,
  isLoading = false,
  allowMultiple = false,
  showInactive = false,
  disableBusy = false,
  printerMappingResults,
  filamentReqs,
  onAutoConfigurePrinter,
  onUpdatePrinterConfig,
  assignmentMode = 'printer',
  onAssignmentModeChange,
  targetModel,
  onTargetModelChange,
  targetLocation,
  onTargetLocationChange,
  slicedForModel,
  extraModels = [],
  onExtraModelsChange,
}: PrinterSelectorWithMappingProps) {
  const { t } = useTranslation();
  // State for showing all printers vs only matching model
  const [showAllPrinters, setShowAllPrinters] = useState(false);
  // Narrowing a long list (#2590): by name, model or IP, and by location
  const [search, setSearch] = useState('');
  const [locationFilter, setLocationFilter] = useState<string | null>(null);

  // Filter printers based on showInactive flag
  const activePrinters = showInactive ? printers : printers.filter((p) => p.is_active);

  // Fetch printer statuses to determine busy/idle state
  const statusQueries = useQueries({
    queries: activePrinters.map((printer) => ({
      queryKey: ['printerStatus', printer.id],
      queryFn: () => api.getPrinterStatus(printer.id),
      staleTime: 5000,
    })),
  });

  // Build a map of printer ID -> status for quick lookup
  const printerStatusMap = useMemo(() => {
    const map = new Map<number, PrinterStatus>();
    activePrinters.forEach((printer, idx) => {
      const query = statusQueries[idx];
      if (query?.data) {
        map.set(printer.id, query.data);
      }
    });
    return map;
  }, [activePrinters, statusQueries]);

  const isPrinterBusy = (printerId: number): boolean => {
    const status = printerStatusMap.get(printerId);
    if (!status) return false; // Unknown state — don't block
    if (!status.connected) return true;
    return !AVAILABLE_STATES.has(status.state ?? '');
  };

  const getPrinterStateLabel = (printerId: number): string | null => {
    const status = printerStatusMap.get(printerId);
    if (!status) return null;
    if (!status.connected) return t('printers.status.offline');
    const state = status.state;
    if (!state) return null;
    if (state === 'RUNNING') return status.stg_cur_name || t('printers.status.printing');
    if (state === 'PREPARE') return t('printModal.printerSelector.statePreparing');
    if (state === 'PAUSE') return t('printers.status.paused');
    if (state === 'IDLE') return t('printers.status.idle');
    if (state === 'FINISH') return t('printers.status.finished');
    if (state === 'FAILED') return t('printModal.printerSelector.stateFailed');
    return state;
  };

  // Filter by sliced model (only in printer mode, when slicedForModel is set).
  // Printers of a model whose G-code is interchangeable stay in (#2590): an
  // X1C file lists the P1S printers too, marked as compatible.
  const modelPrinters = useMemo(() => {
    if (assignmentMode !== 'printer' || !slicedForModel || showAllPrinters) {
      return activePrinters;
    }
    const matching = activePrinters.filter((p) => isGcodeCompatible(slicedForModel, p.model));
    // If no matching printers, show all
    return matching.length > 0 ? matching : activePrinters;
  }, [activePrinters, assignmentMode, slicedForModel, showAllPrinters]);

  // Check if there are hidden printers due to model filtering
  const hiddenPrinterCount = activePrinters.length - modelPrinters.length;

  // Locations of the listed printers, for the location filter (#2590)
  const printerLocations = useMemo(
    () => [...new Set(modelPrinters.map((p) => p.location).filter((l): l is string => Boolean(l)))].sort(),
    [modelPrinters],
  );
  const activeLocation = locationFilter && printerLocations.includes(locationFilter) ? locationFilter : null;
  const showSearch = modelPrinters.length >= SEARCH_FROM_PRINTERS;

  // What the list shows: the model filter, then the search and location.
  // A selected printer stays listed, so a pick can always be undone.
  const displayPrinters = useMemo(() => {
    const query = showSearch ? search.trim().toLowerCase() : '';
    if (!query && !activeLocation) return modelPrinters;
    return modelPrinters.filter(
      (p) =>
        selectedPrinterIds.includes(p.id) ||
        ((!activeLocation || p.location === activeLocation) &&
          (!query || [p.name, p.model, p.ip_address].some((v) => v?.toLowerCase().includes(query)))),
    );
  }, [modelPrinters, search, showSearch, activeLocation, selectedPrinterIds]);

  // Get unique models from available printers (for model-based assignment)
  const uniqueModels = useMemo(() => {
    const models = activePrinters
      .map(p => p.model)
      .filter((m): m is string => Boolean(m));
    return [...new Set(models)].sort();
  }, [activePrinters]);

  // Models a job for targetModel may also run on (#2590): the other models
  // of its G-code family that have printers, and the file allows too.
  const familyModels = useMemo(() => {
    if (!targetModel) return [];
    return uniqueModels.filter(
      (m) =>
        m.toLowerCase() !== targetModel.toLowerCase() &&
        isGcodeCompatible(targetModel, m) &&
        isGcodeCompatible(slicedForModel, m),
    );
  }, [uniqueModels, targetModel, slicedForModel]);
  const chosenModels = useMemo(
    () => (targetModel ? [targetModel, ...extraModels.filter((m) => familyModels.includes(m))] : []),
    [targetModel, extraModels, familyModels],
  );

  // Get unique locations for the chosen target models (for location filtering)
  const uniqueLocations = useMemo(() => {
    if (!targetModel) return [];
    const locations = activePrinters
      .filter(p => p.model && chosenModels.includes(p.model) && p.location)
      .map(p => p.location)
      .filter((l): l is string => Boolean(l));
    return [...new Set(locations)].sort();
  }, [activePrinters, targetModel, chosenModels]);

  // Check if model-based assignment is available (need callbacks and multiple printers of same model)
  const modelAssignmentAvailable = onAssignmentModeChange && onTargetModelChange && uniqueModels.length > 0;

  const showMappingOptions = allowMultiple &&
    selectedPrinterIds.length > 1 &&
    printerMappingResults &&
    filamentReqs?.filaments &&
    filamentReqs.filaments.length > 0 &&
    onAutoConfigurePrinter &&
    onUpdatePrinterConfig;

  if (isLoading) {
    return (
      <div className="flex justify-center py-8">
        <Loader2 className="w-6 h-6 text-bambu-green animate-spin" />
      </div>
    );
  }

  if (modelPrinters.length === 0) {
    return (
      <div className="flex items-center gap-2 text-red-700 dark:text-red-400 text-sm mb-4">
        <AlertCircle className="w-4 h-4" />
        {showInactive ? t('printModal.noPrintersAvailable') : t('printModal.printerSelector.noActivePrintersAvailable')}
      </div>
    );
  }

  const handlePrinterClick = (printerId: number) => {
    if (disableBusy && isPrinterBusy(printerId)) return;

    if (allowMultiple) {
      if (selectedPrinterIds.includes(printerId)) {
        onMultiSelect(selectedPrinterIds.filter((id) => id !== printerId));
      } else {
        onMultiSelect([...selectedPrinterIds, printerId]);
      }
    } else {
      onMultiSelect([printerId]);
    }
  };

  // A printer of another model runs whatever it is sent (#3843): G-code for an
  // incompatible model is refused, as for a model target (#2578).
  const isIncompatible = (printer: { model?: string | null }) => !isGcodeCompatible(slicedForModel, printer.model);

  const handleSelectAll = () => {
    const selectable = displayPrinters.filter(
      (p) => !(disableBusy && isPrinterBusy(p.id)) && !isIncompatible(p),
    );
    onMultiSelect(selectable.map((p) => p.id));
  };

  const handleDeselectAll = () => {
    onMultiSelect([]);
  };

  const handleOverrideToggle = (printerId: number, enabled: boolean, e: React.MouseEvent) => {
    e.stopPropagation();
    if (!onAutoConfigurePrinter || !onUpdatePrinterConfig) return;

    if (enabled) {
      onAutoConfigurePrinter(printerId);
    } else {
      onUpdatePrinterConfig(printerId, {
        useDefault: true,
        manualMappings: {},
        autoConfigured: false,
        pickedSlots: [],
      });
    }
  };

  const isSelected = (printerId: number) => selectedPrinterIds.includes(printerId);
  const selectedCount = selectedPrinterIds.length;

  const getPrinterMappingResult = (printerId: number) => {
    return printerMappingResults?.find((r) => r.printerId === printerId);
  };

  return (
    <div className="space-y-2 mb-6">
      {/* Assignment mode toggle (model vs specific printer) */}
      {modelAssignmentAvailable && (
        <div className="flex gap-2 mb-4">
          <button
            type="button"
            onClick={() => {
              onAssignmentModeChange!('printer');
              onTargetModelChange!(null);
              onExtraModelsChange?.([]);
            }}
            className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-lg border transition-colors ${
              assignmentMode === 'printer'
                ? 'border-bambu-green bg-bambu-green/10 text-white'
                : 'border-bambu-dark-tertiary bg-bambu-dark text-bambu-gray hover:border-bambu-gray'
            }`}
          >
            <PrinterIcon className="w-4 h-4" />
            <span className="text-sm">{t('printModal.printerSelector.specificPrinter')}</span>
          </button>
          <button
            type="button"
            onClick={() => {
              onAssignmentModeChange!('model');
              onMultiSelect([]);
              // Pre-select the sliced-for model when it has printers. NEVER
              // silently fall back to another model (#2578): uniqueModels is
              // alphabetically sorted, so the old `uniqueModels[0]` default
              // quietly targeted e.g. H2D for an X1C-sliced file whenever the
              // metadata hadn't loaded yet. Leave it unset and let the user
              // pick from the dropdown instead.
              const defaultModel = slicedForModel && uniqueModels.includes(slicedForModel)
                ? slicedForModel
                : null;
              onTargetModelChange!(defaultModel);
            }}
            className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-lg border transition-colors ${
              assignmentMode === 'model'
                ? 'border-bambu-green bg-bambu-green/10 text-white'
                : 'border-bambu-dark-tertiary bg-bambu-dark text-bambu-gray hover:border-bambu-gray'
            }`}
          >
            <Users className="w-4 h-4" />
            {/* In model mode the label must reflect the ACTUAL scheduler
                target, not the slice metadata — an edited queue item can
                target a different model than the file was sliced for (#2578). */}
            <span className="text-sm">
              {t('printModal.printerSelector.anyModel', {
                model: (assignmentMode === 'model' ? targetModel : null) || slicedForModel || t('printers.model'),
              })}
            </span>
          </button>
        </div>
      )}

      {/* Model selection and location filter (when in model mode) */}
      {assignmentMode === 'model' && modelAssignmentAvailable && (
        <div className="space-y-3 mb-4">
          {/* Model selector — always visible in model mode so a wrong target
              on an existing queue item can be seen and fixed (#2578).
              Incompatible models are disabled: G-code sliced for one model
              must only go to that model or its interchange family. */}
          <div>
            <label className="block text-xs text-bambu-gray mb-1">
              {t('printModal.printerSelector.targetModel')}
              {slicedForModel && <span className="ml-2 text-bambu-gray/70">{t('printModal.printerSelector.slicedForHint', { model: slicedForModel })}</span>}
            </label>
            <select
              value={targetModel || ''}
              onChange={(e) => {
                onTargetModelChange!(e.target.value || null);
                // The more models were picked for the old target's family
                onExtraModelsChange?.([]);
                // Clear location when model changes
                if (onTargetLocationChange) {
                  onTargetLocationChange(null);
                }
              }}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
            >
              <option value="">{t('printModal.printerSelector.selectModelOption')}</option>
              {uniqueModels.map((model) => {
                const compatible = isGcodeCompatible(slicedForModel, model);
                return (
                  <option key={model} value={model} disabled={!compatible}>
                    {model}
                    {!compatible ? t('printModal.printerSelector.incompatibleGcodeSuffix', { model: slicedForModel }) : ''}
                  </option>
                );
              })}
            </select>
          </div>

          {/* More models of the same G-code family (#2590): the job goes to
              the first free printer of any ticked model. */}
          {targetModel && familyModels.length > 0 && onExtraModelsChange && (
            <div>
              <span className="block text-xs text-bambu-gray mb-1">{t('printModal.printerSelector.alsoModels')}</span>
              <div className="flex flex-wrap gap-x-4 gap-y-1">
                {familyModels.map((model) => (
                  <label key={model} className="flex items-center gap-2 text-sm text-white cursor-pointer">
                    <input
                      type="checkbox"
                      checked={extraModels.includes(model)}
                      onChange={(e) =>
                        onExtraModelsChange(
                          e.target.checked
                            ? [...extraModels.filter((m) => familyModels.includes(m)), model]
                            : extraModels.filter((m) => m !== model),
                        )
                      }
                      className="w-3.5 h-3.5 rounded border-bambu-gray/30 bg-bambu-dark-secondary text-bambu-green focus:ring-bambu-green focus:ring-offset-0"
                    />
                    {model}
                  </label>
                ))}
              </div>
            </div>
          )}

          {/* Cross-model state on an existing row: same file/target mismatch
              the specific-printer path already warns about (#2578). */}
          {slicedForModel && targetModel && targetModel !== slicedForModel && (
            isGcodeCompatible(slicedForModel, targetModel) ? (
              <div className="p-3 bg-yellow-50 dark:bg-yellow-500/10 border border-yellow-300 dark:border-yellow-500/30 rounded-lg flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
                <span className="text-sm text-yellow-700 dark:text-yellow-400">
                  {t('printModal.printerSelector.crossModelWarning', { sliced: slicedForModel, target: targetModel })}
                </span>
              </div>
            ) : (
              <div className="p-3 bg-red-50 dark:bg-red-500/10 border border-red-300 dark:border-red-500/30 rounded-lg flex items-center gap-2">
                <AlertCircle className="w-4 h-4 text-red-600 dark:text-red-400 flex-shrink-0" />
                <span className="text-sm text-red-700 dark:text-red-400">
                  {t('printModal.printerSelector.crossModelBlocked', { sliced: slicedForModel, target: targetModel })}
                </span>
              </div>
            )
          )}

          {/* Location filter (only show when target model is selected and locations exist) */}
          {targetModel && uniqueLocations.length > 0 && onTargetLocationChange && (
            <div>
              <label className="block text-xs text-bambu-gray mb-1">{t('printModal.printerSelector.locationFilter')}</label>
              <select
                value={targetLocation || ''}
                onChange={(e) => onTargetLocationChange(e.target.value || null)}
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
              >
                <option value="">{t('printModal.printerSelector.anyLocation')}</option>
                {uniqueLocations.map((location) => (
                  <option key={location} value={location}>
                    {location}
                  </option>
                ))}
              </select>
            </div>
          )}

          {/* Info text */}
          {targetModel && (
            <p className="text-xs text-bambu-gray">
              {targetLocation
                ? t('printModal.printerSelector.schedulerInfoLocation', { model: chosenModels.join(' / '), location: targetLocation })
                : t('printModal.printerSelector.schedulerInfo', { model: chosenModels.join(' / ') })}
            </p>
          )}
        </div>
      )}

      {/* Show hidden printers toggle */}
      {assignmentMode === 'printer' && hiddenPrinterCount > 0 && !showAllPrinters && (
        <button
          type="button"
          onClick={() => setShowAllPrinters(true)}
          className="text-xs text-bambu-gray hover:text-white transition-colors mb-2 flex items-center gap-1"
        >
          <AlertTriangle className="w-3 h-3 text-yellow-600 dark:text-yellow-400" />
          {t('printModal.printerSelector.hiddenPrinters', { count: hiddenPrinterCount })}
          <span className="underline">{t('printModal.printerSelector.showAll')}</span>
        </button>
      )}

      {/* Show matching only toggle */}
      {assignmentMode === 'printer' && showAllPrinters && slicedForModel && (
        <button
          type="button"
          onClick={() => setShowAllPrinters(false)}
          className="text-xs text-bambu-gray hover:text-white transition-colors mb-2"
        >
          <span className="underline">{t('printModal.printerSelector.showOnlyModel', { model: slicedForModel })}</span>
        </button>
      )}

      {/* Search and location filter for a long list (#2590) */}
      {assignmentMode === 'printer' && (showSearch || printerLocations.length > 1) && (
        <div className="flex flex-col sm:flex-row gap-2 mb-2">
          {showSearch && (
            <div className="relative flex-1">
              <Search className="w-4 h-4 text-bambu-gray absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t('printModal.printerSelector.searchPrinters')}
                aria-label={t('printModal.printerSelector.searchPrinters')}
                className="w-full pl-8 pr-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
              />
            </div>
          )}
          {printerLocations.length > 1 && (
            <select
              value={activeLocation ?? ''}
              onChange={(e) => setLocationFilter(e.target.value || null)}
              aria-label={t('printModal.printerSelector.locationFilter')}
              className="sm:w-48 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
            >
              <option value="">{t('printModal.printerSelector.anyLocation')}</option>
              {printerLocations.map((location) => (
                <option key={location} value={location}>
                  {location}
                </option>
              ))}
            </select>
          )}
        </div>
      )}

      {/* Nothing left after the search or location filter */}
      {assignmentMode === 'printer' && displayPrinters.length === 0 && (
        <p className="text-xs text-bambu-gray py-2">{t('printModal.printerSelector.noPrintersMatch')}</p>
      )}

      {/* Multi-select header (only in printer mode) */}
      {assignmentMode === 'printer' && allowMultiple && displayPrinters.length > 1 && (
        <div className="flex items-center justify-between text-xs text-bambu-gray mb-2">
          <span>
            {selectedCount === 0
              ? t('printModal.printerSelector.selectPrinters')
              : t('printModal.printerSelector.printersSelected', { count: selectedCount })}
          </span>
          <div className="flex gap-2">
            {selectedCount < displayPrinters.length && (
              <button
                type="button"
                onClick={handleSelectAll}
                className="text-bambu-green hover:text-bambu-green/80 transition-colors"
              >
                {t('printModal.printerSelector.selectAll')}
              </button>
            )}
            {selectedCount > 0 && (
              <button
                type="button"
                onClick={handleDeselectAll}
                className="text-bambu-gray hover:text-white transition-colors"
              >
                {t('common.clear')}
              </button>
            )}
          </div>
        </div>
      )}

      {/* Printer list (only in printer mode) */}
      {assignmentMode === 'printer' && displayPrinters.map((printer) => {
        const selected = isSelected(printer.id);
        const mappingResult = getPrinterMappingResult(printer.id);
        const hasOverride = mappingResult && !mappingResult.config.useDefault;
        const busy = isPrinterBusy(printer.id);
        const incompatible = isIncompatible(printer);
        // Still clickable while selected, so a pick it can't run can be undone
        const disabled = (disableBusy && busy) || (incompatible && !selected);
        const stateLabel = getPrinterStateLabel(printer.id);

        return (
          <div key={printer.id}>
            {/* Printer selection button */}
            <button
              type="button"
              onClick={() => handlePrinterClick(printer.id)}
              disabled={disabled}
              className={`w-full flex items-center gap-3 p-3 rounded-lg border transition-colors ${
                disabled
                  ? 'border-bambu-dark-tertiary bg-bambu-dark opacity-50 cursor-not-allowed'
                  : selected
                  ? 'border-bambu-green bg-bambu-green/10'
                  : 'border-bambu-dark-tertiary bg-bambu-dark hover:border-bambu-gray'
              } ${!printer.is_active ? 'opacity-60' : ''}`}
            >
              <div
                className={`p-2 rounded-lg ${
                  disabled ? 'bg-bambu-dark-tertiary' : selected ? 'bg-bambu-green/20' : 'bg-bambu-dark-tertiary'
                }`}
              >
                <PrinterIcon
                  className={`w-5 h-5 ${
                    disabled ? 'text-bambu-gray/50' : selected ? 'text-bambu-green' : 'text-bambu-gray'
                  }`}
                />
              </div>
              <div className="text-left flex-1">
                <p className={`font-medium ${disabled ? 'text-bambu-gray' : 'text-white'}`}>
                  {printer.name}
                  {!printer.is_active && <span className="text-bambu-gray text-xs ml-2">{t('printModal.printerSelector.inactive')}</span>}
                </p>
                <p className="text-xs text-bambu-gray">
                  {printer.model || t('printModal.variants.unknownModel')} • {printer.ip_address}
                  {!incompatible && slicedForModel && printer.model && printer.model !== slicedForModel && (
                    <span className="text-bambu-green">
                      {t('printModal.printerSelector.compatibleGcodeSuffix', { model: slicedForModel })}
                    </span>
                  )}
                  {incompatible && (
                    <span className="text-red-600 dark:text-red-400">
                      {t('printModal.printerSelector.incompatibleGcodeSuffix', { model: slicedForModel })}
                    </span>
                  )}
                </p>
              </div>
              {stateLabel && (
                <span className={`text-xs px-2 py-0.5 rounded-full ${
                  busy
                    ? 'bg-yellow-100 dark:bg-yellow-500/20 text-yellow-700 dark:text-yellow-400'
                    : 'bg-bambu-green/20 text-bambu-green'
                }`}>
                  {stateLabel}
                </span>
              )}
              {allowMultiple && (
                <div
                  className={`w-5 h-5 rounded border-2 flex items-center justify-center transition-colors ${
                    disabled
                      ? 'border-bambu-gray/30'
                      : selected
                      ? 'bg-bambu-green border-bambu-green'
                      : 'border-bambu-gray/50'
                  }`}
                >
                  {selected && <Check className="w-3 h-3 text-white" />}
                </div>
              )}
            </button>

            {/* Per-printer override checkbox + mapping (only when selected and multi-printer) */}
            {selected && showMappingOptions && mappingResult && (
              <div className="ml-4 mt-2 mb-3">
                {/* Override checkbox row */}
                <div className="flex items-center gap-2">
                  <label
                    className="flex items-center gap-2 cursor-pointer"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <input
                      type="checkbox"
                      checked={hasOverride}
                      onChange={(e) => handleOverrideToggle(printer.id, e.target.checked, e as unknown as React.MouseEvent)}
                      className="w-3.5 h-3.5 rounded border-bambu-gray/30 bg-bambu-dark-secondary text-bambu-green focus:ring-bambu-green focus:ring-offset-0"
                    />
                    <span className="text-xs text-bambu-gray">{t('printModal.printerSelector.customMapping')}</span>
                  </label>

                  {/* Match status indicator */}
                  <span className={`text-xs ml-2 ${
                    mappingResult.matchStatus === 'full'
                      ? 'text-bambu-green'
                      : mappingResult.matchStatus === 'partial'
                      ? 'text-yellow-700 dark:text-yellow-400'
                      : 'text-orange-700 dark:text-orange-400'
                  }`}>
                    {t('printModal.printerSelector.matchedCount', { matched: mappingResult.exactMatches, total: mappingResult.totalSlots })}
                  </span>

                  {/* Loading indicator */}
                  {mappingResult.isLoading && (
                    <RefreshCw className="w-3 h-3 text-bambu-gray animate-spin" />
                  )}

                  {/* Auto-configure button (when override is enabled) */}
                  {hasOverride && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        onAutoConfigurePrinter!(printer.id);
                      }}
                      className="ml-auto flex items-center gap-1 px-2 py-0.5 text-xs rounded border border-bambu-gray/30 hover:border-bambu-gray hover:bg-bambu-dark-tertiary transition-colors text-bambu-gray hover:text-white"
                    >
                      <Wand2 className="w-3 h-3" />
                      {t('printModal.printerSelector.auto')}
                    </button>
                  )}
                </div>

                {/* Inline mapping editor (shown when override is checked) */}
                {hasOverride && (
                  <InlineMappingEditor
                    printerResult={mappingResult}
                    filamentReqs={filamentReqs!.filaments}
                    onUpdateConfig={(config) => onUpdatePrinterConfig!(printer.id, config)}
                  />
                )}
              </div>
            )}
          </div>
        );
      })}

      {/* Warning when no printer selected (only in printer mode) */}
      {assignmentMode === 'printer' && selectedCount === 0 && (
        <p className="text-xs text-orange-700 dark:text-orange-400 mt-1 flex items-center gap-1">
          <AlertCircle className="w-3 h-3" />
          {t('printModal.printerSelector.selectAtLeastOne')}
        </p>
      )}

      {/* Warning when no model selected (only in model mode) */}
      {assignmentMode === 'model' && !targetModel && (
        <p className="text-xs text-orange-700 dark:text-orange-400 mt-1 flex items-center gap-1">
          <AlertCircle className="w-3 h-3" />
          {t('printModal.printerSelector.selectTargetModel')}
        </p>
      )}
    </div>
  );
}
