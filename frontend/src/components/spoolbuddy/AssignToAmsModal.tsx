import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { X, Loader2, Check, CheckCircle, XCircle, Layers } from 'lucide-react';
import { api, type InventorySpool, type Printer, type PrinterStatus, type AMSTray } from '../../api/client';
import { ConfirmModal } from '../ConfirmModal';
import { AmsUnitCard, NozzleBadge, PendingBadge } from './AmsUnitCard';
import type { AmsThresholds, PendingSpool, SlotName } from './AmsUnitCard';
import { getFillBarColor, inventoryFillOverAms, isAms3hUnit, isAms3pUnit, isAmsHtUnit, rackExternalLabel, spoolBuddyAmsName } from '../../utils/amsHelpers';
import { EXTERNAL_AMS_ID, externalSlotIndex, externalTrayId, isRackAms, layoutAmsType, trayLayoutOf } from '../../utils/trayIds';
import { getSwatchStyle, resolveSpoolColorName } from '../../utils/colors';
import { spoolSwatchStyle } from './spoolPaint';
import { useAssignedSlots, usePrinterChoices, type PrinterChoice } from '../../hooks/useSpoolBuddySlots';
import { useColorCatalogVersion } from '../../hooks/useColorCatalogVersion';
import { useUiSettings } from '../../hooks/useUiSettings';
import { externalSlotName, useExternalSlots } from '../../utils/externalSlot';

const NO_PRINTERS: Printer[] = [];

function isTrayEmpty(tray: AMSTray): boolean {
  return !tray.tray_type || tray.tray_type === '';
}

function trayColorToCSS(color: string | null): string {
  if (!color) return '#808080';
  return `#${color.slice(0, 6)}`;
}

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
    .filter((element) => !element.hasAttribute('hidden') && element.getAttribute('aria-hidden') !== 'true');
}

// --- Material/profile mismatch helpers (pure functions, no component state) ---
const normalizeValue = (value: string | undefined | null) =>
  (value ?? '').trim().toUpperCase();

function checkMaterialMatch(
  spoolMaterial: string | undefined | null,
  trayMaterial: string | undefined | null
): 'exact' | 'partial' | 'none' {
  const normalizedSpool = normalizeValue(spoolMaterial);
  const normalizedTray = normalizeValue(trayMaterial);
  if (!normalizedSpool || !normalizedTray) return 'none';
  if (normalizedSpool === normalizedTray) return 'exact';
  if (normalizedTray.includes(normalizedSpool) || normalizedSpool.includes(normalizedTray)) {
    return 'partial';
  }
  return 'none';
}

function checkProfileMatch(
  spoolProfile: string | undefined | null,
  trayProfile: string | undefined | null
): boolean {
  const normalizedSpoolProfile = normalizeValue(spoolProfile);
  const normalizedTrayProfile = normalizeValue(trayProfile);
  if (!normalizedSpoolProfile || !normalizedTrayProfile) return false;
  return normalizedSpoolProfile === normalizedTrayProfile;
}

interface AssignToAmsModalProps {
  isOpen: boolean;
  onClose: () => void;
  spool: InventorySpool;
  printerId: number | null;
  variant?: 'dialog' | 'kiosk';
  spoolmanMode?: boolean;
  /** Kiosk: an online printer was picked here, so the top bar can follow. */
  onPrinterChange?: (printerId: number) => void;
}

