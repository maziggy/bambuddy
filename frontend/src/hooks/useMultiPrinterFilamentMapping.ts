import { useMemo } from 'react';
import { useQueries } from '@tanstack/react-query';
import { api } from '../api/client';
import type { ExternalSlotSettings, FilamentPolicy, PrinterStatus, Printer } from '../api/client';
import { externalSlotsQueryKey } from '../utils/externalSlot';
import { assignAcceptedTrays, fitsAccepted, hasColorChoice } from '../utils/approvedColors';
import {
  buildLoadedFilaments,
  computeAmsMapping,
  type LoadedFilament,
  type FilamentRequirement,
  feedsSlot,
  slotTypeLoaded,
  externalSpoolStatus,
} from './useFilamentMapping';
import {
  normalizeColorForCompare,
  colorsAreSimilar,
  filamentTypesCompatible,
  findNearestColor,
  findNearestSimilar,
  preferLowestSortKey,
  compareSortKeys,
  effectivePreferLowest,
} from '../utils/amsHelpers';

/**
 * Match status for a single printer's filament configuration.
 */
export type PrinterMatchStatus = 'full' | 'partial' | 'missing';

/**
 * Per-printer configuration for AMS mapping.
 */
export interface PerPrinterConfig {
  /** Whether this printer uses the default mapping or has custom config */
  useDefault: boolean;
  /** Manual slot overrides for this printer (slot_id -> globalTrayId) */
  manualMappings: Record<number, number>;
  /** Whether this mapping was auto-configured */
  autoConfigured: boolean;
  /**
   * Slots whose tray the user picked in this printer's editor (#3711).
   * `manualMappings` also holds the trays auto-configure filled in, which a
   * forced colour must not be traded for.
   */
  pickedSlots?: number[];
}

/**
 * Result of filament mapping for a single printer.
 */
export interface PrinterMappingResult {
  printerId: number;
  printerName: string;
  /** Printer status data */
  status: PrinterStatus | undefined;
  /** Whether status is still loading */
  isLoading: boolean;
  /** List of loaded filaments in this printer */
  loadedFilaments: LoadedFilament[];
  /** The printer's user-given external input names (#3874), for slot labels */
  externalSlots?: ExternalSlotSettings;
  /** Auto-computed AMS mapping for this printer */
  autoMapping: number[] | undefined;
  /** Final AMS mapping (considering manual overrides) */
  finalMapping: number[] | undefined;
  /** Match status: full (all exact), partial (some mismatches), missing (type not found) */
  matchStatus: PrinterMatchStatus;
  /** Number of slots with exact match (type + color) */
  exactMatches: number;
  /** Number of slots with type-only match */
  typeOnlyMatches: number;
  /** Number of slots with missing type */
  missingTypes: number;
  /** Total required slots */
  totalSlots: number;
  /** Per-printer config */
  config: PerPrinterConfig;
  /** Per-globalTrayId inventory grams remaining, for the lowest-remain sort (#1766) */
  inventoryByTrayId?: Map<number, number>;
}

/**
 * Result of the useMultiPrinterFilamentMapping hook.
 */
export interface UseMultiPrinterFilamentMappingResult {
  /** Results for each selected printer */
  printerResults: PrinterMappingResult[];
  /** Whether any printer data is still loading */
  isLoading: boolean;
  /** Per-printer configurations */
  perPrinterConfigs: Record<number, PerPrinterConfig>;
  /** Update config for a specific printer */
  updatePrinterConfig: (printerId: number, config: Partial<PerPrinterConfig>) => void;
  /** Auto-configure all printers based on their loaded filaments */
  autoConfigureAll: () => void;
  /** Auto-configure a specific printer */
  autoConfigurePrinter: (printerId: number) => void;
  /** Get final mapping for a specific printer (for submission) */
  getFinalMapping: (printerId: number) => number[] | undefined;
  /** Check if all printers have acceptable mappings */
  allPrintersReady: boolean;
}