export function AssignToAmsModal({
  isOpen,
  onClose,
  spool,
  printerId,
  variant = 'dialog',
  spoolmanMode = false,
  onPrinterChange,
}: AssignToAmsModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const dialogRef = useRef<HTMLDivElement>(null);
  const [selectedPrinterId, setSelectedPrinterId] = useState<number | null>(printerId);
  const [selectedSlot, setSelectedSlot] = useState<{ amsId: number; trayId: number } | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [statusType, setStatusType] = useState<'info' | 'success' | 'error' | null>(null);
  const [showMismatchConfirm, setShowMismatchConfirm] = useState(false);
  // Profile-only mismatches no longer trigger the popup — the backend
  // pushes the spool's slicer profile to the AMS slot on every assign
  // anyway, so the warning was friction without benefit (#1552). Material
  // mismatch still warns because firmware can refuse a print when type
  // doesn't match.
  const [mismatchDetails, setMismatchDetails] = useState<{
    type: 'material' | 'partial' | 'material_profile' | 'partial_profile';
    spoolMaterial: string;
    trayMaterial: string;
    spoolProfile?: string;
    trayProfile?: string;
    location: string;
  } | null>(null);
  const [pendingSlot, setPendingSlot] = useState<{ amsId: number; trayId: number } | null>(null);
  // Kiosk: the tapped slot whose spool the printer has not received yet.
  const [unsentSlot, setUnsentSlot] = useState<{ amsId: number; trayId: number } | null>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const printerButtonsRef = useRef<HTMLDivElement>(null);

  // Printer selection and visual presentation are separate concerns: the
  // SpoolBuddy kiosk must stay full-screen even when no printer is online and
  // the picker is shown. The kiosk always offers the printers, as buttons.
  const isKiosk = variant === 'kiosk';

  const latestPrinterId = useRef(printerId);
  useEffect(() => {
    latestPrinterId.current = printerId;
  }, [printerId]);
  // The kiosk takes the top bar's printer only when it opens or the spool
  // changes: the top bar also moves on its own, when its printer goes offline.
  const followedPrinterId = isKiosk ? null : printerId;
  useEffect(() => {
    if (isOpen) {
      setSelectedPrinterId(latestPrinterId.current);
      setSelectedSlot(null);
      setStatusMessage(null);
      setStatusType(null);
      setShowMismatchConfirm(false);
      setMismatchDetails(null);
      setPendingSlot(null);
      setUnsentSlot(null);
      clearTimeout(closeTimer.current);
    }
  }, [isOpen, followedPrinterId, spool.id]);

  const showPrinterPicker = isKiosk || printerId === null;
  const requiresSlotConfirmation = !isKiosk && showPrinterPicker;
  const { data: selectablePrinters = [], isLoading: printersLoading } = useQuery({
    queryKey: ['printers'],
    queryFn: () => api.getPrinters(),
    enabled: isOpen && showPrinterPicker,
  });
  const activePrinters = useMemo(
    () => selectablePrinters.filter((candidate) => candidate.is_active !== false),
    [selectablePrinters],
  );
  const { slots: assignedSlots } = useAssignedSlots(spoolmanMode, isOpen && isKiosk, 5000);
  const printerChoices = usePrinterChoices(isKiosk ? activePrinters : NO_PRINTERS, assignedSlots, isOpen);
  const defaultPrinterId = (printerChoices.find((choice) => choice.slotsKnown) ?? printerChoices[0])?.id ?? null;
  const targetPrinterId = isKiosk ? selectedPrinterId ?? defaultPrinterId : printerId ?? selectedPrinterId;
  const showPrinterButtons = isKiosk && activePrinters.length > 1 && printerChoices.length > 0;

  // With many printers the buttons scroll: bring the selected one into view.
  useEffect(() => {
    if (!isOpen || !showPrinterButtons) return;
    printerButtonsRef.current?.querySelector('[aria-pressed="true"]')?.scrollIntoView?.({ block: 'nearest' });
  }, [isOpen, showPrinterButtons, targetPrinterId]);

  useEffect(() => {
    if (!isOpen) return;

    const previousOverflow = document.body.style.overflow;
    const previouslyFocused = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    document.body.style.overflow = 'hidden';
    const dialog = dialogRef.current;
    const firstFocusable = dialog ? getFocusableElements(dialog)[0] : null;
    (firstFocusable ?? dialog)?.focus();

    return () => {
      document.body.style.overflow = previousOverflow;
      if (previouslyFocused?.isConnected) previouslyFocused.focus();
    };
  }, [isOpen]);

  const handleKeyDown = useCallback((event: KeyboardEvent) => {
    // ConfirmModal is the active modal while a material warning is visible.
    // Let it own Escape and keyboard focus until it closes.
    if (showMismatchConfirm) return;

    if (event.key === 'Escape') {
      event.preventDefault();
      onClose();
      return;
    }
    if (event.key !== 'Tab') return;

    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusable = getFocusableElements(dialog);
    if (focusable.length === 0) {
      event.preventDefault();
      dialog.focus();
      return;
    }

    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && (active === first || !dialog.contains(active))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (active === last || !dialog.contains(active))) {
      event.preventDefault();
      first.focus();
    }
  }, [onClose, showMismatchConfirm]);

  useEffect(() => {
    if (!isOpen) return;
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, handleKeyDown]);

  const { data: status, isLoading: statusLoading } = useQuery<PrinterStatus>({
    queryKey: ['printerStatus', targetPrinterId],
    queryFn: () => api.getPrinterStatus(targetPrinterId!),
    enabled: isOpen && targetPrinterId !== null,
    refetchInterval: 5000,
  });

  const { data: printer } = useQuery({
    queryKey: ['printer', targetPrinterId],
    queryFn: () => api.getPrinter(targetPrinterId!),
    enabled: isOpen && targetPrinterId !== null,
  });

  const { data: settings } = useUiSettings({ enabled: isOpen, staleTime: 5 * 60 * 1000 });
  // User-given names of the external inputs (#3874)
  const { data: externalSlots } = useExternalSlots(targetPrinterId, isOpen);

  const { data: assignments } = useQuery({
    queryKey: ['spool-assignments', targetPrinterId],
    queryFn: () => api.getAssignments(targetPrinterId!),
    enabled: isOpen && targetPrinterId !== null,
    staleTime: 30 * 1000,
  });

  const { data: spoolmanAssignments = [] } = useQuery({
    queryKey: ['spoolman-slot-assignments', targetPrinterId],
    queryFn: () => api.getSpoolmanSlotAssignments(targetPrinterId ?? undefined),
    enabled: isOpen && !!spoolmanMode && targetPrinterId !== null,
    staleTime: 30 * 1000,
  });

  const currentAssignment = spoolmanMode
    ? spoolmanAssignments.find(a => a.spoolman_spool_id === spool.id)
    : undefined;

  // Build fill-level override map from inventory assignments, in built-in
  // mode only: kept rows from it would fill Spoolman-mode slots (#3430).
  const fillOverrides = useMemo(() => {
    const map: Record<string, number> = {};
    if (!assignments || spoolmanMode) return map;
    for (const a of assignments) {
      const sp = a.spool;
      if (sp && sp.label_weight > 0 && sp.weight_used != null) {
        const fill = Math.round(Math.max(0, sp.label_weight - sp.weight_used) / sp.label_weight * 100);
        map[`${a.ams_id}-${a.tray_id}`] = fill;
      }
    }
    return map;
  }, [assignments, spoolmanMode]);

  const amsThresholds: AmsThresholds | undefined = settings ? {
    humidityGood: Number(settings.ams_humidity_good) || 40,
    humidityFair: Number(settings.ams_humidity_fair) || 60,
    tempGood: Number(settings.ams_temp_good) || 28,
    tempFair: Number(settings.ams_temp_fair) || 35,
  } : undefined;

  const isConnected = status?.connected ?? false;
  const amsUnits = useMemo(() => status?.ams ?? [], [status?.ams]);
  const regularAms = useMemo(() => amsUnits.filter(u => !u.is_ams_ht), [amsUnits]);
  const htAms = useMemo(() => amsUnits.filter(u => u.is_ams_ht), [amsUnits]);
  const vtTrays = useMemo(() => [...(status?.vt_tray ?? [])].sort((a, b) => (a.id ?? 254) - (b.id ?? 254)), [status?.vt_tray]);
  const trayLayout = useMemo(() => trayLayoutOf(amsUnits, vtTrays), [amsUnits, vtTrays]);
  const rackExternals = trayLayout.rack;
  const isDualNozzle = printer?.nozzle_count === 2 || status?.temperatures?.nozzle_2 !== undefined;

  const cachedAmsExtruderMap = useRef<Record<string, number>>({});
  useEffect(() => {
    cachedAmsExtruderMap.current = {};
  }, [targetPrinterId]);
  useEffect(() => {
    if (status?.ams_extruder_map && Object.keys(status.ams_extruder_map).length > 0) {
      cachedAmsExtruderMap.current = status.ams_extruder_map;
    }
  }, [status?.ams_extruder_map]);
  const amsExtruderMap = (status?.ams_extruder_map && Object.keys(status.ams_extruder_map).length > 0)
    ? status.ams_extruder_map
    : cachedAmsExtruderMap.current;

  const ftsInstalled = status?.fila_switch?.installed === true;

  const getNozzleSide = useCallback((amsId: number): 'L' | 'R' | null => {
    if (!isDualNozzle) return null;
    const mappedExtruderId = amsExtruderMap[String(amsId)];
    if (mappedExtruderId !== undefined) return mappedExtruderId === 1 ? 'L' : 'R';
    // With a Filament Track Switch every AMS reports extruder 0xE and reaches
    // both nozzles through the switch, so there is no side to show. The unit-id
    // guess below would label them all "R" — it exists only for dual-nozzle
    // printers that never sent a map at all. See PrintersPage.amsSideBadge,
    // which shows the switch inlet in place of L/R on the printer card.
    if (ftsInstalled) return null;
    const normalizedId = amsId >= 128 ? amsId - 128 : amsId;
    return normalizedId === 1 ? 'L' : 'R';
  }, [isDualNozzle, amsExtruderMap, ftsInstalled]);

  // Assign spool to AMS slot — single API call, backend handles both DB record
  // AND MQTT auto-configuration. When the target slot is currently empty, the
  // backend persists the assignment and skips the MQTT publish (firmware drops
  // it anyway); on_ams_change re-fires the full configuration when filament is
  // later inserted. The response's `pending_config` flag distinguishes that
  // from the immediate-apply path so we can adjust the success toast.
  const configureMutation = useMutation({
    mutationFn: async ({ amsId, trayId }: { amsId: number; trayId: number }) => {
      if (!targetPrinterId) throw new Error(t('spoolbuddy.ams.noPrinter'));

      const slot = {
        printer_id: targetPrinterId,
        ams_id: amsId,
        tray_id: trayId,
        // The kiosk's spool is the one in the user's hand: it leaves its old slot.
        ...(isKiosk && { move: true }),
      };
      if (spoolmanMode) {
        return await api.assignSpoolmanSlot({ spoolman_spool_id: spool.id, ...slot });
      }
      return await api.assignSpool({ spool_id: spool.id, ...slot });
    },
    onSuccess: (assignment) => {
      setStatusType('success');
      // Both inventory modes answer pending_config and printer_offline; the
      // Spoolman one only for an offline printer (#3771).
      const pendingConfig = assignment && 'pending_config' in assignment && assignment.pending_config;
      const printerOffline = assignment && 'printer_offline' in assignment && assignment.printer_offline;
      if (printerOffline) {
        // Nothing reached the printer; it is configured once it is back (#3771).
        setStatusMessage(
          t(
            'spoolbuddy.modal.assignPendingOnline',
            'Assigned. The slot will be configured when the printer is back online.',
          ),
        );
      } else if (pendingConfig) {
        setStatusMessage(
          t(
            'spoolbuddy.modal.assignPendingInsert',
            'Assigned. Slot will configure when you insert the spool.',
          ),
        );
      } else {
        setStatusMessage(t('spoolbuddy.modal.assignSuccess', 'Assigned!'));
      }
      queryClient.invalidateQueries({ queryKey: ['slotPresets'] });
      queryClient.invalidateQueries({ queryKey: ['spool-assignments'] });
      queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments'] });
      queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments', 'all'] });
      queryClient.invalidateQueries({ queryKey: ['inventory-spools'] });
      queryClient.invalidateQueries({ queryKey: ['spoolman-inventory-spools'] });
      clearTimeout(closeTimer.current);
      closeTimer.current = setTimeout(() => onClose(), pendingConfig ? 2500 : 1500);
    },
    onError: (err) => {
      setStatusType('error');
      setStatusMessage(err instanceof Error ? err.message : t('spoolbuddy.modal.assignError', 'Failed to assign spool.'));
    },
  });

  // Takes back an assignment the printer has not received. The built-in
  // inventory unassigns the slot, Spoolman the spool, wherever it is assigned.
  const removeUnsentMutation = useMutation({
    mutationFn: async ({ amsId, trayId, spoolId }: { amsId: number; trayId: number; spoolId: number }) => {
      if (!targetPrinterId) throw new Error(t('spoolbuddy.ams.noPrinter'));
      if (spoolmanMode) await api.unassignSpoolmanSlot(spoolId);
      else await api.unassignSpool(targetPrinterId, amsId, trayId);
    },
    onSuccess: () => {
      setUnsentSlot(null);
      setStatusType('success');
      setStatusMessage(null);
    },
    onError: (err) => {
      setStatusType('error');
      setStatusMessage(err instanceof Error ? err.message : t('spoolbuddy.modal.removePendingError'));
    },
    onSettled: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ['spool-assignments'] }),
      queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments'] }),
    ]),
  });

  const isWaiting = configureMutation.isPending || removeUnsentMutation.isPending;

  const getTrayForSlot = useCallback((amsId: number, trayId: number): AMSTray | null => {
    if (amsId === 254 || amsId === 255) {
      const extTrayId = amsId === 254 ? 254 : externalTrayId(trayId);
      return vtTrays.find(t => (t.id ?? 254) === extTrayId) || null;
    }
    const unit = amsUnits.find(u => u.id === amsId);
    return unit?.tray?.find(t => t.id === trayId) || null;
  }, [amsUnits, vtTrays]);

  const { data: spoolmanSpools } = useQuery({
    queryKey: ['spoolman-inventory-spools'],
    queryFn: () => api.getSpoolmanInventorySpools(false),
    enabled: isOpen && isKiosk && spoolmanMode,
    staleTime: 30 * 1000,
  });

  // Kiosk: the spools assigned to this printer's slots.
  const held = useMemo(() => {
    const map: Record<string, { spoolId: number; spool: InventorySpool | undefined; unsent: boolean }> = {};
    for (const slot of assignedSlots) {
      if (slot.printerId !== targetPrinterId) continue;
      const tray = getTrayForSlot(slot.amsId, slot.trayId);
      map[`${slot.amsId}-${slot.trayId}`] = {
        spoolId: slot.spoolId,
        spool: slot.spoolId === spool.id
          ? spool
          : spoolmanMode
            ? spoolmanSpools?.find((candidate) => candidate.id === slot.spoolId)
            : assignments?.find((a) => a.spool_id === slot.spoolId)?.spool ?? undefined,
        unsent: slot.notSent || (slot.waitsForInsert && (!tray || isTrayEmpty(tray))),
      };
    }
    return map;
  }, [assignedSlots, targetPrinterId, getTrayForSlot, spool, spoolmanMode, spoolmanSpools, assignments]);

  // Those whose assignment the printer has not received yet.
  const unsent = useMemo(
    () => Object.fromEntries(Object.entries(held).filter(([, entry]) => entry.unsent)),
    [held],
  );

  // Color names come from the catalog, which can load after this screen (#3090).
  const colorCatalogVersion = useColorCatalogVersion();
  const slotNames = useMemo(() => {
    const map: Record<string, SlotName> = {};
    for (const [key, { spool: assigned }] of Object.entries(held)) {
      if (!assigned) continue;
      map[key] = {
        name: [assigned.material, assigned.subtype].filter(Boolean).join(' '),
        detail: [
          assigned.brand,
          resolveSpoolColorName(assigned.color_name, assigned.rgba, assigned.color_name_is_synthesized),
        ].filter(Boolean).join(' · '),
      };
    }
    return map;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- resolveSpoolColorName reads the catalog
  }, [held, colorCatalogVersion]);

  const pendingSpools = useMemo(() => Object.fromEntries(
    Object.entries(unsent).map(([key, { spool: assigned }]): [string, PendingSpool] => [key, {
      label: t('spoolbuddy.modal.pending'),
      material: assigned?.material ?? '',
      rgba: assigned?.rgba ?? null,
      fill: assigned && assigned.label_weight > 0 && assigned.weight_used != null
        ? Math.round(Math.max(0, assigned.label_weight - assigned.weight_used) / assigned.label_weight * 100)
        : null,
    }]),
  ), [unsent, t]);

  const getSlotLocationLabel = useCallback((amsId: number, trayId: number): string => {
    if (amsId === 254 || amsId === EXTERNAL_AMS_ID) {
      // An external input the user named (#3874)
      const name = externalSlotName(externalSlots, amsId === 254 ? 254 : externalTrayId(trayId));
      if (name) return name;
    }
    const amsType = layoutAmsType(trayLayout, amsId);
    if (amsId <= 3 || isRackAms(amsType)) return `${spoolBuddyAmsName(amsId, amsType)} ${t('ams.slot', 'Slot')} ${trayId + 1}`;
    if (amsId === EXTERNAL_AMS_ID && rackExternals) return rackExternalLabel(externalTrayId(trayId));
    if (isAmsHtUnit(amsId)) return spoolBuddyAmsName(amsId);
    if (!isDualNozzle) return t('printers.ext', 'Ext');
    // Current assignment records use AMS 255 with tray 0/1 for Ext-L/Ext-R;
    // AMS 254 is retained for compatibility with older assignment records.
    if (amsId === 254 || (amsId === 255 && trayId === 0)) return t('printers.extL', 'Ext-L');
    return t('printers.extR', 'Ext-R');
  }, [t, isDualNozzle, rackExternals, trayLayout, externalSlots]);

  const doAssign = useCallback((amsId: number, trayId: number) => {
    clearTimeout(closeTimer.current);
    setUnsentSlot(null);
    setStatusType('info');
    setStatusMessage(t('spoolbuddy.modal.assigning', 'Configuring slot...'));
    configureMutation.mutate({ amsId, trayId });
  }, [configureMutation, t]);

  const prepareAssignment = useCallback((amsId: number, trayId: number) => {
    if (isWaiting) return;
    if (!settings?.disable_filament_warnings) {
      const tray = getTrayForSlot(amsId, trayId);
      if (tray && !isTrayEmpty(tray)) {
        const trayMaterial = tray.tray_sub_brands || tray.tray_type || '';
        const materialMatchResult = checkMaterialMatch(spool.material, trayMaterial);
        const spoolProfile = spool.slicer_filament_name || spool.slicer_filament;
        const trayProfile = tray.tray_type || '';
        const profileMatches = checkProfileMatch(spoolProfile, trayProfile);

        if (materialMatchResult !== 'exact') {
          let mismatchType: 'material' | 'partial' | 'material_profile' | 'partial_profile';
          if (materialMatchResult === 'none' && !profileMatches) {
            mismatchType = 'material_profile';
          } else if (materialMatchResult === 'partial' && !profileMatches) {
            mismatchType = 'partial_profile';
          } else if (materialMatchResult === 'none') {
            mismatchType = 'material';
          } else {
            mismatchType = 'partial';
          }

          const location = getSlotLocationLabel(amsId, trayId);
          setPendingSlot({ amsId, trayId });
          setMismatchDetails({
            type: mismatchType,
            spoolMaterial: spool.material || '',
            trayMaterial: trayMaterial || '',
            spoolProfile: spoolProfile || undefined,
            trayProfile: trayProfile || undefined,
            location,
          });
          setShowMismatchConfirm(true);
          return;
        }
      }
    }

    doAssign(amsId, trayId);
  }, [isWaiting, settings?.disable_filament_warnings, spool, getTrayForSlot, getSlotLocationLabel, doAssign]);

  const handleSlotClick = useCallback((amsId: number, trayId: number) => {
    if (isWaiting) return;
    // Without a pick the kiosk shows the first printer of the list, which
    // changes when one comes online: what follows is for the one tapped on.
    if (isKiosk) setSelectedPrinterId(targetPrinterId);
    // An earlier assignment must not close the screen while this one is decided.
    clearTimeout(closeTimer.current);
    setUnsentSlot(null);
    setStatusMessage(null);
    setStatusType(null);

    if (requiresSlotConfirmation) {
      setSelectedSlot({ amsId, trayId });
      return;
    }

    if (unsent[`${amsId}-${trayId}`]) {
      setUnsentSlot({ amsId, trayId });
      return;
    }

    prepareAssignment(amsId, trayId);
  }, [requiresSlotConfirmation, isWaiting, isKiosk, targetPrinterId, unsent, prepareAssignment]);

  const handleAssignSelectedSlot = useCallback(() => {
    if (!selectedSlot) return;
    prepareAssignment(selectedSlot.amsId, selectedSlot.trayId);
  }, [prepareAssignment, selectedSlot]);

  const handleConfirmMismatch = useCallback(() => {
    if (!pendingSlot) return;
    setShowMismatchConfirm(false);
    setMismatchDetails(null);
    doAssign(pendingSlot.amsId, pendingSlot.trayId);
    setPendingSlot(null);
  }, [pendingSlot, doAssign]);

  // Build single-slot items (HT + External)
  const singleSlots = useMemo(() => {
    const items: {
      key: string; label: string; amsId: number; trayId: number;
      tray: AMSTray; isEmpty: boolean; nozzleSide: 'L' | 'R' | null;
      effectiveFill: number | null;
    }[] = [];

    for (const unit of htAms) {
      const tray = unit.tray?.[0] || {
        id: 0, tray_color: null, tray_type: '', tray_sub_brands: null,
        tray_id_name: null, tray_info_idx: null, remain: -1, k: null,
        cali_idx: null, tag_uid: null, tray_uuid: null, nozzle_temp_min: null, nozzle_temp_max: null,
      };
      const invFill = fillOverrides[`${unit.id}-0`] ?? null;
      const amsFill = tray.remain != null && tray.remain >= 0 ? tray.remain : null;
      // An RFID spool the AMS still reads filament on wins over an inventory at 0% (#676, #3738)
      const resolvedInvFill = inventoryFillOverAms(invFill, tray);
      items.push({
        key: `ht-${unit.id}`, label: spoolBuddyAmsName(unit.id),
        amsId: unit.id, trayId: 0, tray, isEmpty: isTrayEmpty(tray),
        nozzleSide: getNozzleSide(unit.id),
        effectiveFill: resolvedInvFill ?? amsFill,
      });
    }

    for (const extTray of vtTrays) {
      const extTrayId = extTray.id ?? 254;
      const extSlotTrayId = externalSlotIndex(extTrayId);
      const extInvFill = fillOverrides[`255-${extSlotTrayId}`] ?? null;
      const extAmsFill = extTray.remain != null && extTray.remain >= 0 ? extTray.remain : null;
      const extResolvedInvFill = inventoryFillOverAms(extInvFill, extTray);
      items.push({
        key: `ext-${extTrayId}`,
        label: externalSlotName(externalSlots, extTrayId) ?? (rackExternals
          ? rackExternalLabel(extTrayId)
          : isDualNozzle
            ? (extTrayId === 254 ? t('printers.extL', 'Ext-L') : t('printers.extR', 'Ext-R'))
            : t('printers.ext', 'Ext')),
        amsId: 255, trayId: extSlotTrayId, tray: extTray,
        isEmpty: isTrayEmpty(extTray),
        nozzleSide: isDualNozzle ? (extTrayId === 254 ? 'L' : 'R') : null,
        effectiveFill: extResolvedInvFill ?? extAmsFill,
      });
    }

    return items;
  }, [htAms, vtTrays, isDualNozzle, t, getNozzleSide, fillOverrides, rackExternals, externalSlots]);

  if (!isOpen) return null;

  const selectPrinter = (choice: PrinterChoice) => {
    setSelectedPrinterId(choice.id); // also the one already shown: it stays then
    if (choice.id === targetPrinterId) return;
    clearTimeout(closeTimer.current);
    setUnsentSlot(null);
    setStatusMessage(null);
    setStatusType(null);
    if (choice.online) onPrinterChange?.(choice.id);
  };
  const printerInfo = (choice: PrinterChoice): string | null => {
    const free = choice.freeSlots === null ? null : t('spoolbuddy.modal.freeSlots', { count: choice.freeSlots });
    if (choice.online) return free;
    if (!choice.slotsKnown) return t('spoolbuddy.modal.printerOffUnknown');
    return [t('spoolbuddy.modal.printerOff'), free].filter(Boolean).join(' · ');
  };
  // Gone once the printer has received the assignment meanwhile.
  const unsentHere = unsentSlot ? unsent[`${unsentSlot.amsId}-${unsentSlot.trayId}`] : undefined;
  const hasSlots = amsUnits.length > 0 || vtTrays.length > 0;

  const colorStyle = spoolSwatchStyle(spool) ?? getSwatchStyle(spool.rgba);
  const selectedSlotLabel = selectedSlot
    ? getSlotLocationLabel(selectedSlot.amsId, selectedSlot.trayId)
    : null;
  const isDialogVariant = variant === 'dialog';
  const overlayClasses = isDialogVariant
    ? 'fixed inset-0 z-[60] flex items-center justify-center bg-black/45 dark:bg-black/70 p-2 sm:p-4 backdrop-blur-sm animate-fade-in'
    : 'fixed inset-0 z-[60] bg-bambu-dark';
  const dialogClasses = isDialogVariant
    ? 'bg-bambu-dark-secondary text-white font-sans w-full max-w-3xl h-[calc(100vh-1rem)] sm:h-[calc(100vh-2rem)] max-h-[820px] border border-[var(--border-color)] rounded-xl sm:rounded-2xl shadow-2xl flex flex-col overflow-hidden animate-slide-up'
    : 'w-full h-full bg-bambu-dark flex flex-col';

  return (
    <>
    <div
      className={overlayClasses}
      onClick={isDialogVariant && !isWaiting ? onClose : undefined}
    >
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-labelledby="assign-to-ams-title"
      tabIndex={-1}
      className={dialogClasses}
      onClick={(event) => event.stopPropagation()}
    >
      {/* Header */}
      <div className="flex items-center justify-between bg-bambu-dark-secondary px-5 py-3 border-b border-[var(--border-color)] shrink-0">
        <div className="flex items-center gap-3 min-w-0">
          <div className="w-7 h-7 rounded-full shrink-0" style={colorStyle} />
          <div className="min-w-0">
            <h2 id="assign-to-ams-title" className="text-sm font-semibold text-white truncate">
              {t('spoolbuddy.modal.assignToAmsTitle', 'Assign to AMS')}
              <span className="font-normal text-bambu-gray-light ml-2">
                {resolveSpoolColorName(spool.color_name, spool.rgba, spool.color_name_is_synthesized) ||
                  t('spoolbuddy.spool.unknownColor')} &bull; {spool.brand} {spool.material}
                {spool.subtype && ` ${spool.subtype}`}
              </span>
              <span className="text-[10px] font-mono text-bambu-gray ml-2 shrink-0">#{spool.id}</span>
            </h2>
          </div>
        </div>
        <button
          onClick={onClose}
          disabled={isWaiting}
          aria-label={t('common.close', 'Close')}
          className="p-2 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary transition-colors shrink-0 disabled:opacity-50"
        >
          <X className="w-5 h-5" />
        </button>
      </div>

      {/* Printer buttons (kiosk) */}
      {showPrinterButtons && (
        <div
          ref={printerButtonsRef}
          role="group"
          aria-label={t('printModal.selectPrinter')}
          className="grid grid-cols-[repeat(auto-fill,minmax(112px,1fr))] gap-2 max-h-[40vh] overflow-y-auto bg-bambu-dark-secondary px-3 py-2 border-b border-[var(--border-color)] shrink-0"
          // Scrolling them must not open the quick menu, which a swipe down from the top does.
          onTouchStart={(event) => event.stopPropagation()}
        >
          {printerChoices.map((choice) => {
            const isSelected = choice.id === targetPrinterId;
            const info = printerInfo(choice);
            return (
              <button
                key={choice.id}
                type="button"
                aria-pressed={isSelected}
                disabled={isWaiting || (!choice.online && !choice.slotsKnown)}
                onClick={() => selectPrinter(choice)}
                className={`min-h-[44px] min-w-0 rounded-lg border px-2 text-base font-medium transition-colors disabled:opacity-50 ${
                  isSelected
                    ? choice.online
                      ? 'border-bambu-green bg-bambu-green text-[#ffffff]'
                      : 'border-bambu-green bg-bambu-dark text-white ring-1 ring-bambu-green'
                    : choice.online
                      ? 'border-[var(--border-color)] bg-bambu-dark text-white'
                      : 'border-dashed border-[var(--border-color)] text-bambu-gray'
                }`}
              >
                <span className="block truncate leading-tight">{choice.name}</span>
                {info && (
                  <span className={`block truncate text-xs font-normal leading-tight ${isSelected && choice.online ? '' : 'text-bambu-gray-light'}`}>
                    {info}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}

      {requiresSlotConfirmation && (
        <div className="bg-bambu-dark-secondary px-5 py-3 border-b border-[var(--border-color)] shrink-0">
          <label htmlFor="assign-spool-printer" className="flex items-center gap-2 text-sm font-medium text-white mb-2">
            <span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-bambu-green text-[11px] font-bold text-[#ffffff]">1</span>
            {t('printModal.selectPrinter')}
          </label>
          <select
            id="assign-spool-printer"
            aria-label={t('printModal.selectPrinter')}
            value={selectedPrinterId ?? ''}
            onChange={(event) => {
              setSelectedPrinterId(event.target.value ? Number(event.target.value) : null);
              setSelectedSlot(null);
              setStatusMessage(null);
              setStatusType(null);
            }}
            disabled={isWaiting || printersLoading}
            className="w-full bg-bambu-dark border border-[var(--border-color)] rounded-lg px-3 py-2.5 text-sm text-white focus:outline-none focus:border-bambu-green disabled:opacity-50"
          >
            <option value="">
              {printersLoading
                ? t('common.loading')
                : activePrinters.length === 0
                  ? t('common.noPrinters')
                  : t('printModal.selectPrinter')}
            </option>
            {activePrinters.map((candidate) => (
              <option key={candidate.id} value={candidate.id}>
                {candidate.name}
              </option>
            ))}
          </select>
        </div>
      )}

      {/* Status message */}
      {statusMessage && (
        <div className={`mx-5 mt-3 p-3 rounded-lg flex items-center gap-3 border shrink-0 ${
          statusType === 'info'
            ? 'bg-blue-50 border-blue-300 dark:bg-blue-500/10 dark:border-blue-500/40'
            : statusType === 'success'
              ? 'bg-green-50 border-green-300 dark:bg-green-500/10 dark:border-green-500/40'
              : 'bg-red-50 border-red-300 dark:bg-red-500/10 dark:border-red-500/40'
        }`}>
          {statusType === 'info' && <Loader2 className="w-4 h-4 text-blue-600 dark:text-blue-400 animate-spin shrink-0" />}
          {statusType === 'success' && <CheckCircle className="w-4 h-4 text-green-600 dark:text-green-400 shrink-0" />}
          {statusType === 'error' && <XCircle className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />}
          <span className={`text-sm ${
            statusType === 'info'
              ? 'text-blue-700 dark:text-blue-300'
              : statusType === 'success'
                ? 'text-green-700 dark:text-green-300'
                : 'text-red-700 dark:text-red-300'
          }`}>{statusMessage}</span>
        </div>
      )}

      <div className="flex-1 min-h-0 flex flex-col">
        {/* AMS slots */}
        <section className={`flex flex-col bg-bambu-dark ${
          isKiosk ? 'min-h-0 flex-1 gap-2 overflow-y-auto p-3' : 'min-h-[18rem] gap-3 p-4 lg:min-h-0 lg:overflow-y-auto'
        }`}>
          {requiresSlotConfirmation && (
            <div className="flex items-center gap-2 text-sm font-medium text-white shrink-0">
              <span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-bambu-green text-[11px] font-bold text-[#ffffff]">2</span>
              {t('printModal.selectSlot')}
            </div>
          )}

          {!targetPrinterId ? (
            <div className="flex flex-1 items-center justify-center rounded-xl border border-dashed border-[var(--border-color)] bg-bambu-dark-secondary p-8">
              <div className="text-center text-bambu-gray">
                <Layers className="w-12 h-12 mx-auto mb-3 opacity-60" />
                <p className="text-base text-bambu-gray-light">
                  {!isKiosk
                    ? t('printModal.selectPrinter')
                    : activePrinters.length > 0 || printersLoading ? t('common.loading') : t('common.noPrinters')}
                </p>
              </div>
            </div>
          ) : statusLoading ? (
            <div className="flex flex-1 items-center justify-center text-bambu-gray-light">
              <Loader2 className="mr-2 h-5 w-5 animate-spin text-bambu-green" />
              {t('common.loading')}
            </div>
          ) : !isConnected && !(isKiosk && hasSlots) ? (
            <div className="flex flex-1 items-center justify-center rounded-xl border border-red-300 bg-red-50 p-8 dark:border-red-500/30 dark:bg-red-500/5">
              <p className="text-base text-red-700 dark:text-red-300">{t('spoolbuddy.ams.printerDisconnected', 'Printer disconnected')}</p>
            </div>
          ) : !hasSlots ? (
            <div className="flex flex-1 items-center justify-center rounded-xl border border-dashed border-[var(--border-color)] bg-bambu-dark-secondary p-8">
              <div className="text-center text-bambu-gray">
                <Layers className="w-12 h-12 mx-auto mb-3 opacity-60" />
                <p className="text-base text-bambu-gray-light mb-1">{t('spoolbuddy.ams.noData', 'No AMS detected')}</p>
                <p className="text-sm">{t('spoolbuddy.ams.connectAms', 'Connect an AMS to see filament slots')}</p>
              </div>
            </div>
          ) : (
            <>
              {/* Regular AMS — 2-col grid */}
              {regularAms.length > 0 && (
                <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
                  {regularAms.map((unit) => (
                    // A rack AMS takes the full width: the AMS 3H's nine slots, the AMS 3P's seven.
                    <div key={unit.id} className={isAms3hUnit(unit) || isAms3pUnit(unit) ? 'xl:col-span-2' : 'contents'}>
                    <AmsUnitCard
                      unit={unit}
                      activeSlot={
                        selectedSlot?.amsId === unit.id
                          ? selectedSlot.trayId
                          : unsentSlot?.amsId === unit.id
                            ? unsentSlot.trayId
                          : currentAssignment?.ams_id === unit.id
                            ? (currentAssignment.tray_id ?? null)
                            : null
                      }
                      onConfigureSlot={(_amsId, trayId) => handleSlotClick(unit.id, trayId)}
                      isDualNozzle={isDualNozzle}
                      nozzleSide={getNozzleSide(unit.id)}
                      thresholds={amsThresholds}
                      fillOverrides={fillOverrides}
                      pendingSpools={pendingSpools}
                      slotNames={isKiosk ? slotNames : undefined}
                    />
                    </div>
                  ))}
                </div>
              )}

              {/* Single-slot items (HT + External) */}
              {singleSlots.length > 0 && (
                <div className="flex flex-wrap gap-2 shrink-0">
                  {singleSlots.map(({ key, label, amsId, trayId, tray, isEmpty: trayIsEmpty, nozzleSide, effectiveFill: trayFill }) => {
                    const pending = pendingSpools[`${amsId}-${trayId}`];
                    const isEmpty = !pending && trayIsEmpty;
                    const effectiveFill = pending ? pending.fill : trayFill;
                    const color = trayColorToCSS(pending ? pending.rgba : tray.tray_color);
                    const activeSlot = selectedSlot ?? unsentSlot;
                    const isActive = activeSlot
                      ? activeSlot.amsId === amsId && activeSlot.trayId === trayId
                      : !!currentAssignment && currentAssignment.ams_id === amsId && currentAssignment.tray_id === trayId;
                    return (
                      <button
                        key={key}
                        type="button"
                        aria-pressed={isActive}
                        title={getSlotLocationLabel(amsId, trayId)}
                        onClick={() => handleSlotClick(amsId, trayId)}
                        className={`bg-bambu-dark-secondary border rounded-lg px-3 py-2 hover:bg-bambu-dark-tertiary transition-all flex items-center gap-2 ${
                          isActive ? 'ring-2 ring-bambu-green border-bambu-green bg-bambu-green/10' : 'border-[var(--border-color)]'
                        } ${isWaiting ? 'opacity-50 pointer-events-none' : ''}`}
                      >
                        <div className="relative w-10 h-10 shrink-0">
                          {isEmpty ? (
                            <div className="w-full h-full rounded-full border-2 border-dashed border-gray-500 flex items-center justify-center">
                              <div className="w-1.5 h-1.5 rounded-full bg-gray-600" />
                            </div>
                          ) : (
                            <svg viewBox="0 0 56 56" className="w-full h-full">
                              <circle cx="28" cy="28" r="26" fill={color} />
                              <circle cx="28" cy="28" r="20" fill={color} style={{ filter: 'brightness(0.85)' }} />
                              <ellipse cx="20" cy="20" rx="6" ry="4" fill="white" opacity="0.3" />
                              <circle cx="28" cy="28" r="8" fill="#2d2d2d" />
                              <circle cx="28" cy="28" r="5" fill="#1a1a1a" />
                            </svg>
                          )}
                        </div>
                        <div className="min-w-0 text-left">
                          <div className="flex items-center gap-1">
                            <span className="text-xs text-bambu-gray font-medium">{label}</span>
                            {nozzleSide && <NozzleBadge side={nozzleSide} />}
                            {pending && <PendingBadge label={pending.label} />}
                          </div>
                          <div className="text-sm text-white truncate">
                            {isEmpty
                              ? t('ams.empty')
                              : slotNames[`${amsId}-${trayId}`]?.name || (pending ? pending.material : tray.tray_type) || '?'}
                          </div>
                        </div>
                        {!isEmpty && effectiveFill != null && effectiveFill >= 0 && (
                          <div className="w-1.5 h-8 bg-bambu-dark-tertiary rounded-full overflow-hidden shrink-0 flex flex-col-reverse">
                            <div
                              className="w-full rounded-full"
                              style={{
                                height: `${effectiveFill}%`,
                                backgroundColor: getFillBarColor(effectiveFill),
                              }}
                            />
                          </div>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </section>
      </div>

      {/* Footer */}
      <div className="flex flex-wrap items-center gap-3 bg-bambu-dark-secondary px-5 py-3 border-t border-[var(--border-color)] shrink-0">
        {requiresSlotConfirmation && (
          <div className="min-w-0 flex-1 text-sm">
            <span className="text-bambu-gray">{t('printModal.selectSlot')}: </span>
            <span className={selectedSlotLabel ? 'font-medium text-white' : 'text-bambu-gray'}>
              {selectedSlotLabel || '—'}
            </span>
          </div>
        )}
        <button
          onClick={onClose}
          disabled={isWaiting}
          className="px-5 py-2.5 rounded-lg border border-[var(--border-color)] text-sm font-medium bg-bambu-dark-tertiary text-white hover:bg-bambu-dark transition-colors min-h-[44px] disabled:opacity-50"
        >
          {statusType === 'success' ? t('common.close') : t('common.cancel')}
        </button>
        {isKiosk && !unsentHere && !statusLoading && !isConnected && hasSlots && (
          <p className="min-w-0 flex-1 text-sm text-amber-400">{t('spoolbuddy.modal.printerOffHint')}</p>
        )}
        {unsentSlot && unsentHere && (
          <>
            <p className="min-w-[9rem] flex-1 text-sm text-white">
              {t('spoolbuddy.modal.pendingSlot', {
                slot: getSlotLocationLabel(unsentSlot.amsId, unsentSlot.trayId),
                spool: [unsentHere.spool?.brand, unsentHere.spool?.material, unsentHere.spool?.subtype]
                  .filter(Boolean).join(' ') || `#${unsentHere.spoolId}`,
              })}
            </p>
            <button
              type="button"
              onClick={() => removeUnsentMutation.mutate({ ...unsentSlot, spoolId: unsentHere.spoolId })}
              disabled={isWaiting}
              className="min-h-[44px] rounded-lg border border-white/40 px-5 py-2.5 text-sm font-semibold text-white disabled:opacity-50"
            >
              {t('spoolbuddy.modal.removePending')}
            </button>
            <button
              type="button"
              onClick={() => prepareAssignment(unsentSlot.amsId, unsentSlot.trayId)}
              disabled={isWaiting}
              className="min-h-[44px] rounded-lg bg-bambu-green px-5 py-2.5 text-sm font-semibold text-[#ffffff] disabled:opacity-50"
            >
              {unsentHere.spoolId === spool.id
                ? t('spoolbuddy.modal.assignAgain')
                : t('spoolbuddy.modal.replacePending')}
            </button>
          </>
        )}
        {requiresSlotConfirmation && (
          <button
            type="button"
            onClick={handleAssignSelectedSlot}
            disabled={!targetPrinterId || !selectedSlot || isWaiting || statusType === 'success'}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-bambu-green px-5 py-2.5 text-sm font-semibold text-[#ffffff] transition-colors hover:bg-bambu-green-dark disabled:cursor-not-allowed disabled:opacity-40"
          >
            {isWaiting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Check className="h-4 w-4" />}
            {t('inventory.assignSpool')}
          </button>
        )}
      </div>
    </div>
    </div>

    {showMismatchConfirm && mismatchDetails && (() => {
      let message = '';

      if (mismatchDetails.type === 'material') {
        message = t('inventory.assignMismatchMessage', {
          spoolMaterial: mismatchDetails.spoolMaterial,
          trayMaterial: mismatchDetails.trayMaterial,
          location: mismatchDetails.location,
        });
      } else if (mismatchDetails.type === 'partial') {
        message = t('inventory.assignPartialMismatchMessage', {
          spoolMaterial: mismatchDetails.spoolMaterial,
          trayMaterial: mismatchDetails.trayMaterial,
          location: mismatchDetails.location,
        });
      } else if (mismatchDetails.type === 'material_profile') {
        message = `${t('inventory.assignMismatchMessage', {
          spoolMaterial: mismatchDetails.spoolMaterial,
          trayMaterial: mismatchDetails.trayMaterial,
          location: mismatchDetails.location,
        })}\n\n${t('inventory.assignProfileMismatchMessage', {
          spoolProfile: mismatchDetails.spoolProfile || t('common.unknown'),
          trayProfile: mismatchDetails.trayProfile || t('common.unknown'),
          location: mismatchDetails.location,
        })}`;
      } else if (mismatchDetails.type === 'partial_profile') {
        message = `${t('inventory.assignPartialMismatchMessage', {
          spoolMaterial: mismatchDetails.spoolMaterial,
          trayMaterial: mismatchDetails.trayMaterial,
          location: mismatchDetails.location,
        })}\n\n${t('inventory.assignProfileMismatchMessage', {
          spoolProfile: mismatchDetails.spoolProfile || t('common.unknown'),
          trayProfile: mismatchDetails.trayProfile || t('common.unknown'),
          location: mismatchDetails.location,
        })}`;
      }

      // Always tell the user the AMS slot will be reconfigured — without
      // this, "Assign Anyway" reads as a no-op confirmation when the
      // backend in fact pushes the spool profile on every assign (#1552).
      message = `${message}\n\n${t('inventory.assignReconfigureNote')}`;

      return (
        <ConfirmModal
          title={t('inventory.assignMismatchTitle')}
          message={message}
          confirmText={t('inventory.assignMismatchConfirm')}
          variant="warning"
          overlayZIndex="z-[70]"
          isLoading={configureMutation.isPending}
          onConfirm={handleConfirmMismatch}
          onCancel={() => {
            if (!configureMutation.isPending) {
              setShowMismatchConfirm(false);
              setPendingSlot(null);
              setMismatchDetails(null);
            }
          }}
        />
      );
    })()}
    </>
  );
}