/** How an auto-picked tray matched its slot. `otherColour`: none of its approved colours is loaded, only its type (#3721). */
type AutoPick = { loaded: LoadedFilament | undefined; colourMatch: boolean; otherColour?: boolean };

/** Whether the slots' nozzles do not matter: behind a switch, or on a printer that reports no extruders. */
export function takesAnyNozzle(loadedFilaments: LoadedFilament[], ftsActive: boolean): boolean {
  return ftsActive || loadedFilaments.every((f) => f.extruderId == null);
}

/**
 * Auto-pick a tray for every slot without a manual override, in two passes
 * (#3917): first each slot's exact or similar colour, then the slots still
 * without one take the nearest colour of their type. A fallback can then never
 * take the tray a later slot matches exactly. With approved colours in the
 * print, its forced slots go before both (#3721). Keyed by the slot's index in
 * `filamentReqs`; manual slots are absent.
 */
export function autoPickTrays(
  filamentReqs: FilamentRequirement[],
  loadedFilaments: LoadedFilament[],
  manualMappings: Record<number, number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
  ftsActive = false,
): Map<number, AutoPick> {
  const usedTrayIds = new Set<number>(Object.values(manualMappings));
  const picks = new Map<number, AutoPick>();

  // Not on a printer that reports no extruders (a file sliced for two nozzles
  // sent to one), and not with an FTS, which routes any slot to either nozzle.
  const anyNozzle = takesAnyNozzle(loadedFilaments, ftsActive);

  const candidatesFor = (req: FilamentRequirement): LoadedFilament[] => {
    // Nozzle-aware filtering. A tray the user's groups block is never
    // auto-picked (#3522).
    let candidates = loadedFilaments.filter((f) => !usedTrayIds.has(f.globalTrayId) && !f.blocked);
    // Only trays on the slot's nozzle, as in the print dialog's matcher: a tray
    // of the other nozzle fails the print. Before, a slot whose nozzle had no
    // tray of its type took one of the other nozzle. The rack hotend the file
    // was sliced for (#3883) is a hard filter too, as in the scheduler.
    candidates = candidates.filter((f) => feedsSlot(req, f, anyNozzle));

    if (preferLowest) {
      candidates = [...candidates].sort((a, b) =>
        compareSortKeys(
          preferLowestSortKey(a, inventoryByTrayId),
          preferLowestSortKey(b, inventoryByTrayId),
        ),
      );
    }
    return candidates.filter((f) => filamentTypesCompatible(f.type, req.type));
  };

  const take = (index: number, pick: AutoPick) => {
    picks.set(index, pick);
    if (pick.loaded) usedTrayIds.add(pick.loaded.globalTrayId);
  };

  // A manual slot is sent as picked, so it is left out even when its tray is
  // not loaded any more.
  const isManual = (req: FilamentRequirement) => {
    const slotId = req.slot_id || 0;
    return slotId > 0 && manualMappings[slotId] !== undefined;
  };

  assignAcceptedTrays(filamentReqs, (index) =>
    isManual(filamentReqs[index]) ? [] : candidatesFor(filamentReqs[index]),
  ).forEach((loaded, index) => take(index, { loaded, colourMatch: true }));
  filamentReqs.forEach((req, index) => {
    if (isManual(req) || picks.has(index)) return;
    if (hasColorChoice(req)) {
      const otherColour = slotTypeLoaded(req, loadedFilaments, anyNozzle);
      take(index, { loaded: undefined, colourMatch: false, otherColour });
      return;
    }
    const candidates = candidatesFor(req);
    const match =
      candidates.find((f) => normalizeColorForCompare(f.color) === normalizeColorForCompare(req.color)) ??
      findNearestSimilar(candidates, req.color, (f) => f.color);
    if (match) take(index, { loaded: match, colourMatch: true });
  });
  filamentReqs.forEach((req, index) => {
    if (isManual(req) || picks.has(index)) return;
    take(index, { loaded: findNearestColor(candidatesFor(req), req.color, (f) => f.color), colourMatch: false });
  });
  return picks;
}

/**
 * Compute match details for a printer given filament requirements and loaded filaments.
 */
function computeMatchDetails(
  filamentReqs: FilamentRequirement[] | undefined,
  loadedFilaments: LoadedFilament[],
  manualMappings: Record<number, number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
  ftsActive = false,
): { exactMatches: number; typeOnlyMatches: number; missingTypes: number; totalSlots: number; status: PrinterMatchStatus } {
  if (!filamentReqs || filamentReqs.length === 0) {
    return { exactMatches: 0, typeOnlyMatches: 0, missingTypes: 0, totalSlots: 0, status: 'full' };
  }

  let exactMatches = 0;
  let typeOnlyMatches = 0;
  let missingTypes = 0;
  const picks = autoPickTrays(filamentReqs, loadedFilaments, manualMappings, preferLowest, inventoryByTrayId, ftsActive);

  filamentReqs.forEach((req, index) => {
    const pick = picks.get(index);
    if (pick === undefined) {
      // A manual override (autoPickTrays leaves those out); its tray may no
      // longer be loaded, which counts as missing.
      const manualLoaded = loadedFilaments.find((f) => f.globalTrayId === manualMappings[req.slot_id || 0]);
      const typeMatch = !!manualLoaded && filamentTypesCompatible(manualLoaded.type, req.type);
      const colorMatch =
        !!manualLoaded &&
        (hasColorChoice(req)
          ? fitsAccepted(req.accepted, manualLoaded.color, manualLoaded.trayInfoIdx)
          : normalizeColorForCompare(manualLoaded.color) === normalizeColorForCompare(req.color) ||
            colorsAreSimilar(manualLoaded.color, req.color));
      if (typeMatch && colorMatch) {
        exactMatches++;
      } else if (typeMatch) {
        typeOnlyMatches++;
      } else {
        missingTypes++;
      }
    } else if (pick.loaded && pick.colourMatch) {
      exactMatches++;
    } else if (pick.loaded || pick.otherColour) {
      typeOnlyMatches++;
    } else {
      missingTypes++;
    }
  });

  const totalSlots = filamentReqs.length;
  let status: PrinterMatchStatus = 'full';
  if (missingTypes > 0) {
    status = 'missing';
  } else if (typeOnlyMatches > 0) {
    status = 'partial';
  }

  return { exactMatches, typeOnlyMatches, missingTypes, totalSlots, status };
}

/**
 * Compute AMS mapping with manual overrides applied.
 */
function computeMappingWithOverrides(
  filamentReqs: { filaments: FilamentRequirement[] } | undefined,
  printerStatus: PrinterStatus | undefined,
  manualMappings: Record<number, number>,
  preferLowest?: boolean,
  inventoryByTrayId?: Map<number, number>,
  policies?: FilamentPolicy[] | null,
): number[] | undefined {
  if (!filamentReqs?.filaments || filamentReqs.filaments.length === 0) return undefined;

  const loadedFilaments = buildLoadedFilaments(printerStatus, undefined, policies);
  if (loadedFilaments.length === 0) return undefined;

  // FTS routes any AMS slot to any extruder (#1162).
  const ftsActive = printerStatus?.fila_switch?.installed === true;
  const picks = autoPickTrays(
    filamentReqs.filaments, loadedFilaments, manualMappings, preferLowest, inventoryByTrayId, ftsActive,
  );
  const comparisons = filamentReqs.filaments.map((req, index) => {
    const slotId = req.slot_id || 0;
    const pick = picks.get(index);
    return {
      slot_id: slotId,
      globalTrayId: pick === undefined ? manualMappings[slotId] : (pick.loaded?.globalTrayId ?? -1),
    };
  });

  const maxSlotId = Math.max(...comparisons.map((f) => f.slot_id || 0));
  if (maxSlotId <= 0) return undefined;

  const mapping = new Array(maxSlotId).fill(-1);
  comparisons.forEach((f) => {
    if (f.slot_id && f.slot_id > 0) {
      mapping[f.slot_id - 1] = f.globalTrayId;
    }
  });

  return mapping;
}

/**
 * Default per-printer config (use default mapping).
 */
const DEFAULT_PRINTER_CONFIG: PerPrinterConfig = {
  useDefault: true,
  manualMappings: {},
  autoConfigured: false,
};

/**
 * Hook to manage filament mapping for multiple printers.
 * Fetches printer status for all selected printers and computes per-printer mappings.
 */
export function useMultiPrinterFilamentMapping(
  selectedPrinterIds: number[],
  printers: Printer[] | undefined,
  filamentReqs: { filaments: FilamentRequirement[] } | undefined,
  defaultMappings: Record<number, number>,
  perPrinterConfigs: Record<number, PerPrinterConfig>,
  setPerPrinterConfigs: React.Dispatch<React.SetStateAction<Record<number, PerPrinterConfig>>>,
  preferLowest?: boolean,
  inventoryByTrayIdPerPrinter?: Map<number, Map<number, number>>,
  /**
   * The printer `defaultMappings` were resolved against — the single selected
   * printer whose shared mapping panel produced them. Tray IDs are
   * printer-relative, so they are applied only to that printer (#2799).
   * `null`/`undefined` means no manual editing has happened, and the record is
   * then empty anyway.
   */
  defaultMappingsPrinterId?: number | null,
  /** The signed-in user's filament rules (#3522), from `useFilamentPolicies` */
  policies?: FilamentPolicy[] | null,
  /** Match the printers' external spools only (#4128) */
  externalOnly = false,
): UseMultiPrinterFilamentMappingResult {
  // Fetch printer status for all selected printers in parallel
  const statusQueries = useQueries({
    queries: selectedPrinterIds.map((printerId) => ({
      queryKey: ['printer-status', printerId],
      queryFn: () => api.getPrinterStatus(printerId),
      enabled: selectedPrinterIds.length > 0,
      staleTime: 5000, // Consider data fresh for 5 seconds
    })),
  });
  // The printers' external input names (#3874): display only, for the slot labels.
  const externalSlotQueries = useQueries({
    queries: selectedPrinterIds.map((printerId) => ({
      queryKey: externalSlotsQueryKey(printerId),
      queryFn: () => api.getExternalSlots(printerId),
      staleTime: 60_000,
    })),
  });

  // Build results for each printer
  const printerResults = useMemo((): PrinterMappingResult[] => {
    return selectedPrinterIds.map((printerId, index) => {
      const query = statusQueries[index];
      const printerStatus = externalSpoolStatus(query?.data, externalOnly);
      const printer = printers?.find((p) => p.id === printerId);
      const printerName = printer?.name || `Printer ${printerId}`;

      const externalSlots = externalSlotQueries[index]?.data;
      const loadedFilaments = buildLoadedFilaments(printerStatus, undefined, policies, externalSlots);
      const config = perPrinterConfigs[printerId] || DEFAULT_PRINTER_CONFIG;
      const inventoryByTrayId = inventoryByTrayIdPerPrinter?.get(printerId);
      // Per-printer gate (#1766): two printers in the same dispatch can have
      // different AMS Backup states; the sort must be skipped on the OFF ones
      // and kept on the ON ones. Computing inside the loop captures both.
      const printerPreferLowest = effectivePreferLowest(preferLowest, printerStatus?.ams_filament_backup);

      // Compute auto mapping for this printer
      const autoMapping = computeAmsMapping(filamentReqs, printerStatus, printerPreferLowest, inventoryByTrayId, policies);

      // Which manual overrides apply to THIS printer.
      //
      // A mapping entry is a global tray ID, and those only mean something on
      // the printer they were resolved against. The shared panel is only shown
      // for a single selected printer, so `defaultMappings` belongs to that one
      // printer and must not leak onto the others once the selection grows —
      // doing so is the bug in #2799. It is still applied to its own printer,
      // where the user's edits were correct and dropping them would be a silent
      // regression.
      //
      // Everything downstream — `finalMapping`, the match badge and
      // `allPrintersReady` — is derived from this one value, so what the panel
      // reports and what is submitted cannot drift apart.
      // An explicit match, never a default. `null` means we do not know which
      // printer the shared mappings were resolved against — which happens when
      // editing a model-based queue item, whose `printer_id` is null while its
      // stored `ams_mapping` seeds them. Treating "unknown" as "yours" would
      // hand those tray IDs to every selected printer, which is the bug this
      // whole change is about.
      const ownsDefaultMappings =
        defaultMappingsPrinterId != null && printerId === defaultMappingsPrinterId;
      const effectiveMappings = !config.useDefault
        ? config.manualMappings
        : ownsDefaultMappings
          ? defaultMappings
          : {};

      // Compute final mapping with overrides
      const finalMapping = computeMappingWithOverrides(
        filamentReqs, printerStatus, effectiveMappings, printerPreferLowest, inventoryByTrayId, policies,
      );

      // Compute match details
      const matchDetails = computeMatchDetails(
        filamentReqs?.filaments,
        loadedFilaments,
        effectiveMappings,
        printerPreferLowest,
        inventoryByTrayId,
        printerStatus?.fila_switch?.installed === true,
      );

      return {
        printerId,
        printerName,
        status: printerStatus,
        isLoading: query?.isLoading ?? false,
        loadedFilaments,
        externalSlots,
        autoMapping,
        finalMapping,
        matchStatus: matchDetails.status,
        exactMatches: matchDetails.exactMatches,
        typeOnlyMatches: matchDetails.typeOnlyMatches,
        missingTypes: matchDetails.missingTypes,
        totalSlots: matchDetails.totalSlots,
        config,
        inventoryByTrayId,
      };
    });
  }, [selectedPrinterIds, statusQueries, externalSlotQueries, printers, filamentReqs, perPrinterConfigs, defaultMappings, preferLowest, inventoryByTrayIdPerPrinter, defaultMappingsPrinterId, policies, externalOnly]);

  const isLoading = statusQueries.some((q) => q.isLoading);

  // Update config for a specific printer
  const updatePrinterConfig = (printerId: number, updates: Partial<PerPrinterConfig>) => {
    setPerPrinterConfigs((prev) => ({
      ...prev,
      [printerId]: {
        ...(prev[printerId] || DEFAULT_PRINTER_CONFIG),
        ...updates,
      },
    }));
  };

  // Auto-configure a specific printer based on its loaded filaments
  const autoConfigurePrinter = (printerId: number) => {
    const result = printerResults.find((r) => r.printerId === printerId);
    if (!result || !result.status || !filamentReqs?.filaments) return;

    // Compute optimal mapping for this printer
    const autoMapping = computeAmsMapping(
      filamentReqs,
      result.status,
      effectivePreferLowest(preferLowest, result.status?.ams_filament_backup),
      inventoryByTrayIdPerPrinter?.get(printerId),
      policies,
    );
    if (!autoMapping) return;

    // Convert autoMapping array to manualMappings record
    const manualMappings: Record<number, number> = {};
    autoMapping.forEach((globalTrayId, index) => {
      if (globalTrayId !== -1) {
        manualMappings[index + 1] = globalTrayId;
      }
    });

    updatePrinterConfig(printerId, {
      useDefault: false,
      manualMappings,
      autoConfigured: true,
      pickedSlots: [],
    });
  };

  // Auto-configure all printers
  const autoConfigureAll = () => {
    for (const printerId of selectedPrinterIds) {
      autoConfigurePrinter(printerId);
    }
  };

  // Get final mapping for a specific printer (for submission)
  const getFinalMapping = (printerId: number): number[] | undefined => {
    const result = printerResults.find((r) => r.printerId === printerId);
    return result?.finalMapping;
  };

  // Check if all printers have acceptable mappings (no missing types)
  const allPrintersReady = printerResults.every((r) => r.matchStatus !== 'missing');

  return {
    printerResults,
    isLoading,
    perPrinterConfigs,
    updatePrinterConfig,
    autoConfigureAll,
    autoConfigurePrinter,
    getFinalMapping,
    allPrintersReady,
  };
}
