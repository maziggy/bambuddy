import { useState, useEffect, useLayoutEffect, useMemo, useRef, useCallback } from 'react';
import { PreheatStartNowButton, PreheatTemperatures } from '../components/QueuePreheat';
import {
  formatCountdown,
  preheatProgress,
  preheatStageLabel,
  preheatTimedOutText,
  useSoakSecondsLeft,
} from '../utils/queuePreheat';
import { createPortal } from 'react-dom';
import { compareFwVersions } from '../utils/firmwareVersion';
import { mapModelCode } from '../utils/printerModel';
import { formatPrintName } from '../utils/printName';
import { isBedSlinger } from '../utils/bedSlinger';
import { FLOW_NAME_KEYS, normaliseFlow } from '../utils/nozzleFlow';
import { computePopoverPosition, type PopoverPosition } from '../utils/popoverPosition';
import {
  hasExternalCamera,
  isStandaloneWebApp,
  openCameraWindow,
  readStoredCameraViewMode,
  storeCameraViewMode,
  type CameraViewMode,
} from '../utils/camera';
import { resolveDryingPresetKey, type DryingPreset } from '../utils/dryingPresets';
import { computeStartAfter, type DryingStartMode } from '../lib/scheduledDrying';
import {
  isExternalSpoolHidden,
  setExternalSpoolHidden as persistExternalSpoolHidden,
} from '../utils/printerCardPrefs';
import {
  BED_TEMP_DEFAULTS,
  CHAMBER_TEMP_DEFAULTS,
  FAN_SPEED_DEFAULTS,
  NOZZLE_TEMP_DEFAULTS,
  buildPresetOptions,
  parsePresetTriple,
} from '../utils/temperatureFanPresets';

// AMS drying popover dimensions — w-[280px] on the popover (four slot tiles
// in a row), estimated height covers header + slot tiles + recommendation +
// filament select + temp slider + duration + rotate-tray toggle + buttons.
// Over-estimating is fine (flip-above kicks in slightly earlier);
// under-estimating leaves the popover clipped off the bottom (the original bug
// at #1447).
const DRYING_POPOVER_WIDTH = 280;
// Height in "now" mode plus the tallest start-mode control; a conservative
// over-estimate just flips the popover above the trigger sooner.
const DRYING_POPOVER_ESTIMATED_HEIGHT = 560;
// The AMS dryers' temperature range: 45-65 °C on the AMS 2 Pro, 45-85 °C on
// the AMS HT and AMS 3H (whose popover state uses the HT's 'n3s').
const DRYING_MIN_TEMP = 45;
const dryingMaxTemp = (moduleType: string) => (moduleType === 'n3s' ? 85 : 65);
const clampDryingTemp = (temp: number, moduleType: string) =>
  Math.min(dryingMaxTemp(moduleType), Math.max(DRYING_MIN_TEMP, temp));
// How long Stop Drying waits for its confirming second click.
const DRYING_STOP_CONFIRM_MS = 4000;
// "Restart with these settings": how long to wait for the AMS to report the
// stopped cycle over before sending the new one, polling once a second.
const DRYING_RESTART_POLL_MS = 1000;
const DRYING_RESTART_POLLS = 15;
// The stopped cycle was still not over after that wait (still drying, cooling
// or stopping): the new one is not sent. The start endpoint does not check
// whether the unit is still drying, and the old cycle's cooling state would
// then pass for the new cycle having started.
class DryingRestartNotIdleError extends Error {}
// Delay presets for the "After delay" drying start mode, in minutes.
const DRYING_DELAY_OPTIONS = [30, 60, 120, 240, 480, 720, 1440];

// Every printer card reads the same fleet-wide scheduled-drying list.
const SCHEDULED_DRYINGS_KEY = ['scheduled-dryings'] as const;

// Why a due run has not started yet: every waiting_reason the scheduler can
// set. An unmapped one leaves the card showing a bare "Drying scheduled
// for ..." with no hint why nothing is happening.
const WAITING_REASON_KEYS: Record<string, string> = {
  ams_power_required: 'printers.drying.powerRequired',
  ams_retract_filament: 'printers.drying.retractFilament',
  ams_blocked: 'printers.drying.cannotDryNow',
  ams_not_found: 'printers.drying.waitingAmsNotFound',
  printer_offline: 'printers.drying.waitingOffline',
  printer_busy: 'printers.drying.waitingPrinterBusy',
  already_drying: 'printers.drying.waitingAlreadyDrying',
  interrupted: 'printers.drying.waitingInterrupted',
};

function waitingReasonKey(reason: string | null | undefined): string | undefined {
  return reason ? WAITING_REASON_KEYS[reason] : undefined;
}

// Why a scheduled drying failed, by the code the scheduler stores. A row with
// no code (failed before codes existed) or an unknown one shows the backend's
// English error_message instead.
const FAILED_REASON_KEYS: Record<string, string> = {
  screen_only: 'printers.drying.screenOnly',
  unsupported: 'printers.drying.notSupported',
  did_not_start: 'printers.drying.scheduleFailedDidNotStart',
};

function failedReasonKey(code: string | null | undefined): string | undefined {
  return code ? FAILED_REASON_KEYS[code] : undefined;
}

// Which cannot-dry code to name when the firmware reports several at once.
// Same priority as the backend's drying_preflight.primary_reason_code, so the
// button's tooltip and a scheduled row's waiting reason describe one blocked
// AMS the same way: codes 1 and 8 are a power-supply problem, 3 is filament
// left at the outlet, and both need the user to go and do something. The rest
// (AMS busy, cooling down) clear by themselves and share the generic wording.
function dryingBlockedKey(reasons: Array<number | string> | undefined): string {
  const codes = (reasons ?? []).map(r => Number(r));
  if (codes.some(c => c === 1 || c === 8)) return 'printers.drying.powerRequired';
  if (codes.includes(3)) return 'printers.drying.retractFilament';
  return 'printers.drying.cannotDryNow';
}
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { useTheme } from '../contexts/ThemeContext';
import { useAuth } from '../contexts/AuthContext';
import {
  Plus,
  Link,
  Unlink,
  Signal,
  Clock,
  MoreVertical,
  Trash2,
  RefreshCw,
  PackagePlus,
  SquareStack,
  RotateCw,
  Box,
  HardDrive,
  AlertTriangle,
  AlertCircle,
  Terminal,
  Power,
  Zap,
  Wrench,
  ChevronDown,
  Eye,
  EyeOff,
  Filter,
  Pencil,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  ArrowDown,
  Layers,
  Video,
  Search,
  Loader2,
  Square,
  Pause,
  Play,
  X,
  Fan,
  Wind,
  AirVent,
  Download,
  ScanSearch,
  CheckCircle,
  CheckSquare,
  XCircle,
  User,
  Home,
  Printer as PrinterIcon,
  Info,
  Cable,
  Flame,
  Hourglass,
  Repeat,
  Snowflake,
  Gauge,
  DoorOpen,
  DoorClosed,
  Move,
  LogIn,
  LogOut,
  MoreHorizontal,
  SlidersHorizontal,
  Stethoscope,
  ScanEye,
  LineChart as LineChartIcon,
  LayoutGrid,
  MonitorPlay,
  ExternalLink,
  PictureInPicture2,
  ThumbsUp,
  ThumbsDown,
  KeyRound,
} from 'lucide-react';
import { ConfirmOutcomeDialog } from '../components/ConfirmOutcomeDialog';

// Aliased: lucide-react already exports a `Link` icon into this module.
import { Link as RouterLink, useLocation, useNavigate } from 'react-router-dom';
import { api, discoveryApi, firmwareApi, withMediaToken, ApiError } from '../api/client';
import { formatDateOnly, formatDateTime, formatETA, formatDuration, formatDurationFromHours, parseUTCDate } from '../utils/date';
import type { LiveviewCamera, Printer, PrinterCreate, PrinterStatus, PandaBreathCommand, PandaBreathMode, PandaBreathState, AMSUnit, AMSTray, DiscoveredPrinter, FirmwareUpdateInfo, FirmwareUploadStatus, LinkedSpoolInfo, SpoolAssignment, HMSError, InventorySpool, SmartPlug, PrinterDiagnosticResult } from '../api/client';
import { Card, CardContent } from '../components/Card';
import { Button } from '../components/Button';
import { ConfirmModal } from '../components/ConfirmModal';
import { BulkPrinterToolbar, type PrinterState } from '../components/BulkPrinterToolbar';
import { FileManagerModal } from '../components/FileManagerModal';
import { useEmbeddedCameras } from '../contexts/EmbeddedCameraContext';
import { CameraWall } from '../components/CameraWall';
import { DEFAULT_CAM_WALL_TILE_SIZE } from '../components/camWallTileSize';
import { savedCamWallControlsMode, saveCamWallControlsMode, type CamWallControlsMode } from '../components/camWallControls';
import { ContextMenu, type ContextMenuItem } from '../components/ContextMenu';
import { MQTTDebugModal } from '../components/MQTTDebugModal';
import { HMSErrorModal, filterKnownHMSErrors, isSevereHMSError } from '../components/HMSErrorModal';
import { AiDetectionModal } from '../components/AiDetectionModal';
import {
  aiDetectionClass,
  aiDetectionLabel,
  detectionCameras,
  isPausedForCamera,
  OCTOEVERYWHERE_USAGE_LIMIT,
  type AiDetection,
} from '../utils/aiDetection';
import { PrinterQueueWidget } from '../components/PrinterQueueWidget';
import { PrinterHASensorRow } from '../components/PrinterHASensorRow';
import { AMSHistoryModal } from '../components/AMSHistoryModal';
import { AmsBackupModal } from '../components/AmsBackupModal';
import { HeaterHistoryModal } from '../components/HeaterHistoryModal';
import type { DryingPlan, HeaterSensorKind } from '../api/client';
import type { AirPurifierMode } from '../api/client';
import { FilamentHoverCard, EmptySlotHoverCard } from '../components/FilamentHoverCard';
import { AssignSpoolModal } from '../components/AssignSpoolModal';
import { DRYING_CONTROL_HEIGHT, DRYING_FOCUS_RING, DRYING_TOUCH_HEIGHT, DryerSlotTiles, DryerSlotsHeader, DryingPlanSummary, DryingStatusView, type DryerTile } from '../components/DryingPopoverParts';
import { Toggle } from '../components/Toggle';
import { hasRfidTag, type RfidTag } from '../utils/rfidTagLink';
import { LinkTagModal, type LinkTagTarget } from '../components/LinkTagModal';
import { ConfigureAmsSlotModal } from '../components/ConfigureAmsSlotModal';
import { useToast } from '../contexts/ToastContext';
import { ChamberLight } from '../components/icons/ChamberLight';
import { AirPurifierIcon } from '../components/icons/AirPurifierIcon';
import { PlateClearedIcon } from '../components/icons/PlateClearedIcon';
import { SkipObjectsModal, SkipObjectsIcon } from '../components/SkipObjectsModal';
import { FileUploadModal } from '../components/FileUploadModal';
import { PrintModal } from '../components/PrintModal';
import { PrinterInfoModal } from '../components/PrinterInfoModal';
import { FeedDirectionModal } from '../components/FeedDirectionModal';
import { plateCheckFailureText } from '../utils/plateCheck';
import { ams3hDryerGridColumns, rackSlotGridColumns, rackSlotGridPlacement, amsUnitSlotCount, isAms3hUnit, isAms3pUnit, isDryerSlot, rackHasLoadedSlot, rackExternalForSlot, rackExternalLabel, amsHasLoadedTray, getAmsLabel, getEmptySlotKind, getGlobalTrayId, getFillBarColor, getSpoolmanFillLevel, getFallbackSpoolTag, installedNozzleDiameters, inventoryFillOverAms, isAmsHtUnit, isBambuLabSpool, trayForSlot, resolveSlotNozzleDiameter, resolveSlotExtruder, formatSlotLabel, slotPresetDescribesTray, FTS_INLET_SIDE } from '../utils/amsHelpers';
import { externalSlotLink, externalSlotName, useExternalSlots } from '../utils/externalSlot';
import { ExternalSlotSettingsModal } from '../components/ExternalSlotSettingsModal';
import { EXTERNAL_AMS_ID, RACK_SLOT_COUNT, externalHotend, isRackAms, rackSlotCount, externalSlotIndex, isExternalTray, layoutAmsType, locateTray, trayLayoutOf } from '../utils/trayIds';
import { MAX_CHAMBER_TEMP_C, PANDA_BREATH_MAX_TARGET_C, getPrinterImage, getWifiStrength, filterCompatibleQueueItems, externalSpoolSets, isPrinterCurrentlyDispatchable, IDLE_PRINTER_STATES } from '../utils/printer';
import { FilamentSlotCircle } from '../components/FilamentSlotCircle';
import { Collapsible } from '../components/Collapsible';
import { ConnectionDiagnosticModal, DiagnosticChecklist } from '../components/ConnectionDiagnostic';
import { getColorName, parseFilamentColor, isLightColor } from '../utils/colors';
import { NumberInput } from '../components/NumberInput';
import { getCurrencySymbol } from '../utils/currency';
import { useUiSettings } from '../hooks/useUiSettings';
import { isSlicedLibraryFile, mayBeSlicedFileName } from '../utils/libraryFiles';
import { NO_AUTOFILL_SECRET } from '../utils/noAutofill';

/** The spool Bambuddy has assigned to a slot the printer reports loaded but
 *  blank: typically one swapped in mid-print after a runout, which the printer
 *  takes no configuration for until the print is over (#3434). The card shows
 *  it, in the spool's colour, instead of a bare "?".
 *
 *  With `inDryer`, also a spool assigned to a dryer slot the printer reports
 *  physically empty: put in without feeding its filament, which the drying
 *  plan dries as `notLoaded` (#3892). Shown so it can be seen and unassigned;
 *  it was invisible on the card before. */
function pendingSlotSpool(
  emptyKind: 'physical' | 'reset' | null,
  spool: { brand?: string | null; material?: string | null; subtype?: string | null; color_name?: string | null; rgba?: string | null } | null | undefined,
  onUnassign: (() => void) | undefined,
  inDryer = false,
): { label: string; colorHex: string | null; material: string; notLoaded: boolean; onUnassign?: () => void } | null {
  const notLoaded = inDryer && emptyKind === 'physical';
  if ((emptyKind !== 'reset' && !notLoaded) || !spool) return null;
  const name = [spool.brand, spool.material, spool.subtype].filter(Boolean).join(' ');
  return {
    label: spool.color_name ? `${name} (${spool.color_name})` : name,
    colorHex: spool.rgba ?? null,
    material: spool.material ?? '',
    notLoaded,
    onUnassign,
  };
}

// The status filter's options, and the only values it may hold. One list so a
// saved filter cannot be validated against a set the dropdown has since moved
// on from (#2833). Labels stay literal so they remain greppable.
const STATUS_FILTER_OPTIONS = [
  { value: 'all', labelKey: 'printers.filter.allStatuses' },
  { value: 'printing', labelKey: 'printers.status.printing' },
  { value: 'paused', labelKey: 'printers.status.paused' },
  { value: 'idle', labelKey: 'printers.status.idle' },
  { value: 'finished', labelKey: 'printers.status.finished' },
  { value: 'error', labelKey: 'printers.status.error' },
  { value: 'offline', labelKey: 'printers.status.offline' },
] as const;

function isKnownStatusFilter(value: string | null): boolean {
  return STATUS_FILTER_OPTIONS.some(option => option.value === value);
}

export interface SpoolmanSlotAssignmentRow {
  printer_id: number;
  ams_id: number;
  tray_id: number;
  spoolman_spool_id: number;
}

// Color names resolve via getColorName() which reads the backend color_catalog
// (loaded once by ColorCatalogProvider). No hardcoded tables here — see #857.

// Format K value with 3 decimal places, default to 0.020 if null
function formatKValue(k: number | null | undefined): string {
  const value = k ?? 0.020;
  return value.toFixed(3);
}

// K-profile value shown on the slot card itself (#2532) rather than only inside
// the hover popup, the way BambuStudio shows it per slot.
//
// `k` arrives already gated on the slot being loaded; falsy means the printer
// never reported a calibration for it. formatKValue() substitutes 0.020 for a
// missing value, which is captioned inside the hover card but would read as a
// real measurement on this permanent, uncaptioned line -- so an uncalibrated
// slot gets no value at all. A ternary rather than `k && <div/>`: a firmware-
// reported 0 makes that expression evaluate to the number 0, and React renders
// numbers, putting a bare "0" under the material name.
//
// `reserve` holds the row's height open on the slots without a value whenever
// some other slot on the same card has one, so every fill bar stays on one line.
function KValueLine({ k, reserve }: { k: number | null | undefined; reserve: boolean }) {
  const { t } = useTranslation();
  const className = 'text-[length:var(--pc-t8,8px)] text-bambu-gray tabular-nums leading-none truncate';
  if (!k) {
    return reserve ? <div className={className} aria-hidden="true">&nbsp;</div> : null;
  }
  // Short label, full localized name on the title: "K Factor" / "K-Faktor" /
  // "Facteur K" clipped the value itself below ~70px, and the slot grid floor is
  // 3.5rem. tabular-nums rather than font-mono, which resolved to a different
  // family per browser and so measured differently in Safari.
  return (
    <div className={className} title={t('ams.kFactor')}>
      {t('ams.kFactorShort')} {formatKValue(k)}
    </div>
  );
}

// Nozzle side indicators (Bambu Lab style - square badge with L/R)
function NozzleBadge({ side }: { side: 'L' | 'R' }) {
  const { mode } = useTheme();
  const { t } = useTranslation();
  // Light mode: #e7f5e9 (light green), Dark mode: #1a4d2e (dark green)
  const bgColor = mode === 'dark' ? '#1a4d2e' : '#e7f5e9';
  return (
    <span
      className="inline-flex items-center justify-center w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] text-[length:var(--pc-t10,10px)] font-bold rounded"
      style={{ backgroundColor: bgColor, color: '#00ae42' }}
      title={side === 'L' ? t('common.left') : t('common.right')}
    >
      {side}
    </span>
  );
}

// Filament Track Switch inlet indicator. Same L/R lettering as NozzleBadge but
// deliberately a different colour, because it means something different: this
// AMS is plumbed into one switch inlet and reaches BOTH nozzles through it.
function InletBadge({ inlet, title }: { inlet: 'A' | 'B'; title: string }) {
  const { mode } = useTheme();
  const bgColor = mode === 'dark' ? '#1e3a5f' : '#e3f0fb';
  return (
    <span
      className="inline-flex items-center justify-center w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] text-[length:var(--pc-t10,10px)] font-bold rounded"
      style={{ backgroundColor: bgColor, color: '#3b82f6' }}
      title={title}
    >
      {FTS_INLET_SIDE[inlet]}
    </span>
  );
}

/**
 * Which side indicator, if any, belongs on an AMS card header.
 *
 * Three sources, in descending authority:
 *   1. A Filament Track Switch inlet binding — the AMS feeds both nozzles
 *      through the switch, so the inlet is the only meaningful label.
 *   2. A real extruder id from ams_extruder_map.
 *   3. The AMS unit id, as a last-resort guess for dual-nozzle printers that
 *      never reported a map. This one is only a guess, and it is suppressed
 *      when a switch is installed: with an FTS every unit reports extruder
 *      0xE, so the fallback would silently label AMS 0 "R" and AMS 1 "L" from
 *      nothing but their unit numbers.
 */
function amsSideBadge(
  amsId: number,
  amsExtruderMap: Record<string, number>,
  amsSwitchInlet: Record<string, 'A' | 'B'>,
  ftsInstalled: boolean
): { kind: 'inlet'; inlet: 'A' | 'B' } | { kind: 'nozzle'; side: 'L' | 'R' } | null {
  const inlet = amsSwitchInlet[String(amsId)];
  if (inlet) return { kind: 'inlet', inlet };

  const mapped = amsExtruderMap[String(amsId)];
  const extruderId = mapped !== undefined ? mapped : ftsInstalled ? undefined : amsId >= 128 ? amsId - 128 : amsId;
  if (extruderId === 1) return { kind: 'nozzle', side: 'L' };
  if (extruderId === 0) return { kind: 'nozzle', side: 'R' };
  return null;
}

// Expand nozzle type codes to material names
// Handles full text ("hardened_steel"), 2-char codes ("HS"/"HH"), and 4-char codes ("HS01")
// Material mapping: 00=stainless steel, 01=hardened steel, 05=tungsten carbide
function nozzleTypeName(type: string, t: (key: string) => string): string {
  if (!type) return '';
  // Full text names (from main nozzle info)
  if (type.includes('hardened')) return t('printers.nozzleHardenedSteel');
  if (type.includes('stainless')) return t('printers.nozzleStainlessSteel');
  if (type.includes('tungsten')) return t('printers.nozzleTungstenCarbide');
  // 4-char codes (e.g. "HS01"): last 2 digits = material
  if (type.length >= 4) {
    const material = type.slice(2, 4);
    if (material === '00') return t('printers.nozzleStainlessSteel');
    if (material === '01') return t('printers.nozzleHardenedSteel');
    if (material === '05') return t('printers.nozzleTungstenCarbide');
  }
  // 2-digit numeric codes
  if (type === '00') return t('printers.nozzleStainlessSteel');
  if (type === '01') return t('printers.nozzleHardenedSteel');
  if (type === '05') return t('printers.nozzleTungstenCarbide');
  // 2-char alpha codes: H prefix = hardened steel
  if (type.startsWith('H')) return t('printers.nozzleHardenedSteel');
  return type;
}

// The flow a nozzle type code names: HS standard, HH high flow, HU / HT the TPU
// nozzles, HB E3D high flow.
function nozzleFlowName(type: string, t: (key: string) => string): string {
  const flow = normaliseFlow(type);
  return flow ? t(FLOW_NAME_KEYS[flow]) : '';
}

// Per-slot hover card for nozzle rack
// activeStatus: when true, show "Active" instead of "Mounted"/"Docked" (for hotend nozzles)
function NozzleSlotHoverCard({ slot, index, activeStatus, filamentName, children }: {
  slot: import('../api/client').NozzleRackSlot;
  index: number;
  activeStatus?: boolean;
  filamentName?: string;
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const [isVisible, setIsVisible] = useState(false);
  const [position, setPosition] = useState<'top' | 'bottom'>('top');
  const triggerRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const isEmpty = !slot.nozzle_diameter && !slot.nozzle_type;
  // Mounted = on an extruder: ids below 0x10, rack ids from 0x10 up, as Bambu
  // Studio tells them apart (DevNozzleSystem). `stat` says whether the nozzle's
  // info is reliable and normal, not where it is (#3442: an H3C hotend without
  // RFID reports stat 1 in the rack). Empty rack placeholders have negative ids.
  const isMounted = slot.id >= 0 && slot.id < 16;

  useEffect(() => {
    if (isVisible && triggerRef.current && cardRef.current) {
      const triggerRect = triggerRef.current.getBoundingClientRect();
      const cardHeight = cardRef.current.offsetHeight;
      const headerHeight = 56;
      const spaceAbove = triggerRect.top - headerHeight;
      const spaceBelow = window.innerHeight - triggerRect.bottom;
      if (spaceAbove < cardHeight + 12 && spaceBelow > spaceAbove) {
        setPosition('bottom');
      } else {
        setPosition('top');
      }
    }
  }, [isVisible]);

  const handleMouseEnter = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => setIsVisible(true), 80);
  };

  const handleMouseLeave = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => setIsVisible(false), 100);
  };

  useEffect(() => {
    return () => {
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
    };
  }, []);

  const filamentCss = parseFilamentColor(slot.filament_color);
  const typeFull = nozzleTypeName(slot.nozzle_type, t);
  const flowFull = nozzleFlowName(slot.nozzle_type, t);

  return (
    <div
      ref={triggerRef}
      className="relative"
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      {children}

      {isVisible && (
        <div
          ref={cardRef}
          className={`
            absolute left-1/2 -translate-x-1/2 z-50
            ${position === 'top' ? 'bottom-full mb-2' : 'top-full mt-2'}
            animate-in fade-in-0 zoom-in-95 duration-150
          `}
          style={{ maxWidth: 'calc(100vw - 24px)' }}
        >
          <div className="w-44 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-xl overflow-hidden backdrop-blur-sm">
            {isEmpty ? (
              <div className="px-3 py-2 text-xs text-bambu-gray text-center whitespace-nowrap">
                {t('printers.nozzleSlotEmpty', { slot: index + 1 })}
              </div>
            ) : (
              <div className="p-2.5 space-y-1.5">
                {/* Diameter */}
                <div className="flex items-center justify-between">
                  <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleDiameter')}</span>
                  <span className="text-xs text-white font-semibold">{slot.nozzle_diameter} mm</span>
                </div>

                {/* Type */}
                {typeFull && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleType')}</span>
                    <span className="text-xs text-white font-semibold truncate max-w-[100px]">{typeFull}</span>
                  </div>
                )}

                {/* Flow (hide if empty) */}
                {flowFull && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleFlow')}</span>
                    <span className="text-xs text-white font-semibold">{flowFull}</span>
                  </div>
                )}

                {/* Status badge */}
                <div className="flex items-center justify-between">
                  <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleStatus')}</span>
                  <span className={`text-[length:var(--pc-t10,10px)] font-bold px-1.5 py-0.5 rounded ${
                    activeStatus || isMounted
                      ? 'bg-green-900/50 text-green-400'
                      : 'bg-bambu-dark-tertiary text-bambu-gray'
                  }`}>
                    {activeStatus ? t('printers.nozzleActive') : isMounted ? t('printers.nozzleMounted') : t('printers.nozzleDocked')}
                  </span>
                </div>

                {/* Wear (hide if null) */}
                {slot.wear != null && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleWear')}</span>
                    <span className="text-xs text-white font-semibold">{slot.wear}%</span>
                  </div>
                )}

                {/* Print time (H2C firmware only, hide if not reported) */}
                {slot.print_time_s != null && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzlePrintTime')}</span>
                    <span className="text-xs text-white font-semibold">{formatDuration(slot.print_time_s)}</span>
                  </div>
                )}

                {/* Max Temp (hide if 0) */}
                {slot.max_temp > 0 && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleMaxTemp')}</span>
                    <span className="text-xs text-white font-semibold">{slot.max_temp}°C</span>
                  </div>
                )}

                {/* Serial (hide if empty) */}
                {slot.serial_number && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleSerial')}</span>
                    <span className="text-[length:var(--pc-t10,10px)] text-white font-mono truncate max-w-[80px]">{slot.serial_number}</span>
                  </div>
                )}

                {/* Filament: material type + color swatch (hide if no color) */}
                {(filamentCss || slot.filament_type) && (
                  <div className="flex items-center justify-between">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.nozzleFilament')}</span>
                    <div className="flex items-center gap-1">
                      {filamentCss && (
                        <div className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] rounded-sm border border-white/20" style={{ backgroundColor: filamentCss }} />
                      )}
                      <span className="text-[length:var(--pc-t10,10px)] text-white font-semibold truncate max-w-[100px]">{filamentName || slot.filament_type || slot.filament_id || ''}</span>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Arrow pointer */}
          <div
            className={`
              absolute left-1/2 -translate-x-1/2 w-0 h-0
              border-l-[6px] border-l-transparent
              border-r-[6px] border-r-transparent
              ${position === 'top'
                ? 'top-full border-t-[6px] border-t-bambu-dark-tertiary'
                : 'bottom-full border-b-[6px] border-b-bambu-dark-tertiary'}
            `}
          />
        </div>
      )}
    </div>
  );
}

// Dual-nozzle hover card showing L and R nozzle details side by side
function DualNozzleHoverCard({ leftSlot, rightSlot, activeNozzle, filamentInfo, children }: {
  leftSlot?: import('../api/client').NozzleRackSlot;
  rightSlot?: import('../api/client').NozzleRackSlot;
  activeNozzle: 'L' | 'R';
  filamentInfo?: Record<string, { name: string; k: number | null }>;
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const [isVisible, setIsVisible] = useState(false);
  const [position, setPosition] = useState<'top' | 'bottom'>('top');
  const triggerRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (isVisible && triggerRef.current && cardRef.current) {
      const triggerRect = triggerRef.current.getBoundingClientRect();
      const cardHeight = cardRef.current.offsetHeight;
      const headerHeight = 56;
      const spaceAbove = triggerRect.top - headerHeight;
      const spaceBelow = window.innerHeight - triggerRect.bottom;
      if (spaceAbove < cardHeight + 12 && spaceBelow > spaceAbove) {
        setPosition('bottom');
      } else {
        setPosition('top');
      }
    }
  }, [isVisible]);

  const handleMouseEnter = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => setIsVisible(true), 80);
  };

  const handleMouseLeave = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => setIsVisible(false), 100);
  };

  useEffect(() => {
    return () => { if (timeoutRef.current) clearTimeout(timeoutRef.current); };
  }, []);

  if (!leftSlot && !rightSlot) return <>{children}</>;

  const renderColumn = (slot: import('../api/client').NozzleRackSlot, side: 'L' | 'R') => {
    const isActive = activeNozzle === side;
    const typeFull = nozzleTypeName(slot.nozzle_type, t);
    const flowFull = nozzleFlowName(slot.nozzle_type, t);
    const filamentCss = parseFilamentColor(slot.filament_color);
    const filamentName = slot.filament_id ? filamentInfo?.[slot.filament_id]?.name : undefined;
    return (
      <div className="flex-1 space-y-1.5">
        <div className={`text-[length:var(--pc-t10,10px)] font-bold pb-1 border-b border-bambu-dark-tertiary/50 ${isActive ? 'text-amber-700 dark:text-amber-400' : 'text-bambu-gray'}`}>
          {side === 'L' ? t('common.left') : t('common.right')}
        </div>
        {slot.nozzle_diameter && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleDiameter')}</span>
            <span className="text-xs text-white font-semibold">{slot.nozzle_diameter} mm</span>
          </div>
        )}
        {typeFull && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleType')}</span>
            <span className="text-[length:var(--pc-t10,10px)] text-white font-semibold">{typeFull}</span>
          </div>
        )}
        {flowFull && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleFlow')}</span>
            <span className="text-[length:var(--pc-t10,10px)] text-white font-semibold">{flowFull}</span>
          </div>
        )}
        <div className="flex items-center justify-between">
          <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleStatus')}</span>
          <span className={`text-[length:var(--pc-t10,10px)] font-bold px-1.5 py-0.5 rounded ${
            isActive
              ? 'bg-green-900/50 text-green-400'
              : 'bg-bambu-dark-tertiary text-bambu-gray'
          }`}>
            {isActive ? t('printers.nozzleActive') : t('printers.nozzleIdle')}
          </span>
        </div>
        {slot.wear != null && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleWear')}</span>
            <span className="text-xs text-white font-semibold">{slot.wear}%</span>
          </div>
        )}
        {slot.print_time_s != null && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzlePrintTime')}</span>
            <span className="text-xs text-white font-semibold">{formatDuration(slot.print_time_s)}</span>
          </div>
        )}
        {/* Serial and max temp only available on the right (removable) nozzle */}
        {side === 'R' && slot.max_temp > 0 && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleMaxTemp')}</span>
            <span className="text-xs text-white font-semibold">{slot.max_temp}°C</span>
          </div>
        )}
        {side === 'R' && slot.serial_number && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleSerial')}</span>
            <span className="text-[length:var(--pc-t10,10px)] text-white font-mono">{slot.serial_number}</span>
          </div>
        )}
        {(filamentCss || slot.filament_type || slot.filament_id) && (
          <div className="flex items-center justify-between">
            <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray">{t('printers.nozzleFilament')}</span>
            <div className="flex items-center gap-1">
              {filamentCss && (
                <div className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] rounded-sm border border-white/20" style={{ backgroundColor: filamentCss }} />
              )}
              <span className="text-[length:var(--pc-t10,10px)] text-white font-semibold truncate max-w-[100px]">
                {filamentName || slot.filament_type || slot.filament_id || ''}
              </span>
            </div>
          </div>
        )}
      </div>
    );
  };

  return (
    <div
      ref={triggerRef}
      className="relative flex-1"
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      {children}

      {isVisible && (
        <div
          ref={cardRef}
          className={`
            absolute left-1/2 -translate-x-1/2 z-50
            ${position === 'top' ? 'bottom-full mb-2' : 'top-full mt-2'}
            animate-in fade-in-0 zoom-in-95 duration-150
          `}
          style={{ maxWidth: 'calc(100vw - 24px)' }}
        >
          <div className="w-96 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-xl overflow-hidden backdrop-blur-sm">
            <div className="p-2.5 flex gap-3">
              {leftSlot && renderColumn(leftSlot, 'L')}
              {leftSlot && rightSlot && <div className="w-px bg-bambu-dark-tertiary/50" />}
              {rightSlot && renderColumn(rightSlot, 'R')}
            </div>
          </div>

          {/* Arrow pointer */}
          <div
            className={`
              absolute left-1/2 -translate-x-1/2 w-0 h-0
              border-l-[6px] border-l-transparent
              border-r-[6px] border-r-transparent
              ${position === 'top'
                ? 'top-full border-t-[6px] border-t-bambu-dark-tertiary'
                : 'bottom-full border-b-[6px] border-b-bambu-dark-tertiary'}
            `}
          />
        </div>
      )}
    </div>
  );
}

// H2C Nozzle Rack Card — compact single row showing 6-position tool-changer dock.
// A rack printer has one hotend per rack AMS slot (the H3C nine, rack ids
// 16-24; the P3C seven, 16-22). The one on the toolhead reports id 0 with
// `addr_id` = its rack position, so it is drawn there, ringed.
function NozzleRackCard({ slots, filamentInfo, rackPrinter = false, rackSize = RACK_SLOT_COUNT }: { slots: import('../api/client').NozzleRackSlot[]; filamentInfo?: Record<string, { name: string; k: number | null }>; rackPrinter?: boolean; rackSize?: number }) {
  const { t } = useTranslation();
  // Rack nozzles only (IDs >= 2) — excludes L/R hotend nozzles (IDs 0, 1).
  // H2C rack slot IDs are fixed at 16..21. When a nozzle is picked up into the
  // hotend the firmware omits that rack ID entirely, so we must map by the fixed
  // base — computing it from min(present IDs) shifts everything left when slot 16
  // is the one currently mounted (#943).
  const rackNozzles = slots.filter(s => s.id >= 2);
  const RACK_SIZE = rackPrinter ? rackSize : 6;
  const RACK_BASE_ID = 16;
  const mountedAt = (i: number) =>
    rackPrinter ? slots.find(s => s.id === 0 && s.addr_id === i) : undefined;
  const rackSlots: (import('../api/client').NozzleRackSlot)[] = Array.from(
    { length: RACK_SIZE },
    (_, i) => rackNozzles.find(s => s.id === RACK_BASE_ID + i) ?? mountedAt(i) ?? {
      id: -(i + 1), nozzle_type: '', nozzle_diameter: '', wear: null, stat: null,
      max_temp: 0, serial_number: '', filament_color: '', filament_id: '', filament_type: '',
    },
  );

  return (
    // Sized to its contents rather than growing: the six chips are a fixed
    // width at any one card size, so extra width would be dead space taken
    // from the temperature cards beside it — which are flex-1 with a 0 basis
    // and wrap their values ("220° / 220°") as soon as they lose it. Shrink
    // stays enabled so the card still gives way on a narrow printer card
    // instead of overflowing.
    <div className="text-center px-2.5 py-1.5 bg-bambu-dark rounded-lg flex-[0_1_auto] flex flex-col justify-center">
      <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray mb-1">{t('printers.nozzleRack')}</p>
      <div className={`flex gap-[3px] justify-center${rackPrinter ? ' flex-wrap' : ''}`}>
        {rackSlots.map((slot, i) => {
          const isEmpty = !slot.nozzle_diameter && !slot.nozzle_type;
          const isMounted = rackPrinter && slot.id === 0;
          const filamentBg = !isEmpty ? parseFilamentColor(slot.filament_color) : null;
          const lightBg = filamentBg ? isLightColor(slot.filament_color) : false;

          return (
            <NozzleSlotHoverCard key={slot.id >= 0 ? slot.id : `empty-${i}`} slot={slot} index={i} filamentName={slot.filament_id ? filamentInfo?.[slot.filament_id]?.name : undefined}>
              <div className="flex flex-col items-center gap-0.5">
                <div
                  data-rack-mounted={isMounted ? 'true' : undefined}
                  title={isMounted ? t('printers.nozzleRackMounted') : undefined}
                  className={`w-[var(--pc-i7,28px)] h-[var(--pc-i7,28px)] rounded flex items-center justify-center cursor-default transition-colors border-b-2 ${
                    isEmpty
                      ? 'bg-bambu-dark-tertiary/20 border-bambu-dark-tertiary/20'
                      : 'bg-bambu-dark-tertiary/40 border-bambu-dark-tertiary/40'
                  }${isMounted ? ' ring-2 ring-bambu-green ring-offset-1 ring-offset-bambu-dark' : ''}`}
                  style={filamentBg ? { backgroundColor: filamentBg } : undefined}
                >
                  <span
                    data-rack-diameter
                    className={`text-[length:var(--pc-t10,10px)] font-semibold ${isEmpty ? 'text-bambu-gray/30' : lightBg ? 'text-black/80' : 'text-white'}`}
                    style={filamentBg && !lightBg ? { textShadow: '0 1px 3px rgba(0,0,0,0.9)' } : undefined}
                  >
                    {isEmpty ? '—' : (slot.nozzle_diameter || '?')}
                  </span>
                </div>
                {/* Physical rack position, so "swap the nozzle in slot 4" can be
                    acted on without counting chips. Sits below the chip rather
                    than inside it: the chip is barely wider than its own
                    diameter text and already carries that over a
                    filament-coloured background. */}
                <span className={`text-[length:var(--pc-t8,8px)] leading-none tabular-nums ${isMounted ? 'text-bambu-green font-semibold' : 'text-bambu-gray/70'}`}>
                  {i + 1}
                </span>
              </div>
            </NozzleSlotHoverCard>
          );
        })}
      </div>
    </div>
  );
}

// Water drop SVG - empty outline (Bambu Lab style from bambu-humidity)
function WaterDropEmpty({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 36 54" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M17.8131 0.00538C18.4463 -0.15091 20.3648 3.14642 20.8264 3.84781C25.4187 10.816 35.3089 26.9368 35.9383 34.8694C37.4182 53.5822 11.882 61.3357 2.53721 45.3789C-1.73471 38.0791 0.016 32.2049 3.178 25.0232C6.99221 16.3662 12.6411 7.90372 17.8131 0.00538ZM18.3738 7.24807L17.5881 7.48441C14.4452 12.9431 10.917 18.2341 8.19369 23.9368C4.6808 31.29 1.18317 38.5479 7.69403 45.5657C17.3058 55.9228 34.9847 46.8808 31.4604 32.8681C29.2558 24.0969 22.4207 15.2913 18.3776 7.24807H18.3738Z" fill="#C3C2C1"/>
    </svg>
  );
}

// Water drop SVG - half filled with blue water (Bambu Lab style from bambu-humidity)
function WaterDropHalf({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 35 53" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M17.3165 0.0038C17.932 -0.14959 19.7971 3.08645 20.2458 3.77481C24.7103 10.6135 34.3251 26.4346 34.937 34.2198C36.3757 52.5848 11.5505 60.1942 2.46584 44.534C-1.68714 37.3735 0.0148 31.6085 3.08879 24.5603C6.79681 16.0605 12.2884 7.75907 17.3165 0.0038ZM17.8615 7.11561L17.0977 7.34755C14.0423 12.7048 10.6124 17.8974 7.96483 23.4941C4.54975 30.7107 1.14949 37.8337 7.47908 44.721C16.8233 54.8856 34.01 46.0117 30.5838 32.2595C28.4405 23.6512 21.7957 15.0093 17.8652 7.11561H17.8615Z" fill="#C3C2C1"/>
      <path d="M5.03547 30.112C9.64453 30.4936 11.632 35.7985 16.4154 35.791C19.6339 35.7873 20.2161 33.2283 22.3853 31.6197C31.6776 24.7286 33.5835 37.4894 27.9881 44.4254C18.1878 56.5653 -1.16063 44.6013 5.03917 30.1158L5.03547 30.112Z" fill="#1F8FEB"/>
    </svg>
  );
}

// Water drop SVG - fully filled with blue water (Bambu Lab style from bambu-humidity)
function WaterDropFull({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 36 54" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M17.9625 4.48059L4.77216 26.3154L2.08228 40.2175L10.0224 50.8414H23.1594L33.3246 42.1693V30.2455L17.9625 4.48059Z" fill="#1F8FEB"/>
      <path d="M17.7948 0.00538C18.4273 -0.15091 20.3438 3.14642 20.8048 3.84781C25.3921 10.816 35.2715 26.9368 35.9001 34.8694C37.3784 53.5822 11.8702 61.3357 2.53562 45.3789C-1.73163 38.0829 0.0134 32.2087 3.1757 25.027C6.98574 16.3662 12.6284 7.90372 17.7948 0.00538ZM18.3549 7.24807L17.57 7.48441C14.4306 12.9431 10.9063 18.2341 8.1859 23.9368C4.67686 31.29 1.18305 38.5479 7.68679 45.5657C17.2881 55.9228 34.9476 46.8808 31.4271 32.8681C29.2249 24.0969 22.3974 15.2913 18.3587 7.24807H18.3549Z" fill="#C3C2C1"/>
    </svg>
  );
}

// Thermometer SVG - empty outline
function ThermometerEmpty({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 12 20" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M6 0.5C4.6 0.5 3.5 1.6 3.5 3V12.1C2.6 12.8 2 13.9 2 15C2 17.2 3.8 19 6 19C8.2 19 10 17.2 10 15C10 13.9 9.4 12.8 8.5 12.1V3C8.5 1.6 7.4 0.5 6 0.5Z" stroke="#C3C2C1" strokeWidth="1" fill="none"/>
      <circle cx="6" cy="15" r="2.5" stroke="#C3C2C1" strokeWidth="1" fill="none"/>
    </svg>
  );
}

// Thermometer SVG - half filled (gold - same as humidity fair)
function ThermometerHalf({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 12 20" fill="none" xmlns="http://www.w3.org/2000/svg">
      <rect x="4.5" y="8" width="3" height="4.5" fill="#d4a017" rx="0.5"/>
      <circle cx="6" cy="15" r="2" fill="#d4a017"/>
      <path d="M6 0.5C4.6 0.5 3.5 1.6 3.5 3V12.1C2.6 12.8 2 13.9 2 15C2 17.2 3.8 19 6 19C8.2 19 10 17.2 10 15C10 13.9 9.4 12.8 8.5 12.1V3C8.5 1.6 7.4 0.5 6 0.5Z" stroke="#C3C2C1" strokeWidth="1" fill="none"/>
    </svg>
  );
}

// Thermometer SVG - fully filled (red - same as humidity bad)
function ThermometerFull({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 12 20" fill="none" xmlns="http://www.w3.org/2000/svg">
      <rect x="4.5" y="3" width="3" height="9.5" fill="#c62828" rx="0.5"/>
      <circle cx="6" cy="15" r="2" fill="#c62828"/>
      <path d="M6 0.5C4.6 0.5 3.5 1.6 3.5 3V12.1C2.6 12.8 2 13.9 2 15C2 17.2 3.8 19 6 19C8.2 19 10 17.2 10 15C10 13.9 9.4 12.8 8.5 12.1V3C8.5 1.6 7.4 0.5 6 0.5Z" stroke="#C3C2C1" strokeWidth="1" fill="none"/>
    </svg>
  );
}

// Nozzle icon - schematic hot-end view (filament body + heater block + tip).
// Added for visual parity with the thermometer icons on the dual-nozzle card
// that previously had no icon at all (#1115, design by @m4rtini2).
function NozzleIcon({ className }: { className?: string }) {
  return (
    <svg
      className={className}
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <rect x="9.2" y="3.4" width="5.6" height="8.1" />
      <rect x="6" y="11.5" width="12.1" height="3.7" />
      <path d="M 7.3 15.2 L 12.1 19.6 L 16.7 15.2" />
    </svg>
  );
}

// Heater thermometer icon - filled when heating, outline when off
interface HeaterThermometerProps {
  className?: string;
  color: string;  // The color class (e.g., "text-orange-400")
  isHeating: boolean;
}

function HeaterThermometer({ className, color, isHeating }: HeaterThermometerProps) {
  // Extract the actual color from Tailwind class for SVG fill
  const colorMap: Record<string, string> = {
    'text-orange-400': '#fb923c',
    'text-blue-400': '#60a5fa',
    'text-green-400': '#4ade80',
  };
  const fillColor = colorMap[color] || '#888';

  // Glow style when heating
  const glowStyle = isHeating ? {
    filter: `drop-shadow(0 0 4px ${fillColor}) drop-shadow(0 0 8px ${fillColor})`,
  } : {};

  if (isHeating) {
    // Filled thermometer with glow - heater is ON
    return (
      <svg className={className} style={glowStyle} viewBox="0 0 12 20" fill="none" xmlns="http://www.w3.org/2000/svg">
        <rect x="4.5" y="3" width="3" height="9.5" fill={fillColor} rx="0.5"/>
        <circle cx="6" cy="15" r="2" fill={fillColor}/>
        <path d="M6 0.5C4.6 0.5 3.5 1.6 3.5 3V12.1C2.6 12.8 2 13.9 2 15C2 17.2 3.8 19 6 19C8.2 19 10 17.2 10 15C10 13.9 9.4 12.8 8.5 12.1V3C8.5 1.6 7.4 0.5 6 0.5Z" stroke={fillColor} strokeWidth="1" fill="none"/>
      </svg>
    );
  }

  // Empty thermometer - heater is OFF
  return (
    <svg className={className} viewBox="0 0 12 20" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M6 0.5C4.6 0.5 3.5 1.6 3.5 3V12.1C2.6 12.8 2 13.9 2 15C2 17.2 3.8 19 6 19C8.2 19 10 17.2 10 15C10 13.9 9.4 12.8 8.5 12.1V3C8.5 1.6 7.4 0.5 6 0.5Z" stroke={fillColor} strokeWidth="1" fill="none"/>
      <circle cx="6" cy="15" r="2.5" stroke={fillColor} strokeWidth="1" fill="none"/>
    </svg>
  );
}

// AMS Filament Backup tri-state indicator + toggle.
// state=true  → ON, click to disable
// state=false → OFF, click opens modal
// state=null  → unknown/unsupported (e.g. A1 family), click disabled
interface AmsBackupBadgeProps {
  state: boolean | null;
  onClick: () => void;
}

function AmsBackupBadge({ state, onClick }: AmsBackupBadgeProps) {
  const { t } = useTranslation();
  const known = state !== null;

  let className = 'flex items-center justify-center w-[18px] h-[18px] rounded text-[length:var(--pc-t10,10px)] transition-colors ';
  let title: string;
  if (state === true) {
    className += known
      ? 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400 hover:bg-blue-500/30 cursor-pointer'
      : 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400 cursor-default';
    title = t('printers.amsBackup.titleOn');
  } else if (state === false) {
    className += known
      ? 'bg-bambu-dark text-bambu-gray hover:text-white hover:bg-bambu-dark/80 cursor-pointer'
      : 'bg-bambu-dark text-bambu-gray cursor-default';
    title = t('printers.amsBackup.titleOff');
  } else {
    className += 'bg-bambu-dark text-bambu-gray/50 cursor-default';
    title = t('printers.amsBackup.titleUnknown');
  }

  return (
    <button
      type="button"
      disabled={!known}
      onClick={() => known && onClick()}
      className={className}
      title={title}
      aria-label={title}
    >
      {known ? <Repeat className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <span>?</span>}
    </button>
  );
}

// Hide/show the external spool in the filament row (#1782). Sized and shaped
// like AmsBackupBadge so the two sit together in the section header, but
// pinned to the right-hand end of the rule: this is a view preference for the
// row, not a property of the printer.
interface ExternalSpoolToggleProps {
  hidden: boolean;
  onClick: () => void;
}

function ExternalSpoolToggle({ hidden, onClick }: ExternalSpoolToggleProps) {
  const { t } = useTranslation();
  const title = hidden ? t('printers.externalSpool.show') : t('printers.externalSpool.hide');

  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={hidden}
      className={`flex items-center justify-center w-[18px] h-[18px] rounded transition-colors cursor-pointer ${
        hidden
          ? 'bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30'
          : 'bg-bambu-dark text-bambu-gray hover:text-white hover:bg-bambu-dark/80'
      }`}
      title={title}
      aria-label={title}
    >
      {hidden ? <EyeOff className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <Eye className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />}
    </button>
  );
}

// Humidity indicator with water drop that fills based on level (Bambu Lab style)
// Reference: https://github.com/theicedmango/bambu-humidity
interface HumidityIndicatorProps {
  humidity: number | string;
  goodThreshold?: number;  // <= this is green
  fairThreshold?: number;  // <= this is orange, > is red
  onClick?: () => void;
  compact?: boolean;  // Smaller version for grid layout
}

function HumidityIndicator({ humidity, goodThreshold = 40, fairThreshold = 60, onClick, compact }: HumidityIndicatorProps) {
  const { t } = useTranslation();
  const humidityValue = typeof humidity === 'string' ? parseInt(humidity, 10) : humidity;
  const good = typeof goodThreshold === 'number' ? goodThreshold : 40;
  const fair = typeof fairThreshold === 'number' ? fairThreshold : 60;

  // Status thresholds (configurable via settings)
  // Good: ≤goodThreshold (green #22a352), Fair: ≤fairThreshold (gold #d4a017), Bad: >fairThreshold (red #c62828)
  let textColor: string;
  let statusText: string;

  if (isNaN(humidityValue)) {
    textColor = '#C3C2C1';
    statusText = t('printers.status.unknown');
  } else if (humidityValue <= good) {
    textColor = '#22a352'; // Green - Good
    statusText = t('printers.indicator.good');
  } else if (humidityValue <= fair) {
    textColor = '#d4a017'; // Gold - Fair
    statusText = t('printers.indicator.fair');
  } else {
    textColor = '#c62828'; // Red - Bad
    statusText = t('printers.indicator.bad');
  }

  // Fill level based on status: Good=Empty (dry), Fair=Half, Bad=Full (wet)
  let DropComponent: React.FC<{ className?: string }>;
  if (isNaN(humidityValue)) {
    DropComponent = WaterDropEmpty;
  } else if (humidityValue <= good) {
    DropComponent = WaterDropEmpty; // Good - empty drop (dry)
  } else if (humidityValue <= fair) {
    DropComponent = WaterDropHalf; // Fair - half filled
  } else {
    DropComponent = WaterDropFull; // Bad - full (too humid)
  }

  return (
    <button
      type="button"
      onClick={onClick}
      className={`flex items-center gap-1 ${onClick ? 'cursor-pointer hover:opacity-80 transition-opacity' : ''}`}
      title={onClick
        ? t('printers.indicator.humidityTitleClickable', { value: humidityValue, status: statusText })
        : t('printers.indicator.humidityTitle', { value: humidityValue, status: statusText })}
    >
      <DropComponent className={compact ? "w-2.5 h-3" : "w-3 h-4"} />
      <span className={`font-medium tabular-nums ${compact ? 'text-[length:var(--pc-t10,10px)]' : 'text-xs'}`} style={{ color: textColor }}>{humidityValue}%</span>
    </button>
  );
}

// Temperature indicator with dynamic icon and coloring
interface TemperatureIndicatorProps {
  temp: number;
  goodThreshold?: number;  // <= this is blue
  fairThreshold?: number;  // <= this is orange, > is red
  onClick?: () => void;
  compact?: boolean;  // Smaller version for grid layout
}

function TemperatureIndicator({ temp, goodThreshold = 28, fairThreshold = 35, onClick, compact }: TemperatureIndicatorProps) {
  const { t } = useTranslation();
  // Ensure thresholds are numbers
  const good = typeof goodThreshold === 'number' ? goodThreshold : 28;
  const fair = typeof fairThreshold === 'number' ? fairThreshold : 35;

  let textColor: string;
  let statusText: string;
  let ThermoComponent: React.FC<{ className?: string }>;

  if (temp <= good) {
    textColor = '#22a352'; // Green - good (same as humidity)
    statusText = t('printers.indicator.good');
    ThermoComponent = ThermometerEmpty;
  } else if (temp <= fair) {
    textColor = '#d4a017'; // Gold - fair (same as humidity)
    statusText = t('printers.indicator.fair');
    ThermoComponent = ThermometerHalf;
  } else {
    textColor = '#c62828'; // Red - bad (same as humidity)
    statusText = t('printers.indicator.bad');
    ThermoComponent = ThermometerFull;
  }

  return (
    <button
      type="button"
      onClick={onClick}
      className={`flex items-center gap-1 ${onClick ? 'cursor-pointer hover:opacity-80 transition-opacity' : ''}`}
      title={onClick
        ? t('printers.indicator.temperatureTitleClickable', { value: temp, status: statusText })
        : t('printers.indicator.temperatureTitle', { value: temp, status: statusText })}
    >
      <ThermoComponent className={compact ? "w-2.5 h-3" : "w-3 h-4"} />
      <span className={`tabular-nums text-right whitespace-nowrap ${compact ? 'text-[length:var(--pc-t10,10px)] min-w-8' : 'min-w-12'}`} style={{ color: textColor }}>{temp}°C</span>
    </button>
  );
}



// How long to wait for an AMS to report a live drying cycle after the printer
// acked the start command (#2533). Firmware moves to DryStatus 1 (Checking)
// within a couple of seconds; 30s covers the slowest observed push cadence
// without leaving the user waiting on a verdict.
const DRY_START_CONFIRM_MS = 30_000;


export function CoverImage({
  url,
  printName,
  className = 'w-20 h-20',
  radiusClass = 'rounded-lg',
}: {
  url: string | null;
  printName?: string;
  className?: string;
  radiusClass?: string;
}) {
  const { t } = useTranslation();
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState(false);
  const [showOverlay, setShowOverlay] = useState(false);
  const imgRef = useRef<HTMLImageElement>(null);

  // Cache-bust the image URL when the print name changes so the browser
  // fetches the new cover instead of serving the stale cached image.
  const cacheBustedUrl = useMemo(() => {
    if (!url) return null;
    const sep = url.includes('?') ? '&' : '?';
    return withMediaToken(`${url}${sep}v=${encodeURIComponent(printName || Date.now().toString())}`);
  }, [url, printName]);

  // Re-evaluate load state when the image URL changes, and ask the element
  // whether it is already showing something rather than assuming it is not.
  //
  // `onLoad` used to be the only thing that could set `loaded`, and this
  // effect reset it to false unconditionally. That is right when the URL
  // really changes, but it also runs on mount — and the two are not the same
  // situation (#2826). The URL is cache-busted on the print *name*, which is
  // constant for the duration of a print, so navigating away from the
  // printers page and back re-mounts with a byte-identical src that the
  // browser serves from its in-memory cache. The `load` event for a cache hit
  // and React's passive-effect flush are both plain tasks with no ordering
  // between them, so when `load` won, this effect ran afterwards and undid
  // it: `loaded` stayed false, the img stayed `hidden`, and the placeholder
  // sat there until a full reload. Nothing recovered it, because the URL
  // never changes again during the print and so this effect never re-runs.
  //
  // Being a race, it reproduced every time for #2826's reporter and not at
  // all here, which is also why the network panel showed no request: there
  // was no request to show.
  //
  // Asking `complete && naturalWidth > 0` settles it without needing to know
  // which of the two ran first. It is also correct for the case the reporter
  // proposed (a `load` that fires before React's handler is live), so the
  // fix stands whichever mechanism is really at work.
  useEffect(() => {
    setError(false);
    const el = imgRef.current;
    setLoaded(Boolean(el?.complete && el.naturalWidth > 0));
  }, [cacheBustedUrl]);

  return (
    <>
      <div
        className={`${className} flex-shrink-0 ${radiusClass} overflow-hidden bg-bambu-dark-tertiary flex items-center justify-center ${cacheBustedUrl && loaded ? 'cursor-pointer' : ''}`}
        onClick={() => cacheBustedUrl && loaded && setShowOverlay(true)}
      >
        {cacheBustedUrl && !error ? (
          <>
            <img
              ref={imgRef}
              src={cacheBustedUrl}
              alt={t('printers.printPreview')}
              className={`w-full h-full object-cover ${loaded ? 'block' : 'hidden'}`}
              onLoad={() => setLoaded(true)}
              onError={() => setError(true)}
            />
            {!loaded && <Box className="w-8 h-8 text-bambu-gray" />}
          </>
        ) : (
          <Box className="w-8 h-8 text-bambu-gray" />
        )}
      </div>

      {/* Cover Image Overlay */}
      {showOverlay && cacheBustedUrl && (
        <div
          className="fixed inset-0 bg-black/80 flex items-center justify-center z-50 p-8"
          onClick={() => setShowOverlay(false)}
        >
          <div className="relative max-w-2xl max-h-full">
            <img
              src={cacheBustedUrl}
              alt={t('printers.printPreview')}
              className="max-w-full max-h-[80vh] rounded-lg shadow-2xl"
            />
            {printName && (
              <p className="text-white text-center mt-4 text-lg">{printName}</p>
            )}
          </div>
        </div>
      )}
    </>
  );
}

interface PrinterMaintenanceInfo {
  due_count: number;
  warning_count: number;
  total_print_hours: number;
}

// Status summary bar component - uses queryClient to read cached statuses
function StatusSummaryBar({ printers }: { printers: Printer[] | undefined }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  // Subscribe to query cache changes to re-render when status updates
  // Throttled to prevent rapid re-renders from causing tab crashes
  const [cacheTick, setCacheTick] = useState(0);
  useEffect(() => {
    let pending = false;
    const unsubscribe = queryClient.getQueryCache().subscribe(() => {
      if (!pending) {
        pending = true;
        requestAnimationFrame(() => {
          setCacheTick(t => t + 1);
          pending = false;
        });
      }
    });
    return () => unsubscribe();
  }, [queryClient]);

  const { counts, nextFinish } = useMemo(() => {
    let printing = 0;
    let paused = 0;
    let finished = 0;
    let idle = 0;
    let offline = 0;
    let loading = 0;
    let error = 0;
    let nextPrinterName: string | null = null;
    let nextRemainingMin: number | null = null;
    let nextProgress: number = 0;

    printers?.forEach((printer) => {
      const status = queryClient.getQueryData<{ connected: boolean; state: string | null; remaining_time: number | null; progress: number | null; hms_errors?: HMSError[] }>(['printerStatus', printer.id]);
      if (status === undefined) {
        // Status not yet loaded - don't count as offline yet
        loading++;
      } else if (!status.connected) {
        offline++;
      } else {
        // Count printers with active HMS errors as problems
        const knownHmsCount =
          status.hms_errors ? filterKnownHMSErrors(status.hms_errors).length : 0;
        if (knownHmsCount > 0) {
          error++;
        }
        switch (status.state) {
          case 'RUNNING':
            printing++;
            if (status.remaining_time != null && status.remaining_time > 0) {
              if (nextRemainingMin === null || status.remaining_time < nextRemainingMin) {
                nextRemainingMin = status.remaining_time;
                nextPrinterName = printer.name;
                nextProgress = status.progress || 0;
              }
            }
            break;
          case 'PAUSE':
            paused++;
            break;
          case 'FINISH':
            finished++;
            break;
          case 'FAILED':
            // FAILED is the printer's terminal gcode_state after a print stops —
            // including user cancellations, where there's no actual fault. Only
            // count it as a "problem" when an HMS error is also active; otherwise
            // it's just a print that ended unsuccessfully and the plate needs
            // clearing (same as FINISH from the operator's perspective).
            if (knownHmsCount > 0) {
              // Already counted above
            } else {
              finished++;
            }
            break;
          default:
            idle++;
            break;
        }
      }
    });

    return {
      counts: { printing, paused, finished, idle, offline, loading, error, total: (printers?.length || 0) },
      nextFinish: nextPrinterName && nextRemainingMin ? { name: nextPrinterName, remainingMin: nextRemainingMin, progress: nextProgress } : null,
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [printers, queryClient, cacheTick]);

  if (!printers?.length) return null;

  const badges: { count: number; dot: string; label: string }[] = [
    { count: counts.printing, dot: 'bg-bambu-green animate-pulse', label: t('printers.status.printing').toLowerCase() },
    { count: counts.paused, dot: 'bg-status-warning', label: t('printers.status.paused', 'paused').toLowerCase() },
    { count: counts.finished, dot: 'bg-blue-400', label: t('printers.status.finished', 'finished').toLowerCase() },
    { count: counts.idle, dot: counts.idle > 0 ? 'bg-bambu-green' : 'bg-gray-500', label: t('printers.status.available').toLowerCase() },
    { count: counts.error, dot: 'bg-status-error', label: t('printers.status.problem').toLowerCase() },
    { count: counts.offline, dot: 'bg-gray-400', label: t('printers.status.offline').toLowerCase() },
  ];

  return (
    <div className="mt-1 flex flex-wrap items-center gap-4 gap-y-2 text-bambu-gray">
      {badges.map(({ count, dot, label }) => count > 0 && (
        <div key={label} className="flex items-center gap-1.5">
          <div className={`w-2 h-2 rounded-full ${dot}`} />
          <span className="text-bambu-gray">
            <span className="text-white font-medium">{count}</span> {label}
          </span>
        </div>
      ))}
      {nextFinish && (
        <>
          <div className="w-px h-4 bg-bambu-dark-tertiary" />
          <div className="flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-2">
            <div className="flex items-center gap-2">
              <span className="text-bambu-green font-medium">{t('printers.nextAvailable')}:</span>
              <span className="text-white font-medium">{nextFinish.name}</span>
            </div>
            <div className="flex items-center gap-2 w-full sm:w-auto">
              <div className="w-16 flex-1 min-w-0 sm:flex-none bg-bambu-dark-tertiary rounded-full h-1.5">
                <div
                  className="bg-bambu-green h-1.5 rounded-full transition-all"
                  style={{ width: `${nextFinish.progress}%` }}
                />
              </div>
              <span className="shrink-0 whitespace-nowrap text-white font-medium">{Math.round(nextFinish.progress)}%</span>
              <span className="shrink-0 whitespace-nowrap text-bambu-gray">({formatDuration(nextFinish.remainingMin * 60)})</span>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

type SortOption = 'name' | 'status' | 'model' | 'location' | 'eta';
type ViewMode = 'expanded' | 'compact';

type ToolbarDropdownOption<T extends string> = {
  value: T;
  label: string;
};

function ToolbarDropdown<T extends string>({
  value,
  options,
  onChange,
  fullWidth = false,
  compact = false,
  id,
}: {
  value: T;
  options: ToolbarDropdownOption<T>[];
  onChange: (value: T) => void;
  fullWidth?: boolean;
  /**
   * The drying popover's value cell: the number fields' height and text, the
   * value flush right with the chevron in the slot their unit takes.
   */
  compact?: boolean;
  /** For a <label htmlFor> naming the button. */
  id?: string;
}) {
  const [isOpen, setIsOpen] = useState(false);
  const selectedOption = options.find(option => option.value === value) ?? options[0];

  return (
    <div className={`relative ${fullWidth ? 'w-full min-w-0' : ''}`}>
      <button
        id={id}
        type="button"
        onClick={() => setIsOpen(open => !open)}
        aria-expanded={isOpen}
        className={`${compact ? `${DRYING_CONTROL_HEIGHT} pl-1.5 pr-0 rounded text-[length:var(--pc-t11,11px)] gap-0 focus-visible:ring-2 focus-visible:ring-bambu-green/60` : 'h-8 px-2 rounded-lg text-sm gap-2'} border bg-bambu-dark border-bambu-dark-tertiary text-white font-medium transition-colors hover:bg-bambu-dark-tertiary focus:outline-none focus:border-bambu-green flex items-center justify-between ${fullWidth ? 'w-full' : 'min-w-28'}`}
      >
        <span className={`truncate ${compact ? 'flex-1 text-right' : ''}`}>{selectedOption?.label}</span>
        {compact ? (
          <span className="w-6 shrink-0 flex justify-center">
            <ChevronDown className={`w-3 h-3 text-bambu-gray-light transition-transform ${isOpen ? 'rotate-180' : ''}`} />
          </span>
        ) : (
          <ChevronDown className={`w-4 h-4 text-bambu-gray transition-transform ${isOpen ? 'rotate-180' : ''}`} />
        )}
      </button>

      {isOpen && (
        <>
          <div className="fixed inset-0 z-10" onClick={() => setIsOpen(false)} />
          <div className="absolute left-0 top-full z-20 mt-1 min-w-full rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary py-1 shadow-xl">
            {options.map(option => (
              <button
                key={option.value}
                type="button"
                onClick={() => {
                  onChange(option.value);
                  setIsOpen(false);
                }}
                className={`w-full px-3 py-2 text-left text-sm transition-colors hover:bg-bambu-dark-tertiary ${
                  option.value === value ? 'text-bambu-green' : 'text-white'
                }`}
              >
                {option.label}
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

function ToolbarMenu({
  label,
  icon,
  children,
}: {
  label: string;
  icon: React.ReactNode;
  children: React.ReactNode;
}) {
  const [isOpen, setIsOpen] = useState(false);

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setIsOpen(open => !open)}
        className="h-8 w-8 rounded-lg border bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary transition-colors flex items-center justify-center"
        aria-label={label}
        title={label}
      >
        {icon}
      </button>

      {isOpen && (
        <>
          <div className="fixed inset-0 z-10" onClick={() => setIsOpen(false)} />
          <div className="absolute right-0 top-full z-20 mt-1 min-w-40 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary p-2 shadow-xl">
            {children}
          </div>
        </>
      )}
    </div>
  );
}

function IndicatorControlPopover({
  title,
  options = [],
  unit,
  customMin,
  customMax,
  customStep = 1,
  widthClass = 'w-[240px]',
  popoverWidth = 240,
  popoverHeight = 280,
  isPending,
  onClose,
  onSubmit,
  children,
}: {
  title: string;
  options?: Array<{ label: string; value: number }>;
  unit?: string;
  customMin?: number;
  customMax?: number;
  customStep?: number;
  widthClass?: string;
  popoverWidth?: number;
  popoverHeight?: number;
  isPending?: boolean;
  onClose: () => void;
  onSubmit?: (value: number) => void;
  children?: React.ReactNode;
}) {
  const { t } = useTranslation();
  const anchorRef = useRef<HTMLSpanElement>(null);
  const [coords, setCoords] = useState<{ top: number; left: number } | null>(null);
  const [customValue, setCustomValue] = useState('');

  // Anchor to the trigger (the popover's DOM parent before portaling) so we
  // can position via fixed coords. Portaling to document.body escapes
  // ancestor stacking contexts — sibling PrinterCard wrappers create their
  // own contexts and would otherwise cover the popover even at z-[60].
  useLayoutEffect(() => {
    const trigger = anchorRef.current?.parentElement;
    if (!trigger) return;
    const measure = () => {
      const rect = trigger.getBoundingClientRect();
      setCoords(computePopoverPosition({
        triggerRect: rect,
        popoverWidth,
        estimatedHeight: popoverHeight,
        horizontalAlign: 'center',
      }));
    };
    measure();
    window.addEventListener('resize', measure);
    window.addEventListener('scroll', measure, true);
    return () => {
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, true);
    };
  }, [popoverWidth, popoverHeight]);

  const showCustomInput = unit !== undefined;
  const submitCustom = () => {
    const value = Number(customValue);
    if (!Number.isFinite(value)) return;
    const bounded = Math.min(customMax ?? value, Math.max(customMin ?? value, value));
    onSubmit?.(Math.round(bounded));
  };

  return (
    <>
      <span ref={anchorRef} className="hidden" aria-hidden="true" />
      {createPortal(
        <>
          <div className="fixed inset-0 z-[1000]" onClick={onClose} />
          <div
            className={`fixed z-[1001] flex ${widthClass} flex-col overflow-hidden rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary shadow-2xl`}
            style={{
              top: coords?.top ?? -9999,
              left: coords?.left ?? -9999,
              visibility: coords ? 'visible' : 'hidden',
            }}
            onClick={e => e.stopPropagation()}
          >
        <div className="shrink-0 px-3 py-2.5 text-center text-sm font-medium text-white">{title}</div>
        <div className="shrink-0 h-px bg-bambu-dark-tertiary" />
        {options.length > 0 && (
          <div className="px-3 py-2.5">
            <div className="grid grid-cols-2 gap-1.5">
              {options.map(option => (
                <button
                  key={`${option.label}-${option.value}`}
                  type="button"
                  disabled={isPending}
                  onClick={() => onSubmit?.(option.value)}
                  className="h-8 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 text-xs font-medium text-white transition-colors hover:bg-bambu-dark-tertiary disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {option.label}
                </button>
              ))}
            </div>
          </div>
        )}
        {children}
        {showCustomInput && (
          <>
            <div className="shrink-0 h-px bg-bambu-dark-tertiary" />
            <form
              className="flex gap-1.5 px-3 pt-2.5 pb-3"
              onSubmit={(e) => {
                e.preventDefault();
                submitCustom();
              }}
            >
              <input
                type="number"
                min={customMin}
                max={customMax}
                step={customStep}
                value={customValue}
                onChange={e => setCustomValue(e.target.value)}
                placeholder={t('printers.indicator.customPlaceholder')}
                className="h-8 min-w-0 flex-1 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 text-xs text-white placeholder:text-bambu-gray/60 focus:border-bambu-green focus:outline-none"
              />
              <button
                type="submit"
                disabled={isPending || customValue.trim() === ''}
                className="h-8 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 text-xs font-medium text-white transition-colors hover:bg-bambu-dark-tertiary disabled:cursor-not-allowed disabled:opacity-50"
              >
                {t('printers.indicator.set')}
              </button>
            </form>
          </>
        )}
          </div>
        </>,
        document.body
      )}
    </>
  );
}

/**
 * BIQU Panda Breath bound to the printer (#1466): its chamber reading, and a
 * popover to switch it, pick its mode and set its target. It works without
 * the printer, so only the control right and the device being online gate it.
 */
function PandaBreathTile({
  panda,
  canControl,
  open,
  onOpenChange,
  isPending,
  onCommand,
}: {
  panda: PandaBreathState;
  canControl: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  isPending: boolean;
  onCommand: (command: PandaBreathCommand) => void;
}) {
  const { t } = useTranslation();
  const usable = canControl && panda.online !== false;
  const modeLabels: Record<PandaBreathMode, string> = {
    'auto mode': t('printers.pandaBreath.modeAuto'),
    'power on': t('printers.pandaBreath.modeOn'),
    'filament drying': t('printers.pandaBreath.modeDrying'),
  };
  const modeLabel = panda.mode && panda.mode in modeLabels ? modeLabels[panda.mode as PandaBreathMode] : panda.mode;
  const title = panda.online === false
    ? t('printers.pandaBreath.offline')
    : !canControl
      ? t('printers.permission.noControl')
      : [modeLabel, panda.drying_running && panda.drying_remaining_min != null
        ? t('printers.pandaBreath.dryingLeft', { minutes: Math.round(panda.drying_remaining_min) })
        : null].filter(Boolean).join(' · ') || undefined;
  return (
    <div
      className={usable
        ? 'relative text-center px-2 py-1.5 bg-bambu-dark rounded-lg flex-1 flex flex-col justify-center items-center transition-colors cursor-pointer hover:bg-bambu-dark-tertiary'
        : 'relative text-center px-2 py-1.5 bg-bambu-dark rounded-lg flex-1 flex flex-col justify-center items-center opacity-80'}
      title={title}
      onClick={() => usable && onOpenChange(!open)}
      data-testid="panda-breath-tile"
    >
      <HeaterThermometer className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] mb-0.5" color="text-green-400" isHeating={panda.work_on === true} />
      <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">Panda Breath</p>
      <p className="text-[length:var(--pc-t11,11px)] text-white">
        {panda.online === false
          ? t('printers.pandaBreath.offline')
          : <>
              {panda.chamber_temp != null ? `${Math.round(panda.chamber_temp)}°C` : '—'}
              {panda.work_on && panda.target_temp != null ? ` / ${Math.round(panda.target_temp)}°` : ''}
            </>}
      </p>
      {usable && open && (
        <IndicatorControlPopover
          title="Panda Breath"
          unit="°C"
          customMin={0}
          customMax={PANDA_BREATH_MAX_TARGET_C}
          popoverHeight={260}
          isPending={isPending}
          onClose={() => onOpenChange(false)}
          onSubmit={(target) => onCommand({ target_temp: target })}
        >
          <div className="px-3 py-2.5 space-y-1.5">
            <button
              type="button"
              disabled={isPending}
              onClick={() => onCommand({ work_on: !panda.work_on })}
              className="h-8 w-full rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 text-xs font-medium text-white transition-colors hover:bg-bambu-dark-tertiary disabled:cursor-not-allowed disabled:opacity-50"
            >
              {panda.work_on ? t('printers.pandaBreath.turnOff') : t('printers.pandaBreath.turnOn')}
            </button>
            <div className="grid grid-cols-3 gap-1.5">
              {(Object.keys(modeLabels) as PandaBreathMode[]).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  disabled={isPending}
                  aria-pressed={panda.mode === mode}
                  onClick={() => onCommand({ mode })}
                  className={`h-8 rounded-lg border px-1 text-[11px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                    panda.mode === mode
                      ? 'border-bambu-green bg-bambu-green/20 text-white'
                      : 'border-bambu-dark-tertiary bg-bambu-dark text-white hover:bg-bambu-dark-tertiary'
                  }`}
                >
                  {modeLabels[mode]}
                </button>
              ))}
            </div>
            <p className="pt-1 text-[11px] text-bambu-gray">{t('printers.pandaBreath.targetHint')}</p>
          </div>
        </IndicatorControlPopover>
      )}
    </div>
  );
}

const NOZZLE_TEMPERATURE_OPTIONS = buildPresetOptions(NOZZLE_TEMP_DEFAULTS, 'C');

function NozzleTemperatureControlBox({
  label,
  current,
  target,
  isActive,
  isPending,
  onSubmit,
  options = NOZZLE_TEMPERATURE_OPTIONS,
}: {
  label: string;
  current?: number;
  target?: number;
  isActive: boolean;
  isPending?: boolean;
  onSubmit: (value: number) => void;
  options?: Array<{ label: string; value: number }>;
}) {
  const { t } = useTranslation();
  const [customValue, setCustomValue] = useState('');

  const submitCustom = () => {
    const value = Number(customValue);
    if (!Number.isFinite(value)) return;
    onSubmit(Math.min(320, Math.max(0, Math.round(value))));
  };

  return (
    <div className={`rounded-lg border p-2 ${isActive ? 'border-amber-500/60 dark:border-amber-400/60 bg-amber-50 dark:bg-amber-400/10' : 'border-bambu-dark-tertiary bg-bambu-dark'}`}>
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <span className={`text-xs font-medium ${isActive ? 'text-amber-700 dark:text-amber-300' : 'text-white'}`}>{label}</span>
        <span className="text-[10px] text-bambu-gray">
          {Math.round(current ?? 0)}°C
          {target !== undefined ? ` / ${Math.round(target)}°` : ''}
        </span>
      </div>
      <div className="grid grid-cols-2 gap-1">
        {options.map(option => (
          <button
            key={`${label}-${option.value}`}
            type="button"
            disabled={isPending}
            onClick={() => onSubmit(option.value)}
            className="h-7 rounded-md border border-bambu-dark-tertiary bg-bambu-dark-secondary px-1.5 text-[11px] font-medium text-white transition-colors hover:bg-bambu-dark-tertiary disabled:cursor-not-allowed disabled:opacity-50"
          >
            {option.label}
          </button>
        ))}
      </div>
      <form
        className="mt-1.5 flex gap-1"
        onSubmit={(e) => {
          e.preventDefault();
          submitCustom();
        }}
      >
        <input
          type="number"
          min={0}
          max={320}
          step={1}
          value={customValue}
          onChange={e => setCustomValue(e.target.value)}
          placeholder={t('printers.indicator.customPlaceholder')}
          className="h-7 min-w-0 flex-1 rounded-md border border-bambu-dark-tertiary bg-bambu-dark-secondary px-1.5 text-[11px] text-white placeholder:text-bambu-gray/60 focus:border-bambu-green focus:outline-none"
        />
        <button
          type="submit"
          disabled={isPending || customValue.trim() === ''}
          className="h-7 rounded-md border border-bambu-dark-tertiary bg-bambu-dark-secondary px-2 text-[11px] font-medium text-white transition-colors hover:bg-bambu-dark-tertiary disabled:cursor-not-allowed disabled:opacity-50"
        >
          {t('printers.indicator.set')}
        </button>
      </form>
    </div>
  );
}

const STATUS_GROUP_ORDER: string[] = ['error', 'printing', 'paused', 'finished', 'idle', 'offline'];

const STATUS_GROUP_META: Record<string, { labelKey: string; dot: string }> = {
  error:    { labelKey: 'printers.status.problem',   dot: 'bg-status-error' },
  printing: { labelKey: 'printers.status.printing',  dot: 'bg-bambu-green animate-pulse' },
  paused:   { labelKey: 'printers.status.paused',    dot: 'bg-status-warning' },
  finished: { labelKey: 'printers.status.finished',  dot: 'bg-blue-400' },
  idle:     { labelKey: 'printers.status.idle',       dot: 'bg-bambu-green' },
  offline:  { labelKey: 'printers.status.offline',   dot: 'bg-gray-400' },
};

/** Classify a printer into one of the UI status buckets. */
function classifyPrinterStatus(
  status: { connected: boolean; state: string | null; hms_errors?: HMSError[] } | undefined,
): PrinterState {
  if (!status?.connected) return 'offline';
  const hmsErrors = status.hms_errors ? filterKnownHMSErrors(status.hms_errors) : [];
  if (hmsErrors.length > 0) return 'error';
  switch (status.state) {
    case 'RUNNING': return 'printing';
    case 'PAUSE':   return 'paused';
    case 'FINISH':  return 'finished';
    // FAILED without an active HMS error is the printer's terminal state after
    // any unsuccessful end — including user-cancellations. Treat the same as
    // FINISH for grouping/badging purposes; only escalate to "error" when an
    // HMS code is actually attached (handled by the early-return above).
    case 'FAILED':  return 'finished';
    default:        return 'idle';
  }
}

/**
 * Get human-readable status display text for a printer.
 * Uses stg_cur_name for detailed calibration/preparation stages,
 * otherwise formats the gcode_state nicely.
 */
function getStatusDisplay(state: string | null | undefined, stg_cur_name: string | null | undefined, t: (key: string) => string): string {
  // If we have a specific stage name (calibration, heating, etc.), use it
  if (stg_cur_name) {
    return stg_cur_name;
  }

  // Format the gcode_state nicely
  switch (state) {
    case 'RUNNING':
      return t('printers.status.printing');
    case 'PAUSE':
      return t('printers.status.paused');
    case 'FINISH':
      return t('printers.status.finished');
    case 'FAILED':
      return t('printers.status.failed');
    case 'IDLE':
      return t('printers.status.idle');
    default:
      return state ? state.charAt(0) + state.slice(1).toLowerCase() : t('printers.status.idle');
  }
}

// Bambu models that ship with an enclosure chamber fan (firmware field
// `big_fan2_speed`). Open-frame models (A1 / A1 Mini / A2L / P1P) have no
// chamber fan — `big_fan2_speed` is meaningless / always 0 there, so the
// widget is hidden in fanItems instead of rendered greyed-out.
const MODELS_WITH_CHAMBER_FAN: ReadonlySet<string> = new Set([
  'X1C',
  'X1',
  'X1E',
  'X2D',
  'P1S',
  'P2S',
  'H2D',
  'H2D Pro',
  'H2C',
  'H2S',
  'H3C',
  'P3C',
]);

// The enclosure fan (big_fan2 / airduct part id 3) is the chamber EXHAUST fan
// on these models: its own control, the same in cooling and heating mode
// (unlike the aux fan, id 2, which a flap re-tasks between part cooling and
// chamber-filter recirculation). Bambu Studio names part 3 "Exhaust"
// (FAN_CHAMBER_0_IDX) unless a printer's file renames it, and only the X1
// Carbon, X1, X1E and P1S files rename it to "Chamber", so those keep that
// label. The H2 series and the H3C were missing here (#3521); the H3C's own
// "Chamber" fan is a different one, part 15. Studio's P3C file (N11) names
// part 3 "Exhaust" too (#3737).
const MODELS_WITH_EXHAUST_LABEL: ReadonlySet<string> = new Set([
  'P2S',
  'X2D',
  'H2D',
  'H2D Pro',
  'H2C',
  'H2S',
  'H3C',
  'P3C',
]);

// Where the exhaust fan is an add-on kit rather than built in, so its badge
// waits for the printer to report it (exhaust_fan_present). It is fitted from
// the factory on the X2D, which reports it all the same. Kept apart from the
// label set: the H2 series and the H3C have it built in and always show it.
const MODELS_WITH_EXHAUST_KIT: ReadonlySet<string> = new Set(['P2S', 'X2D']);

// Models whose aux fan (airduct part 2) is the LEFT one and part 10 the right
// (#3373). Bambu Studio names them per model: on the X2D (N6) "2" is Left(Aux)
// and "10" Right(Aux); on the P2S (N7) it is the other way round. Display
// names, like MODELS_WITH_EXHAUST_LABEL above.
const MODELS_WITH_LEFT_AUX_FIRST: ReadonlySet<string> = new Set(['X2D']);

// ─── AMS Name Hover Card ──────────────────────────────────────────────────────
// Wraps the AMS label (e.g. "AMS-A") and shows a popup with:
//  • User-defined friendly name (editable, protected by printers:update)
//  • AMS serial number
//  • AMS firmware version
export function AmsNameHoverCard({
  ams,
  printerId,
  label,
  amsLabels,
  canEdit,
  onSaved,
  children,
}: {
  ams: import('../api/client').AMSUnit;
  printerId: number;
  label: string;           // auto-generated label, e.g. "AMS-A"
  amsLabels?: Record<number, string>;
  canEdit: boolean;
  onSaved: () => void;
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  const [isVisible, setIsVisible] = useState(false);
  const [position, setPosition] = useState<'top' | 'bottom'>('top');
  const [editValue, setEditValue] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [isInputFocused, setIsInputFocused] = useState(false);
  const triggerRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (isVisible) {
      setEditValue(amsLabels?.[ams.id] ?? '');
      setSaveError(null);
      requestAnimationFrame(() => {
        if (triggerRef.current && cardRef.current) {
          const rect = triggerRef.current.getBoundingClientRect();
          const spaceAbove = rect.top - 56;
          const spaceBelow = window.innerHeight - rect.bottom;
          setPosition(spaceAbove < cardRef.current.offsetHeight + 12 && spaceBelow > spaceAbove ? 'bottom' : 'top');
        }
      });
    }
  }, [isVisible, amsLabels, ams.id]);

  const handleMouseEnter = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => setIsVisible(true), 80);
  };
  const handleMouseLeave = () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    if (!isInputFocused) {
      timeoutRef.current = setTimeout(() => setIsVisible(false), 200);
    }
  };
  useEffect(() => () => { if (timeoutRef.current) clearTimeout(timeoutRef.current); }, []);

  const handleSave = async () => {
    if (!canEdit) return;
    setIsSaving(true);
    setSaveError(null);
    try {
      const trimmed = editValue.trim();
      if (trimmed) {
        await api.saveAmsLabel(printerId, ams.id, trimmed, ams.serial_number);
      } else {
        await api.deleteAmsLabel(printerId, ams.id, ams.serial_number);
      }
      onSaved();
      setIsVisible(false);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : String(err));
    } finally {
      setIsSaving(false);
    }
  };

  const handleClear = async () => {
    if (!canEdit) return;
    setIsSaving(true);
    setSaveError(null);
    try {
      await api.deleteAmsLabel(printerId, ams.id, ams.serial_number);
      onSaved();
      setIsVisible(false);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : String(err));
    } finally {
      setIsSaving(false);
    }
  };

  return (
    <div
      ref={triggerRef}
      className="relative inline-block"
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
    >
      {children}

      {isVisible && (
        <div
          ref={cardRef}
          className={`
            absolute left-0 z-50
            ${position === 'top' ? 'bottom-full mb-2' : 'top-full mt-2'}
            animate-in fade-in-0 zoom-in-95 duration-150
          `}
          style={{ maxWidth: 'calc(100vw - 24px)' }}
          onMouseEnter={handleMouseEnter}
          onMouseLeave={handleMouseLeave}
        >
          <div className="w-52 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-xl overflow-hidden backdrop-blur-sm p-2.5 space-y-2">
            {/* AMS auto-label */}
            <div className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{label}</div>

            {/* Serial number */}
            <div className="flex items-center justify-between gap-2">
              <span className="text-[length:var(--pc-t10,10px)] tracking-wide text-bambu-gray font-medium shrink-0">
                {t('printers.amsPopup.serialNumber')}
              </span>
              <span className="text-[length:var(--pc-t10,10px)] text-white font-mono truncate">{ams.serial_number || '—'}</span>
            </div>

            {/* Firmware version */}
            <div className="flex items-center justify-between gap-2">
              <span className="text-[length:var(--pc-t10,10px)] tracking-wide text-bambu-gray font-medium shrink-0">
                {t('printers.amsPopup.firmwareVersion')}
              </span>
              <span className="text-[length:var(--pc-t10,10px)] text-white font-mono truncate">{ams.sw_ver || '—'}</span>
            </div>

            {/* Friendly name editor */}
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <span className="text-[length:var(--pc-t10,10px)] text-bambu-gray font-medium shrink-0">
                  {t('printers.amsPopup.friendlyName')}
                </span>
                <div className="flex-1 h-[2px] bg-bambu-dark-tertiary/50" />
              </div>
              <input
                type="text"
                value={editValue}
                onChange={(e) => canEdit && setEditValue(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && handleSave()}
                onFocus={() => setIsInputFocused(true)}
                onBlur={() => {
                  setIsInputFocused(false);
                  if (timeoutRef.current) clearTimeout(timeoutRef.current);
                    timeoutRef.current = setTimeout(() => setIsVisible(false), 200);
                }}
                placeholder={canEdit ? t('printers.amsPopup.friendlyNamePlaceholder') : (amsLabels?.[ams.id] || '—')}
                disabled={!canEdit}
                title={!canEdit ? t('printers.amsPopup.noEditPermission') : undefined}
                className="w-full bg-bambu-dark border border-bambu-dark-tertiary rounded px-2 py-1 text-xs text-white placeholder-bambu-gray/60 focus:outline-none focus:border-bambu-green disabled:opacity-50 disabled:cursor-not-allowed"
                maxLength={100}
              />
              {canEdit && (
                <div className="space-y-1">
                  {saveError && (
                    <p className="text-[length:var(--pc-t10,10px)] text-red-700 dark:text-red-400 break-words">{saveError}</p>
                  )}
                  <div className="flex gap-1 justify-end">
                    <button
                      onClick={handleSave}
                      disabled={isSaving}
                      className="px-2 py-0.5 text-[length:var(--pc-t10,10px)] bg-bambu-green text-white rounded hover:bg-bambu-green/80 disabled:opacity-50"
                    >
                      {t('printers.amsPopup.save')}
                    </button>
                    {amsLabels?.[ams.id] && (
                      <button
                        onClick={handleClear}
                        disabled={isSaving}
                        className="px-2 py-0.5 text-[length:var(--pc-t10,10px)] bg-bambu-dark-tertiary text-bambu-gray rounded hover:bg-bambu-dark-tertiary/70 disabled:opacity-50"
                      >
                        {t('printers.amsPopup.clear')}
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}


// AMS drying presets from BambuStudio filament profiles (idle mode temps)
// Format: { n3f temp, n3s temp, n3f hours, n3s hours }
const DRYING_PRESETS: Record<string, DryingPreset> = {
  'PLA':   { n3f: 45, n3s: 45, n3f_hours: 12, n3s_hours: 12 },
  'PETG':  { n3f: 65, n3s: 65, n3f_hours: 12, n3s_hours: 12 },
  'TPU':   { n3f: 65, n3s: 75, n3f_hours: 12, n3s_hours: 18 },
  'ABS':   { n3f: 65, n3s: 80, n3f_hours: 12, n3s_hours: 8 },
  'ASA':   { n3f: 65, n3s: 80, n3f_hours: 12, n3s_hours: 8 },
  'PA':    { n3f: 65, n3s: 85, n3f_hours: 12, n3s_hours: 12 },
  'PC':    { n3f: 65, n3s: 80, n3f_hours: 12, n3s_hours: 8 },
  'PVA':   { n3f: 65, n3s: 85, n3f_hours: 12, n3s_hours: 18 },
};

// How much the printer card's body type and icons grow at each card size
// (#1848). S is the dense fleet view and M is the default, so both stay at
// 1.0 and an existing install looks identical until the user picks L or XL --
// the same control the request asked to have this follow.
const CARD_BODY_SCALE: Record<number, number> = { 1: 1, 2: 1, 3: 1.2, 4: 1.4 };

// The scaled sizes, handed to the card subtree as custom properties. Every
// converted class names its old fixed value as the fallback, so anything that
// renders outside a card root -- the portalled temperature popover -- keeps
// exactly the size it has today.
function buildCardScaleStyle(cardSize: number): React.CSSProperties {
  const scale = CARD_BODY_SCALE[cardSize] ?? 1;
  // Rounded to a tenth so the values stay readable in devtools.
  const px = (base: number) => `${Math.round(base * scale * 10) / 10}px`;
  return {
    '--pc-t8': px(8),
    '--pc-t9': px(9),
    '--pc-t10': px(10),
    '--pc-t11': px(11),
    '--pc-i2': px(8),
    '--pc-i25': px(10),
    '--pc-i3': px(12),
    '--pc-i35': px(14),
    '--pc-i4': px(16),
    '--pc-i5': px(20),
    '--pc-i7': px(28),
  } as React.CSSProperties;
}

function ScheduledDryingBanner({ printerId, dryingActive, timeFormat }: { printerId: number; dryingActive: boolean; timeFormat: 'system' | '12h' | '24h' }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  // One fleet-wide query shared by every card, not one per card: the list is
  // nearly always empty and a 20-printer fleet would otherwise make 20
  // requests every 30s. React Query dedupes on the key.
  const { data: scheduled = [] } = useQuery({
    queryKey: SCHEDULED_DRYINGS_KEY,
    queryFn: () => api.listScheduledDryings(),
    refetchInterval: 30_000,
  });
  // The live AMS status reports a starting cycle well before the next poll;
  // refetch so a just-dispatched schedule doesn't linger as pending.
  useEffect(() => {
    if (dryingActive) {
      queryClient.invalidateQueries({ queryKey: SCHEDULED_DRYINGS_KEY });
    }
  }, [dryingActive, queryClient]);
  const cancelMutation = useMutation({
    mutationFn: (id: number) => api.cancelScheduledDrying(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: SCHEDULED_DRYINGS_KEY }),
    onError: (error: Error) => showToast(error.message || t('printers.drying.scheduleFailed'), 'error'),
  });
  // Failed rows are shown too: dispatch is the only place a run can fail (too
  // old firmware on a printer that was offline at schedule time), and without
  // this the run just vanishes with only the backend log saying why.
  const rows = scheduled.filter(s => s.printer_id === printerId && (s.status === 'pending' || s.status === 'failed'));
  if (rows.length === 0) return null;
  return (
    <div className="mt-2 space-y-1">
      {rows.map(s => {
        const failed = s.status === 'failed';
        const reasonKey = waitingReasonKey(s.waiting_reason);
        const failedKey = failedReasonKey(s.error_code);
        return (
          <div
            key={s.id}
            data-testid={failed ? 'scheduled-drying-failed' : 'scheduled-drying-pending'}
            className={`flex items-center justify-between px-2 py-1 rounded-lg text-[length:var(--pc-t11,11px)] ${
              failed ? 'bg-red-500/10 border border-red-500/30' : 'bg-amber-500/10 border border-amber-500/30'
            }`}
          >
            <span className={failed ? 'text-red-700 dark:text-red-400' : 'text-amber-700 dark:text-amber-400'}>
              {failed ? (
                t('printers.drying.scheduleFailedReason', {
                  reason: failedKey ? t(failedKey) : s.error_message || t('printers.drying.scheduleFailedUnknown'),
                })
              ) : (
                <>
                  {s.start_after
                    ? t('printers.drying.scheduledFor', { time: formatDateTime(s.start_after, timeFormat) })
                    : t('printers.drying.scheduledAsap')}
                  {reasonKey && <span className="ml-1 opacity-80">{t(reasonKey)}</span>}
                </>
              )}
            </span>
            <button
              onClick={() => cancelMutation.mutate(s.id)}
              disabled={cancelMutation.isPending}
              title={failed ? t('printers.drying.dismissFailed') : t('printers.drying.cancelScheduled')}
              className="text-bambu-gray hover:text-red-400 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <X className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
            </button>
          </div>
        );
      })}
    </div>
  );
}

function PrinterCard({
  printer,
  hideIfDisconnected,
  maintenanceInfo,
  viewMode = 'expanded',
  cardSize = 2,
  amsThresholds,
  spoolmanEnabled = false,
  spoolmanModeOn = false,
  rfidActionsReady = false,
  linkedSpools,
  spoolmanUrl,
  onGetAssignment,
  onUnassignSpool,
  unassigningSpool = false,
  spoolmanSpools,
  spoolmanSlotAssignments,
  spoolmanLoading = false,
  onUnassignSpoolmanSpool,
  timeFormat = 'system',
  cameraViewMode = 'window',
  onOpenEmbeddedCamera,
  onSelectCameraViewMode,
  checkPrinterFirmware = true,
  dryingPresets = DRYING_PRESETS,
  requirePlateClear = false,
  selectionMode = false,
  isSelected = false,
  onToggleSelect,
  onOpenCompactCard,
  nozzleTempPresets = NOZZLE_TEMP_DEFAULTS,
  bedTempPresets = BED_TEMP_DEFAULTS,
  chamberTempPresets = CHAMBER_TEMP_DEFAULTS,
  fanSpeedPresets = FAN_SPEED_DEFAULTS,
  aiDetectionEnabled = false,
  aiDetection,
  aiLastError = null,
  aiLastErrorCode = null,
}: {
  printer: Printer;
  hideIfDisconnected?: boolean;
  maintenanceInfo?: PrinterMaintenanceInfo;
  viewMode?: ViewMode;
  cardSize?: number;
  amsThresholds?: {
    humidityGood: number;
    humidityFair: number;
    tempGood: number;
    tempFair: number;
  };
  spoolmanEnabled?: boolean;
  /** Spoolman mode is on, connected or not: the built-in slot rows don't apply (#3430). */
  spoolmanModeOn?: boolean;
  rfidActionsReady?: boolean;
  linkedSpools?: Record<string, LinkedSpoolInfo>;
  spoolmanUrl?: string | null;
  onGetAssignment?: (printerId: number, amsId: number, trayId: number) => SpoolAssignment | undefined;
  onUnassignSpool?: (printerId: number, amsId: number, trayId: number) => void;
  /** An unassign is running, until the assignments without it are loaded. */
  unassigningSpool?: boolean;
  spoolmanSpools?: InventorySpool[];
  spoolmanSlotAssignments?: SpoolmanSlotAssignmentRow[];
  spoolmanLoading?: boolean;
  onUnassignSpoolmanSpool?: (spoolmanSpoolId: number) => void;
  timeFormat?: 'system' | '12h' | '24h';
  cameraViewMode?: CameraViewMode;
  onOpenEmbeddedCamera?: (printerId: number, printerName: string) => void;
  onSelectCameraViewMode?: (mode: CameraViewMode) => void;
  checkPrinterFirmware?: boolean;
  dryingPresets?: Record<string, DryingPreset>;
  requirePlateClear?: boolean;
  selectionMode?: boolean;
  isSelected?: boolean;
  onToggleSelect?: (id: number) => void;
  onOpenCompactCard?: (id: number) => void;
  nozzleTempPresets?: readonly [number, number, number];
  bedTempPresets?: readonly [number, number, number];
  chamberTempPresets?: readonly [number, number, number];
  fanSpeedPresets?: readonly [number, number, number];
  aiDetectionEnabled?: boolean;
  aiDetection?: AiDetection;
  aiLastError?: string | null;
  aiLastErrorCode?: string | null;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const { hasPermission, hasAnyPermission, canModify, authEnabled, isAdmin } = useAuth();
  const [showMenu, setShowMenu] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteArchives, setDeleteArchives] = useState(true);
  const [showEditModal, setShowEditModal] = useState(false);
  const [showFileManager, setShowFileManager] = useState(false);
  const [showMQTTDebug, setShowMQTTDebug] = useState(false);
  const [showPowerOnConfirm, setShowPowerOnConfirm] = useState(false);
  // The rack AMS ("AMS 3H" / "AMS 3P") whose Unload all awaits confirmation, else null.
  const [unloadAllUnit, setUnloadAllUnit] = useState<string | null>(null);
  const [showPowerOffConfirm, setShowPowerOffConfirm] = useState(false);
  const [haToggleConfirm, setHaToggleConfirm] = useState<SmartPlug | null>(null);
  const [showHMSModal, setShowHMSModal] = useState(false);
  // #1546: AI failure detection modal — opens from the AI badge.
  const [showAiModal, setShowAiModal] = useState(false);
  // #1762: AMS Filament Backup status / control modal — opens from the badge.
  const [amsBackupModalOpen, setAmsBackupModalOpen] = useState(false);
  // External spool visibility (#1782) — browser-local, per printer. Read once
  // per card; the toggle that writes it is the only thing that changes it.
  const [externalSpoolHidden, setExternalSpoolHidden] = useState(() =>
    isExternalSpoolHidden(printer.id),
  );
  const toggleExternalSpool = useCallback(() => {
    setExternalSpoolHidden((prev) => {
      const next = !prev;
      persistExternalSpoolHidden(printer.id, next);
      return next;
    });
  }, [printer.id]);
  const [showStopConfirm, setShowStopConfirm] = useState(false);
  const [showPauseConfirm, setShowPauseConfirm] = useState(false);
  const [showSpeedMenu, setShowSpeedMenu] = useState<number | null>(null);
  const [showAirductMenu, setShowAirductMenu] = useState<number | null>(null);
  const [showAirPurifierMenu, setShowAirPurifierMenu] = useState<number | null>(null);
  const [showBedJogMenu, setShowBedJogMenu] = useState<number | null>(null);
  const [statusControlMenu, setStatusControlMenu] = useState<string | null>(null);
  const [bedJogStep, setBedJogStep] = useState<number>(10);
  const [showResumeConfirm, setShowResumeConfirm] = useState(false);
  const [showSkipObjectsModal, setShowSkipObjectsModal] = useState(false);
  const [showUploadForPrint, setShowUploadForPrint] = useState(false);
  const [showPrinterInfo, setShowPrinterInfo] = useState(false);
  const [showDiagnostic, setShowDiagnostic] = useState(false);
  const closePrinterInfo = useCallback(() => setShowPrinterInfo(false), []);
  const [printAfterUpload, setPrintAfterUpload] = useState<{ id: number; filename: string } | null>(null);
  // AMS drying popover state: which AMS unit has the popover open
  const [dryingPopoverAmsId, setDryingPopoverAmsId] = useState<number | null>(null);
  const [dryingPopoverModuleType, setDryingPopoverModuleType] = useState<string>('n3f');
  const [dryingFilament, setDryingFilament] = useState('PLA');
  const [dryingTemp, setDryingTemp] = useState(50);
  const [dryingDuration, setDryingDuration] = useState(4);
  const [dryingRotateTray, setDryingRotateTray] = useState(false);
  // Drying start mode (#2638): 'now' starts immediately; 'delay' and 'at_time'
  // go through scheduleDryingMutation.
  const [dryingStartMode, setDryingStartMode] = useState<DryingStartMode>('now');
  const [dryingDelayMinutes, setDryingDelayMinutes] = useState(120);
  const [dryingStartAt, setDryingStartAt] = useState('');
  const [dryingPopoverPos, setDryingPopoverPos] = useState<PopoverPosition | null>(null);
  const [dryingPopoverAnchor, setDryingPopoverAnchor] = useState<HTMLElement | null>(null);
  // 'start' sets up a cycle; 'status' shows the running one with Stop (#3892),
  // so a click on the flame button while drying no longer stops it outright.
  const [dryingPopoverView, setDryingPopoverView] = useState<'start' | 'status'>('start');
  // Bumped on every open, so the drying plan prefills the controls again even
  // when it comes back unchanged from the cache.
  const [dryingOpenSeq, setDryingOpenSeq] = useState(0);
  // Stop Drying in the status view takes a second click within a few seconds.
  const [dryingStopArmed, setDryingStopArmed] = useState(false);
  // "Restart with these settings" gave up waiting for the stopped cycle to be
  // over: said in the Change view, which stays open (#3892).
  const [dryingRestartError, setDryingRestartError] = useState<string | null>(null);
  useEffect(() => {
    if (!dryingStopArmed) return;
    const timer = setTimeout(() => setDryingStopArmed(false), DRYING_STOP_CONFIRM_MS);
    return () => clearTimeout(timer);
  }, [dryingStopArmed]);
  // The popover's box, for moving focus into it when it opens.
  const dryingPopoverRef = useRef<HTMLDivElement | null>(null);
  // Whether the popover was opened, or its view switched, from the keyboard:
  // then focus goes to its first field; from a pointer, to the popover itself,
  // as a text field always shows its focus ring.
  const dryingKeyboardFocusRef = useRef(false);
  // The controls the user changed in this open: a plan that arrives (or
  // changes) afterwards leaves those alone and fills in the rest.
  const dryingUserEditedRef = useRef(new Set<'temp' | 'hours' | 'filament'>());
  // What the open filled in, for a plan that has nothing to recommend.
  const dryingDefaultsRef = useRef<{ filament: string; temp: number; hours: number } | null>(null);
  const editDryingTemp = (temp: number) => {
    dryingUserEditedRef.current.add('temp');
    setDryingTemp(temp);
  };
  const editDryingDuration = (hours: number) => {
    dryingUserEditedRef.current.add('hours');
    setDryingDuration(hours);
  };
  // Reset every field the popover owns, including the start mode. Leaving the
  // mode alone let an "At time" timestamp from an earlier schedule persist into
  // the next open, by then in the past, and the POST rejected it.
  // The temperature, time and filament come from the drying plan once it
  // loads (#3892); the first spool's material preset below is only what shows
  // until then, and what stays if the plan cannot be fetched.
  // `dryer`: an AMS 3H dries only its dryer's two slots, so the preset follows
  // the spool in one of those, not slot 1.
  const openDryingPopover = useCallback((ams: AMSUnit, trigger: HTMLElement, dryer?: { slots: number[]; trays: AMSTray[] }, view: 'start' | 'status' = 'start', byKeyboard = false) => {
    dryingKeyboardFocusRef.current = byKeyboard;
    const firstTray = (dryer ? dryer.trays : ams.tray).find(t => t.tray_type);
    const filType = resolveDryingPresetKey(firstTray?.tray_type, dryingPresets);
    // Only reachable if a custom preset set dropped PLA itself.
    const preset = dryingPresets[filType] ?? DRYING_PRESETS['PLA'];
    // The H3C's AMS 3H (n10a) dries at 45-85 °C like the AMS-HT, so it takes the HT presets and range.
    const moduleType = (isAms3hUnit(ams) ? 'n3s' : ams.module_type) as 'n3f' | 'n3s';
    const defaults = {
      filament: filType,
      temp: preset[moduleType] || preset.n3f,
      hours: moduleType === 'n3s' ? preset.n3s_hours : preset.n3f_hours,
    };
    dryingDefaultsRef.current = defaults;
    setDryingFilament(defaults.filament);
    setDryingTemp(defaults.temp);
    setDryingDuration(defaults.hours);
    setDryingRotateTray(false);
    setDryingStartMode('now');
    setDryingDelayMinutes(120);
    setDryingStartAt('');
    setDryingPopoverModuleType(moduleType);
    setDryingPopoverView(view);
    setDryingStopArmed(false);
    setDryingRestartError(null);
    dryingUserEditedRef.current.clear();
    setDryingOpenSeq(seq => seq + 1);
    setDryingPopoverAmsId(ams.id);
    setDryingPopoverAnchor(trigger);
  }, [dryingPresets]);
  // Re-measure on resize/scroll so the popover and its arrow track the
  // flame button, like IndicatorControlPopover.
  useLayoutEffect(() => {
    if (dryingPopoverAmsId === null || !dryingPopoverAnchor) return;
    const measure = () => {
      setDryingPopoverPos(computePopoverPosition({
        triggerRect: dryingPopoverAnchor.getBoundingClientRect(),
        popoverWidth: DRYING_POPOVER_WIDTH,
        estimatedHeight: DRYING_POPOVER_ESTIMATED_HEIGHT,
        horizontalAlign: 'center',
      }));
    };
    measure();
    window.addEventListener('resize', measure);
    window.addEventListener('scroll', measure, true);
    return () => {
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, true);
    };
  }, [dryingPopoverAmsId, dryingPopoverAnchor]);
  const dryingAtTimeInputRef = useRef<HTMLInputElement | null>(null);
  // Whether the click hitting the backdrop is the one that dismissed the
  // native datetime picker (see the backdrop's onMouseDown).
  const dryingBackdropSkipCloseRef = useRef(false);
  // Which AMS we are waiting on to actually enter a drying cycle (#2533). Held as
  // an object rather than a bare id so restarting drying on the SAME unit produces
  // a new identity and rearms the timeout below.
  const [dryStartWatch, setDryStartWatch] = useState<{ amsId: number } | null>(null);
  const [isDraggingFile, setIsDraggingFile] = useState(false);
  const [isDropUploading, setIsDropUploading] = useState(false);
  const printerActionsMenuRef = useRef<HTMLDivElement>(null);
  // The "More" menu is drawn in a portal at `position: fixed` (#4025): opening
  // upward inside the card, it ran off the top of the page for a card in the
  // first row of a short window, and Edit could not be reached.
  const printerActionsPanelRef = useRef<HTMLDivElement>(null);
  const [actionsMenuPos, setActionsMenuPos] = useState<{ left: number; top: number; maxHeight?: number } | null>(null);
  // Viewport coordinates, because the camera mode menu is a `ContextMenu` at
  // `position: fixed`. The button sits in the card's footer, so a menu drawn
  // inside the card would have to open upward into the card body; anchored to
  // the viewport it escapes the card and the grid's scroll container both.
  const [cameraMenuAnchor, setCameraMenuAnchor] = useState<{ x: number; y: number } | null>(null);
  const dragCounterRef = useRef(0);
  const [amsHistoryModal, setAmsHistoryModal] = useState<{
    amsId: number;
    amsLabel: string;
    mode: 'humidity' | 'temperature';
  } | null>(null);
  const [heaterHistoryModal, setHeaterHistoryModal] = useState<{
    initialKind: HeaterSensorKind;
    availableKinds: HeaterSensorKind[];
  } | null>(null);
  const [assignSpoolModal, setAssignSpoolModal] = useState<{
    printerId: number;
    amsId: number;
    trayId: number;
    trayInfo: { type: string; color: string; location: string; material?: string; profile?: string; emptyKind?: 'physical' | 'reset' | null };
  } | null>(null);
  // Linking an RFID slot's tag to a spool, or moving it to the right one (#3658).
  const [linkTagTarget, setLinkTagTarget] = useState<LinkTagTarget | null>(null);
  // The slot card's tag actions for a slot the AMS read an RFID tag in, in
  // built-in inventory: link the tag when no spool is assigned (the
  // unknown-tag prompt was missed or dismissed), or move it when the assigned
  // spool got it from an automatic match.
  const rfidTagActions = (
    assignment: SpoolAssignment | undefined,
    tray: (RfidTag & { tray_type?: string | null; tray_color?: string | null }) | null | undefined,
    amsId: number,
    trayId: number,
    slotLabel: string,
  ): { onLinkExistingSpool?: () => void; onMoveTag?: () => void } => {
    if (!rfidActionsReady || !tray || !hasRfidTag(tray)) return {};
    const target: LinkTagTarget = {
      tag: tray,
      slot: { printerId: printer.id, amsId, trayId },
      location: `${printer.name} • ${slotLabel}`,
      material: tray.tray_type ?? null,
      colorHex: tray.tray_color ?? null,
    };
    if (!assignment) return { onLinkExistingSpool: () => setLinkTagTarget(target) };
    if (assignment.spool?.data_origin === 'rfid_linked') {
      return { onMoveTag: () => setLinkTagTarget({ ...target, holder: assignment.spool }) };
    }
    return {};
  };
  const [configureSlotModal, setConfigureSlotModal] = useState<{
    amsId: number;
    trayId: number;
    trayType?: string;
    trayColor?: string;
    traySubBrands?: string;
    trayInfoIdx?: string;
    extruderId?: number;
    caliIdx?: number | null;
    savedPresetId?: string;
    label?: string;
  } | null>(null);
  const [showFirmwareModal, setShowFirmwareModal] = useState(false);
  const [plateCheckResult, setPlateCheckResult] = useState<{
    is_empty: boolean;
    confidence: number;
    difference_percent: number;
    message: string;
    debug_image_url?: string;
    needs_calibration: boolean;
    failure_reason?: string | null;
    light_warning?: boolean;
    reference_count?: number;
    max_references?: number;
    roi?: { x: number; y: number; w: number; h: number };
    camera?: LiveviewCamera | null;
  } | null>(null);
  const [isCheckingPlate, setIsCheckingPlate] = useState(false);
  const [isCalibrating, setIsCalibrating] = useState(false);
  const [editingRoi, setEditingRoi] = useState<{ x: number; y: number; w: number; h: number } | null>(null);
  // The camera whose area is being edited: kept if the live view switches meanwhile (#3870).
  const [editingRoiCamera, setEditingRoiCamera] = useState<LiveviewCamera | null>(null);
  const [isSavingRoi, setIsSavingRoi] = useState(false);
  const [plateCheckLightWasOff, setPlateCheckLightWasOff] = useState(false);

  const { data: status, isError: statusFailed } = useQuery({
    queryKey: ['printerStatus', printer.id],
    queryFn: () => api.getPrinterStatus(printer.id),
    refetchInterval: 30000, // Fallback polling, WebSocket handles real-time
  });

  // Check for firmware updates (cached for 5 minutes, can be disabled in settings)
  const { data: firmwareInfo } = useQuery({
    queryKey: ['firmwareUpdate', printer.id],
    queryFn: () => firmwareApi.checkPrinterUpdate(printer.id),
    staleTime: 5 * 60 * 1000,
    refetchInterval: 5 * 60 * 1000,
    enabled: checkPrinterFirmware && hasPermission('firmware:read'),
  });

  // Collect unique tray_info_idx values for cloud filament info lookup
  const trayInfoIds = useMemo(() => {
    const ids = new Set<string>();
    if (status?.ams) {
      for (const ams of status.ams) {
        for (const tray of ams.tray || []) {
          if (tray.tray_info_idx) {
            ids.add(tray.tray_info_idx);
          }
        }
      }
    }
    for (const vt of status?.vt_tray ?? []) {
      if (vt.tray_info_idx) ids.add(vt.tray_info_idx);
    }
    if (status?.nozzle_rack) {
      for (const slot of status.nozzle_rack) {
        if (slot.filament_id) {
          ids.add(slot.filament_id);
        }
      }
    }
    return Array.from(ids);
  }, [status?.ams, status?.vt_tray, status?.nozzle_rack]);

  // Collect loaded filament types for queue widget filtering
  const loadedFilamentTypes = useMemo(() => {
    const types = new Set<string>();
    if (status?.ams) {
      for (const ams of status.ams) {
        for (const tray of ams.tray || []) {
          if (tray.tray_type) types.add(tray.tray_type.toUpperCase());
        }
      }
    }
    for (const vt of status?.vt_tray ?? []) {
      if (vt.tray_type) types.add(vt.tray_type.toUpperCase());
    }
    return types;
  }, [status?.ams, status?.vt_tray]);

  // Collect loaded filament type+color pairs for queue widget override matching
  // Format: "TYPE:rrggbb" (e.g., "PETG:ffffff") — mirrors backend _count_override_color_matches()
  const loadedFilaments = useMemo(() => {
    const filaments = new Set<string>();
    if (status?.ams) {
      for (const ams of status.ams) {
        for (const tray of ams.tray || []) {
          if (tray.tray_type && tray.tray_color) {
            const color = tray.tray_color.replace('#', '').toLowerCase().slice(0, 6);
            filaments.add(`${tray.tray_type.toUpperCase()}:${color}`);
          }
        }
      }
    }
    for (const vt of status?.vt_tray ?? []) {
      if (vt.tray_type && vt.tray_color) {
        const color = vt.tray_color.replace('#', '').toLowerCase().slice(0, 6);
        filaments.add(`${vt.tray_type.toUpperCase()}:${color}`);
      }
    }
    return filaments;
  }, [status?.ams, status?.vt_tray]);

  // Collect loaded type+color+tray_info_idx triples for variant-aware force-color
  // matching. Format: "TYPE:rrggbb:idx" (idx "" for custom/third-party spools) —
  // distinguishes Bambu PLA sub-variants that share a base type+colour (#2650).
  const loadedVariants = useMemo(() => {
    const variants = new Set<string>();
    if (status?.ams) {
      for (const ams of status.ams) {
        for (const tray of ams.tray || []) {
          if (tray.tray_type && tray.tray_color) {
            const color = tray.tray_color.replace('#', '').toLowerCase().slice(0, 6);
            variants.add(`${tray.tray_type.toUpperCase()}:${color}:${tray.tray_info_idx || ''}`);
          }
        }
      }
    }
    for (const vt of status?.vt_tray ?? []) {
      if (vt.tray_type && vt.tray_color) {
        const color = vt.tray_color.replace('#', '').toLowerCase().slice(0, 6);
        variants.add(`${vt.tray_type.toUpperCase()}:${color}:${vt.tray_info_idx || ''}`);
      }
    }
    return variants;
  }, [status?.ams, status?.vt_tray]);

  // The same for the external spools alone, for jobs that print from nothing else (#4128)
  const externalSpools = useMemo(() => externalSpoolSets(status), [status]);

  // Fetch cloud filament info for tooltips (name includes color, also has K value)
  const { data: filamentInfo } = useQuery({
    queryKey: ['filamentInfo', trayInfoIds],
    queryFn: () => api.getFilamentInfo(trayInfoIds),
    enabled: trayInfoIds.length > 0,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });

  // Fetch slot preset mappings (stores preset name for user-configured slots)
  const { data: slotPresets } = useQuery({
    queryKey: ['slotPresets', printer.id],
    queryFn: () => api.getSlotPresets(printer.id),
    staleTime: 2 * 60 * 1000, // 2 minutes
  });

  // Fetch plate list for the archive linked to the active print (#881 follow-up).
  // Only queried when there's a running print backed by an archive; shared
  // React Query cache with the Queue / Archives pages keeps it cheap.
  const activeArchiveId =
    (status?.state === 'RUNNING' || status?.state === 'PAUSE') ? status?.current_archive_id ?? null : null;
  const { data: activeArchivePlates } = useQuery({
    queryKey: ['archive-plates', activeArchiveId],
    queryFn: () => api.getArchivePlates(activeArchiveId!),
    enabled: activeArchiveId != null,
    staleTime: 5 * 60 * 1000,
  });
  const activePlateLabel = (() => {
    if (!activeArchivePlates?.is_multi_plate || status?.current_plate_id == null) return null;
    const plate = activeArchivePlates.plates.find(p => p.index === status.current_plate_id);
    return plate?.name || t('printers.plateNumber', 'Plate {{number}}', { number: status.current_plate_id });
  })();

  // Fetch user-defined AMS friendly names from the database
  const { data: amsLabels, refetch: refetchAmsLabels } = useQuery({
    queryKey: ['amsLabels', printer.id],
    queryFn: () => api.getAmsLabels(printer.id),
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
  // User-defined names and links of the external spool inputs (#3874)
  const { data: externalSlots } = useExternalSlots(printer.id);
  const [externalSlotEditorOpen, setExternalSlotEditorOpen] = useState(false);

  // Cache WiFi signal to prevent it disappearing on updates
  const [cachedWifiSignal, setCachedWifiSignal] = useState<number | null>(null);
  useEffect(() => {
    if (status?.wifi_signal != null) {
      setCachedWifiSignal(status.wifi_signal);
    }
  }, [status?.wifi_signal]);
  const wifiSignal = status?.wifi_signal ?? cachedWifiSignal;

  // Cache connected state to prevent flicker when status briefly becomes undefined
  const cachedConnected = useRef<boolean | undefined>(undefined);
  useEffect(() => {
    if (status?.connected !== undefined) {
      cachedConnected.current = status.connected;
    }
  }, [status?.connected]);
  const isConnected = status?.connected ?? cachedConnected.current;
  // Before the first status arrives the printer is neither connected nor
  // offline: showing Offline and Run diagnostic then was wrong (#3570).
  const connectionState: 'connected' | 'offline' | 'pending' | 'unavailable' =
    isConnected === true ? 'connected' : isConnected === false ? 'offline' : statusFailed ? 'unavailable' : 'pending';

  // Cache ams_extruder_map to prevent L/R indicators bouncing on updates
  const cachedAmsExtruderMap = useRef<Record<string, number>>({});
  useEffect(() => {
    if (status?.ams_extruder_map && Object.keys(status.ams_extruder_map).length > 0) {
      cachedAmsExtruderMap.current = status.ams_extruder_map;
    }
  }, [status?.ams_extruder_map]);
  const amsExtruderMap = (status?.ams_extruder_map && Object.keys(status.ams_extruder_map).length > 0)
    ? status.ams_extruder_map
    : cachedAmsExtruderMap.current;

  // Same caching for the Filament Track Switch inlet bindings, for the same
  // reason: a partial MQTT frame briefly empties the map and the badges would
  // otherwise blink out.
  const cachedAmsSwitchInlet = useRef<Record<string, 'A' | 'B'>>({});
  useEffect(() => {
    if (status?.ams_switch_inlet && Object.keys(status.ams_switch_inlet).length > 0) {
      cachedAmsSwitchInlet.current = status.ams_switch_inlet;
    }
  }, [status?.ams_switch_inlet]);
  const ftsInstalled = status?.fila_switch?.installed === true;
  const amsSwitchInlet = (status?.ams_switch_inlet && Object.keys(status.ams_switch_inlet).length > 0)
    ? status.ams_switch_inlet
    : cachedAmsSwitchInlet.current;

  // Cache AMS data to prevent it disappearing on idle/offline printers
  const cachedAmsData = useRef<AMSUnit[]>([]);
  useEffect(() => {
    if (status?.ams && status.ams.length > 0) {
      cachedAmsData.current = status.ams;
    }
  }, [status?.ams]);
  const amsData = (status?.ams && status.ams.length > 0) ? status.ams : cachedAmsData.current;
  // #2532: the K-profile line only exists on slots the printer has actually
  // calibrated. The AMS units and the external-spool group are flex siblings in
  // one row, so on a card that shows a value anywhere, the slots without one
  // reserve the same height -- otherwise their fill bars sit a line above their
  // neighbours'. A card with no calibrated slot at all is unaffected.
  const anySlotHasKValue = amsData.some(unit => unit.tray.some(tray => tray.k))
    || (status?.vt_tray ?? []).some(tray => tray.k);

  // Confirm a drying cycle actually started (#2533). Firmware answers
  // ams_filament_drying with result=success even when it then silently declines,
  // and P1-family firmware never publishes dry_sf_reason — so the server-side
  // reason guard is blind there and the card just sits unchanged. Watch the unit
  // after the ack: leaving DryStatus 0 means the cycle is live, staying there
  // means the printer took the command and dropped it.
  useEffect(() => {
    if (!dryStartWatch) return;
    const unit = amsData.find(a => a.id === dryStartWatch.amsId);
    if (unit && (unit.dry_time > 0 || unit.dry_status > 0)) setDryStartWatch(null);
  }, [dryStartWatch, amsData]);

  // Deps deliberately exclude amsData: status pushes arrive continuously and would
  // otherwise rearm the timeout on every frame, so it would never elapse.
  useEffect(() => {
    if (!dryStartWatch) return;
    const timer = setTimeout(() => {
      setDryStartWatch(null);
      showToast(t('printers.drying.toastNotStarted'), 'error');
    }, DRY_START_CONFIRM_MS);
    return () => clearTimeout(timer);
  }, [dryStartWatch, showToast, t]);

  // Cache tray_now to prevent flickering when undefined values come in
  // Valid tray IDs: 0-253 for AMS, 254 for external spool
  // tray_now=255 means "no tray loaded" (Bambu protocol sentinel) — never active
  const cachedTrayNow = useRef<number | undefined>(undefined);
  const currentTrayNow = status?.tray_now;
  // Update cache: 255 means "no tray" so clear cache; valid values get cached
  if (currentTrayNow !== undefined && currentTrayNow !== 255) {
    cachedTrayNow.current = currentTrayNow;
  } else if (currentTrayNow === 255) {
    cachedTrayNow.current = undefined;
  }
  const effectiveTrayNow = (currentTrayNow !== undefined && currentTrayNow !== 255)
    ? currentTrayNow
    : cachedTrayNow.current;

  // Runout / filament-replacement guidance (#2587). The backend fills these only
  // while the print is PAUSED (global tray IDs, or null when idle/unresolvable):
  //   expectedTray = the slot the firmware now expects filament in
  //   previousTray = the slot that ran out
  // With AMS Filament Backup the firmware advances to the next compatible slot,
  // so these are often different — the graphic highlights the expected one.
  const expectedTray = status?.expected_tray ?? null;
  const previousTray = status?.previous_tray ?? null;
  const trayLayout = useMemo(() => trayLayoutOf(status?.ams, status?.vt_tray), [status?.ams, status?.vt_tray]);
  // Pre-format the runout slot labels (honoring user AMS friendly names) for the
  // HMS modal (#2587). null when the slot can't be placed → honest fallback copy.
  const formatRunoutSlotLabel = (globalId: number | null): string | null => {
    if (globalId === null) return null;
    if (trayLayout.rack && isExternalTray(globalId, true)) return rackExternalLabel(globalId);
    if (globalId === 254) {
      // A printer with one external input: its user-given name (#3874). On a
      // dual-nozzle printer 254 doesn't say which input, so the generic label.
      const single = status?.vt_tray?.length === 1 ? status.vt_tray[0].id ?? 254 : null;
      return (single !== null && externalSlotName(externalSlots, single)) || t('printers.expectedSlot.external');
    }
    const located = locateTray(trayLayout, globalId);
    if (!located) return null;
    const [amsId, slot] = located;
    if (isAmsHtUnit(amsId)) {
      return amsLabels?.[amsId] || getAmsLabel(amsId);
    }
    const amsName = amsLabels?.[amsId] || getAmsLabel(amsId, layoutAmsType(trayLayout, amsId));
    return t('printers.expectedSlot.label', { ams: amsName, slot: slot + 1 });
  };
  const runoutGuidance = status?.state === 'PAUSE'
    ? {
        expectedSlotLabel: formatRunoutSlotLabel(expectedTray),
        ranOutSlotLabel: formatRunoutSlotLabel(previousTray),
      }
    : null;

  // Fetch smart plug for this printer
  const { data: smartPlug } = useQuery({
    queryKey: ['smartPlugByPrinter', printer.id],
    queryFn: () => api.getSmartPlugByPrinter(printer.id),
  });

  // Fetch script plugs for this printer (for multi-device control)
  const { data: scriptPlugs } = useQuery({
    queryKey: ['scriptPlugsByPrinter', printer.id],
    queryFn: () => api.getScriptPlugsByPrinter(printer.id),
  });

  // Fetch smart plug status if plug exists (faster refresh for energy monitoring)
  const { data: plugStatus } = useQuery({
    queryKey: ['smartPlugStatus', smartPlug?.id],
    queryFn: () => smartPlug ? api.getSmartPlugStatus(smartPlug.id) : null,
    enabled: !!smartPlug,
    refetchInterval: 10000, // 10 seconds for real-time power display
  });

  // Fetch queue count for this printer
  const { data: queueItems } = useQuery({
    queryKey: ['queue', printer.id, 'pending'],
    queryFn: () => api.getPrinterQueue(printer.id, 'pending'),
  });
  // Filter queue items by filament compatibility (same logic as PrinterQueueWidget)
  // so the badge only shows on printers that can actually run the queued jobs.
  // An empty Set means no filaments are loaded — jobs requiring specific types are incompatible.
  const queueCount = useMemo(() => {
    if (!queueItems?.length) return 0;
    return filterCompatibleQueueItems(queueItems, loadedFilamentTypes, loadedFilaments, loadedVariants, printer.model, externalSpools).length;
  }, [queueItems, loadedFilamentTypes, loadedFilaments, loadedVariants, printer.model, externalSpools]);

  // Fetch currently printing queue item to show who started it (Issue #206)
  const { data: printingQueueItems } = useQuery({
    queryKey: ['queue', printer.id, 'printing'],
    queryFn: () => api.getPrinterQueue(printer.id, 'printing'),
    enabled: status?.state === 'RUNNING',
  });

  // Fetch reprint user info (for prints started via Reprint, not queue - Issue #206)
  const { data: reprintUser } = useQuery({
    queryKey: ['currentPrintUser', printer.id],
    queryFn: () => api.getCurrentPrintUser(printer.id),
    enabled: status?.state === 'RUNNING',
  });

  // Combine both sources: queue item user takes precedence, then reprint user
  const currentPrintUser = printingQueueItems?.[0]?.created_by_username || reprintUser?.username;

  // camera:view_own (#3854): the camera button works while this printer runs a
  // queue job of the user's. The server decides; asked again when the print
  // changes, and every 30 s while one runs, as its run is written a moment
  // after the print starts.
  const ownCameraOnly = !hasPermission('camera:view') && hasPermission('camera:view_own');
  const printRunning = status?.state === 'RUNNING' || status?.state === 'PAUSE';
  const { data: cameraAccess } = useQuery({
    queryKey: ['cameraAccess', printer.id, status?.subtask_name],
    queryFn: () => api.getCameraAccess(printer.id),
    enabled: ownCameraOnly && printRunning,
    refetchInterval: 30000,
    // The last answer stays while a new one is asked, so the button does not
    // flicker off and on.
    placeholderData: keepPreviousData,
  });
  const canOpenCamera = hasPermission('camera:view') || (ownCameraOnly && printRunning && cameraAccess?.allowed === true);
  const noCameraTitle = ownCameraOnly ? t('printers.permission.noCameraOwn') : t('printers.permission.noCamera');

  // Last print of this printer. One shared request for every card on the page
  // (the key is the same for all of them); each card picks its own row.
  const { data: lastPrint } = useQuery({
    queryKey: ['archives', 'last-per-printer'],
    queryFn: () => api.getLastArchivePerPrinter(),
    select: (archives) => archives.find((a) => a.printer_id === printer.id),
  });
  const isPrintingOrPaused = status?.state === 'RUNNING' || status?.state === 'PAUSE';
  const needsPlateClear = requirePlateClear && status?.awaiting_plate_clear === true;
  const queuePreheat = status?.queue_preheat ?? null;
  const soakSecondsLeft = useSoakSecondsLeft(queuePreheat);
  // Post-print outcome confirmation on the card (#1898): while the plate-clear
  // gate is up and the just-finished print asked for a verdict, offer
  // Good/Reject right where the operator releases the plate. Releasing the
  // plate without answering stays possible — the two are orthogonal (though
  // the confirm_default_good_on_plate_clear setting can couple them).
  // Only offered to whoever may record it: the PATCH checks archives:update
  // against the archive's owner, so for anyone else the pair could only fail.
  const pendingConfirmArchive =
    lastPrint &&
    lastPrint.status === 'completed' &&
    lastPrint.confirm_requested &&
    lastPrint.user_verdict == null &&
    canModify('archives', 'update', lastPrint.created_by_id)
      ? lastPrint
      : null;
  // Not gated on `connected`: the plate-clear gate is Bambuddy-side state, and with
  // Auto Power Off the printer is powered down exactly when the operator clears the
  // plate. Hiding the control there left no way to release the gate (#2864).
  const showClearPlateButton = needsPlateClear && !isPrintingOrPaused;
  const activePrintName = status?.current_print && isPrintingOrPaused
    ? formatPrintName(status.subtask_name || status.current_print || null, status.gcode_file, t, activePlateLabel)
    : null;
  const [retainedPrintJob, setRetainedPrintJob] = useState<{ name: string; coverUrl: string | null } | null>(null);
  useEffect(() => {
    if (activePrintName) {
      setRetainedPrintJob({ name: activePrintName, coverUrl: status?.cover_url ?? null });
    } else if (!needsPlateClear) {
      setRetainedPrintJob(null);
    }
  }, [activePrintName, needsPlateClear, status?.cover_url]);
  const plateStatus = (() => {
    // Connected-only because the pill's only render site sits inside the live-status
    // panel. For a powered-down printer the plate-clear button itself carries the
    // state — see the standalone slot below the status block (#2864).
    if (!requirePlateClear || !status?.connected) return null;
    if (isPrintingOrPaused) {
      return {
        label: t('printers.plateStatus.inUse'),
        className: 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400',
      };
    }
    if (status.awaiting_plate_clear) {
      return {
        label: t('printers.plateStatus.notCleared'),
        className: 'bg-yellow-100 dark:bg-yellow-500/20 text-yellow-700 dark:text-yellow-400',
      };
    }
    return {
      label: t('printers.plateStatus.cleared'),
      className: 'bg-status-ok/20 text-status-ok',
    };
  })();
  const plateStatusPill = plateStatus ? (
    <span className={`inline-flex flex-shrink-0 items-center rounded-full px-2 py-0.5 text-[length:var(--pc-t10,10px)] font-medium ${plateStatus.className}`}>
      {plateStatus.label}
    </span>
  ) : null;

  // Determine if this card should be hidden (use cached connected state to prevent flicker)
  const shouldHide = hideIfDisconnected && isConnected === false;

  const deleteMutation = useMutation({
    mutationFn: (options: { deleteArchives: boolean }) =>
      api.deletePrinter(printer.id, options.deleteArchives),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: ['archives'] });
      queryClient.invalidateQueries({ queryKey: ['maintenanceOverview'] });
      // What was limited to the printer went with it (providers, virtual
      // printers, smart plugs) or lost it (API keys, Obico).
      queryClient.invalidateQueries({ queryKey: ['notification-providers'] });
      queryClient.invalidateQueries({ queryKey: ['virtual-printers'] });
      queryClient.invalidateQueries({ queryKey: ['api-keys'] });
      queryClient.invalidateQueries({ queryKey: ['smart-plugs'] });
      // Its slot assignments went with it, in both inventory modes; spools
      // would read as still loaded.
      queryClient.invalidateQueries({ queryKey: ['spool-assignments'] });
      queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments'] });
      // Obico's printer list lost it; a cached copy would save it back.
      queryClient.invalidateQueries({ queryKey: ['settings'] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToDelete'), 'error'),
  });

  const connectMutation = useMutation({
    mutationFn: () => api.connectPrinter(printer.id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
  });

  const forceRefreshMutation = useMutation({
    mutationFn: () => api.refreshPrinterStatus(printer.id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      showToast(t('printers.forceRefreshSuccess'), 'success');
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // AMS drying mutations
  const startDryingMutation = useMutation({
    mutationFn: ({ amsId, temp, duration, filament, rotateTray }: { amsId: number; temp: number; duration: number; filament: string; rotateTray: boolean }) =>
      api.startDrying(printer.id, amsId, temp, duration, filament, rotateTray),
    onSuccess: (_data, { amsId }) => {
      setDryingPopoverAmsId(current => (current === amsId ? null : current));
      setDryStartWatch({ amsId });
      // "Command sent", not "drying started" — at this point the printer has only
      // taken the command. The amber countdown badge (dry_time > 0) is what says
      // the cycle is genuinely live; the watcher below covers the case where it
      // never appears.
      showToast(t('printers.drying.toastCommandSent'), 'success');
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // Scheduled (delayed / at-time) drying runs (#2638)
  const scheduleDryingMutation = useMutation({
    mutationFn: (params: { amsId: number; temp: number; duration: number; filament: string; rotateTray: boolean; startAfter: string }) =>
      api.createScheduledDrying({
        printer_id: printer.id,
        ams_id: params.amsId,
        temp: params.temp,
        duration_hours: params.duration,
        filament: params.filament,
        rotate_tray: params.rotateTray,
        start_after: params.startAfter,
      }),
    onSuccess: (_data, { amsId }) => {
      queryClient.invalidateQueries({ queryKey: SCHEDULED_DRYINGS_KEY });
      setDryingPopoverAmsId(current => (current === amsId ? null : current));
    },
    onError: (error: Error) => showToast(error.message || t('printers.drying.scheduleFailed'), 'error'),
  });

  const stopDryingMutation = useMutation({
    mutationFn: (amsId: number) => api.stopDrying(printer.id, amsId),
    onSuccess: () => {
      setDryStartWatch(null);
      showToast(t('printers.drying.toastStopped'), 'success');
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // "Restart with these settings" from the settings of a running cycle (#3892).
  // The firmware takes no new settings mid-cycle, so this stops the running
  // one, waits for the AMS to report it over (not drying, cooling or
  // stopping), then starts the new one. Until then the cycle keeps running:
  // "Change" alone only opens the settings.
  // Which AMS the popover shows now, for the restart's error: inline when the
  // popover is still on that unit, a toast when it was closed meanwhile.
  const dryingPopoverAmsIdRef = useRef(dryingPopoverAmsId);
  dryingPopoverAmsIdRef.current = dryingPopoverAmsId;
  const restartDryingMutation = useMutation({
    mutationFn: async ({ amsId, temp, duration, filament, rotateTray }: { amsId: number; temp: number; duration: number; filament: string; rotateTray: boolean }) => {
      await api.stopDrying(printer.id, amsId);
      let idle = false;
      for (let poll = 0; poll < DRYING_RESTART_POLLS; poll++) {
        const fresh = await queryClient.fetchQuery({
          queryKey: ['printerStatus', printer.id],
          queryFn: () => api.getPrinterStatus(printer.id),
          staleTime: 0,
        });
        const unit = fresh?.ams?.find(a => a.id === amsId);
        if (unit && unit.dry_time === 0 && !unit.dry_status) {
          idle = true;
          break;
        }
        await new Promise(resolve => setTimeout(resolve, DRYING_RESTART_POLL_MS));
      }
      // Still drying, cooling or stopping after the wait: send nothing. The
      // start endpoint would take it, and the old cycle's cooling would then
      // read as the new one having started.
      if (!idle) throw new DryingRestartNotIdleError(t('printers.drying.restartNotIdle'));
      return api.startDrying(printer.id, amsId, temp, duration, filament, rotateTray);
    },
    onSuccess: (_data, { amsId }) => {
      setDryingPopoverAmsId(current => (current === amsId ? null : current));
      setDryStartWatch({ amsId });
      showToast(t('printers.drying.toastCommandSent'), 'success');
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error, { amsId }) => {
      if (error instanceof DryingRestartNotIdleError && dryingPopoverAmsIdRef.current === amsId) {
        setDryingRestartError(error.message);
      } else {
        showToast(error.message || t('printers.toast.failedToSendCommand'), 'error');
      }
      // The stop may have gone through before the start failed.
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
  });

  // The drying plan for the AMS whose popover is open (#3892): the backend's
  // temperature, time and limiting spool, the same plan auto-drying runs on.
  // Keyed on what the plan reads from the unit and the printer, so a spool
  // swapped in a dryer slot (or assigned from the popover), or filament fed
  // through a hotend's bypass inlet (the slot's presence and the external
  // inputs, vt_tray), fetches a new one.
  const dryingPlanAms = dryingPopoverAmsId !== null ? amsData.find(a => a.id === dryingPopoverAmsId) : undefined;
  const dryingPlanTrayKey = (tray: { tray_type?: string | null; tray_info_idx?: string | null; drying_temp?: number | null; drying_time?: number | null }) =>
    `${tray.tray_type ?? ''}:${tray.tray_info_idx ?? ''}:${tray.drying_temp ?? ''}:${tray.drying_time ?? ''}`;
  const dryingPlanKey = dryingPlanAms
    ? [
        (dryingPlanAms.dryer_slots ?? []).join(','),
        ...dryingPlanAms.tray.map(tray => `${tray.id}:${dryingPlanTrayKey(tray)}:${tray.exists ?? ''}:${tray.state ?? ''}`),
        ...(status?.vt_tray ?? []).map(vt => `vt${vt.id}:${dryingPlanTrayKey(vt)}`),
        status?.state ?? '',
      ].join('|')
    : '';
  const dryingPlanQuery = useQuery({
    queryKey: ['drying-plan', printer.id, dryingPopoverAmsId, dryingPlanKey],
    queryFn: () => api.getDryingPlan(printer.id, dryingPopoverAmsId as number),
    enabled: dryingPopoverAmsId !== null && dryingPopoverView === 'start',
    // Fetched again on every open (the presets table can change too); Start
    // waits for it, so a cycle never starts from an earlier answer.
    retry: false,
    staleTime: 0,
  });
  const dryingPlan = dryingPlanQuery.data && dryingPlanQuery.data.ams_id === dryingPopoverAmsId ? dryingPlanQuery.data : undefined;
  // Prefill the controls from the plan when the popover opens and whenever the
  // plan's answer changes, until the user changes one of them in this open.
  // The temperature is the inlet-safe one, as auto-drying uses: Studio's
  // recommendation above it needs a filament end pulled out of the AMS inlet
  // first, which the popover offers as an opt-in.
  useEffect(() => {
    if (!dryingPlan) return;
    const edited = dryingUserEditedRef.current;
    if (dryingPlan.temp == null) {
      // Nothing to recommend, as after unassigning the only spool it counted
      // (#3975): not that spool's settings, but what the popover opened with.
      const defaults = dryingDefaultsRef.current;
      if (!defaults) return;
      if (!edited.has('temp')) setDryingTemp(defaults.temp);
      if (!edited.has('hours')) setDryingDuration(defaults.hours);
      if (!edited.has('filament')) setDryingFilament(defaults.filament);
      return;
    }
    const temp = dryingPlan.inlet_safe_temp ?? dryingPlan.temp;
    if (temp != null && !edited.has('temp')) setDryingTemp(clampDryingTemp(temp, dryingPopoverModuleType));
    if (dryingPlan.hours != null && !edited.has('hours')) setDryingDuration(Math.min(24, Math.max(1, dryingPlan.hours)));
    // The material the start command names, as auto-drying would name it: the
    // presets table's key, or the material itself when the table has no row
    // for it (the dropdown then offers it too).
    if (dryingPlan.filament && !edited.has('filament')) setDryingFilament(dryingPlan.filament);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- refill only on a new open or a changed answer, not on every edit
  }, [dryingOpenSeq, dryingPlan?.ams_id, dryingPlan?.temp, dryingPlan?.inlet_safe_temp, dryingPlan?.hours, dryingPlan?.filament]);

  // While a restart of the popover's unit runs, Back and Escape do nothing: a
  // Stop from the status view would be overridden by the restart's start.
  const dryingRestartRunning = restartDryingMutation.isPending && restartDryingMutation.variables?.amsId === dryingPopoverAmsId;
  // The settings of a running cycle, opened with "Change" from its status
  // view. It stays that view while its restart runs and after one that found
  // the AMS not done stopping, though the stopped cycle's time is gone by then.
  const dryingInChangeView = dryingPopoverView === 'start' && !!dryingPlanAms
    && (dryingPlanAms.dry_time > 0 || dryingRestartRunning || !!dryingRestartError);
  const backToDryingStatus = (byKeyboard: boolean) => {
    dryingKeyboardFocusRef.current = byKeyboard;
    setDryingPopoverView('status');
    setDryingStopArmed(false);
    setDryingRestartError(null);
  };

  // Escape closes the popover (not while the assign dialog opened from it is
  // up); from the settings of a running cycle it goes back to its status first.
  useEffect(() => {
    if (dryingPopoverAmsId === null || assignSpoolModal || dryingRestartRunning) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (dryingInChangeView) {
        backToDryingStatus(true);
      } else {
        setDryingPopoverAmsId(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [dryingPopoverAmsId, assignSpoolModal, dryingInChangeView, dryingRestartRunning]);

  // A cycle that starts while the start form is open (at the printer, from the
  // schedule, from another tab) turns that form into a running cycle's
  // settings, where the button restarts it: an "After delay" or "At time"
  // choice would then run a stop-and-restart. Show the running cycle instead.
  const dryingPopoverCycleRunning = !!dryingPlanAms && dryingPlanAms.dry_time > 0;
  const dryingPrevCycleRunningRef = useRef(dryingPopoverCycleRunning);
  useEffect(() => {
    const was = dryingPrevCycleRunningRef.current;
    dryingPrevCycleRunningRef.current = dryingPopoverCycleRunning;
    if (was || !dryingPopoverCycleRunning || dryingPopoverView !== 'start' || dryingRestartRunning) return;
    setDryingStartMode('now');
    setDryingPopoverView('status');
    setDryingStopArmed(false);
    setDryingRestartError(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only on the change from not running to running
  }, [dryingPopoverCycleRunning]);

  // The status view is for a running cycle: close it once the cycle is over
  // (it finished, or was stopped at the printer or from the card's badge).
  useEffect(() => {
    if (dryingPopoverView !== 'status' || dryingPopoverAmsId === null || stopDryingMutation.isPending) return;
    const unit = amsData.find(a => a.id === dryingPopoverAmsId);
    if (unit && unit.dry_time === 0) setDryingPopoverAmsId(null);
  }, [dryingPopoverView, dryingPopoverAmsId, amsData, stopDryingMutation.isPending]);

  // "Change" on a running cycle opens the settings for a new one and leaves the
  // cycle running: only "Restart with these settings" stops it (see
  // restartDryingMutation), and closing the popover keeps it going.
  // Restart always means now: the start time row is not shown there.
  const changeDryingCycle = (byKeyboard: boolean) => {
    dryingKeyboardFocusRef.current = byKeyboard;
    setDryingPopoverView('start');
    setDryingStartMode('now');
    setDryingStopArmed(false);
    setDryingRestartError(null);
    dryingUserEditedRef.current.clear();
    setDryingOpenSeq(seq => seq + 1);
  };

  // Keyboard focus: into the popover when it opens or switches view. From the
  // keyboard, its first field (the temperature, or Change in the status view;
  // else the first control that is not the close button); from a pointer,
  // the popover itself, so Tab starts there with no ring on show. Back to the
  // flame button when it closes.
  const dryingPopoverShown = dryingPopoverAmsId !== null && dryingPopoverPos !== null && !assignSpoolModal;
  useEffect(() => {
    if (!dryingPopoverShown) return;
    if (!dryingKeyboardFocusRef.current) {
      dryingPopoverRef.current?.focus({ preventScroll: true });
      return;
    }
    const initial = dryingPopoverRef.current?.querySelector<HTMLElement>('[data-drying-initial]:not(:disabled)');
    if (initial) {
      initial.focus({ preventScroll: true });
      return;
    }
    const controls = dryingPopoverRef.current?.querySelectorAll<HTMLElement>(
      'button:not(:disabled), input:not(:disabled), [tabindex]:not([tabindex="-1"])',
    );
    const list = controls ? Array.from(controls) : [];
    (list.find(el => !el.hasAttribute('data-drying-close')) ?? list[0])?.focus({ preventScroll: true });
  }, [dryingPopoverShown, dryingPopoverView]);
  useEffect(() => {
    if (dryingPopoverAmsId === null || !dryingPopoverAnchor) return;
    const anchor = dryingPopoverAnchor;
    return () => {
      if (anchor.isConnected) anchor.focus({ preventScroll: true });
    };
  }, [dryingPopoverAmsId, dryingPopoverAnchor]);

  // AMS Filament Backup toggle (auto-switch to a backup spool when one runs out).
  // Invalidate BOTH printer-status cache keys — the codebase has two conventions
  // ('printerStatus' camelCase + 'printer-status' kebab-case used by PrintModal /
  // useMultiPrinterFilamentMapping). Hitting only one would leave PrintModal
  // showing the old backup state until the user reopens it.
  const setAmsBackupMutation = useMutation({
    mutationFn: (enabled: boolean) => api.setAmsFilamentBackup(printer.id, enabled),
    onSuccess: (_data, enabled) => {
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      queryClient.invalidateQueries({ queryKey: ['printer-status', printer.id] });
      showToast(t(enabled ? 'printers.amsBackup.toastEnabled' : 'printers.amsBackup.toastDisabled'), 'success');
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // Smart plug control mutations
  const powerControlMutation = useMutation({
    mutationFn: (action: 'on' | 'off') =>
      smartPlug ? api.controlSmartPlug(smartPlug.id, action) : Promise.reject('No plug'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['smartPlugStatus', smartPlug?.id] });
    },
  });

  const toggleAutoOffMutation = useMutation({
    mutationFn: (enabled: boolean) =>
      smartPlug ? api.updateSmartPlug(smartPlug.id, { auto_off: enabled }) : Promise.reject('No plug'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['smartPlugByPrinter', printer.id] });
      // Also invalidate the smart-plugs list to keep Settings page in sync
      queryClient.invalidateQueries({ queryKey: ['smart-plugs'] });
    },
  });

  // Run HA entity mutation — scripts use 'on' (trigger), switches use 'toggle'
  const runScriptMutation = useMutation({
    mutationFn: ({ id, action }: { id: number; action: 'on' | 'toggle' }) => api.controlSmartPlug(id, action),
    onSuccess: () => {
      showToast(t('printers.toast.scriptTriggered'));
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToRunScript'), 'error'),
  });

  // Print control mutations
  // Stop during a queue preheat or heat soak cancels the job, as Cancel on the
  // Queue page does: the printer is idle until the job is sent (#3839).
  const [showPreheatStopConfirm, setShowPreheatStopConfirm] = useState(false);
  const cancelPreheatMutation = useMutation({
    mutationFn: (queueItemId: number) => api.cancelQueueItem(queueItemId),
    onSuccess: () => {
      showToast(t('queue.toast.cancelled'));
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['queue-todo'] });
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: () => showToast(t('printers.queuePreheat.startNowGone'), 'error'),
  });

  const stopPrintMutation = useMutation({
    mutationFn: () => api.stopPrint(printer.id),
    onSuccess: () => {
      showToast(t('printers.toast.printStopped'));
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToStopPrint'), 'error'),
  });

  const pausePrintMutation = useMutation({
    mutationFn: () => api.pausePrint(printer.id),
    onSuccess: () => {
      showToast(t('printers.toast.printPaused'));
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToPausePrint'), 'error'),
  });

  const resumePrintMutation = useMutation({
    mutationFn: () => api.resumePrint(printer.id),
    onSuccess: () => {
      showToast(t('printers.toast.printResumed'));
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToResumePrint'), 'error'),
  });

  const clearPlateMutation = useMutation({
    mutationFn: () => api.clearPlate(printer.id),
    onSuccess: () => {
      showToast(t('queue.clearPlateSuccess'));
      queryClient.setQueryData(['printerStatus', printer.id], (old: PrinterStatus | undefined) =>
        old ? { ...old, awaiting_plate_clear: false } : old
      );
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      queryClient.invalidateQueries({ queryKey: ['queue', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // Plate changer count (#3575): null capacity means no counting. A missing count with
  // a capacity set reads as empty, the same fail-safe the scheduler uses.
  const plateCapacity = printer.plate_capacity;
  const platesRemaining = plateCapacity != null ? Math.max(0, printer.plates_remaining ?? 0) : null;
  const plateChangerEmpty = plateCapacity != null && platesRemaining === 0;
  const [showRefillConfirm, setShowRefillConfirm] = useState(false);
  const refillPlatesMutation = useMutation({
    mutationFn: () => api.refillPlates(printer.id),
    onSuccess: (updated: Printer) => {
      showToast(t('printers.plateChanger.refilledToast', { capacity: updated.plate_capacity }));
      queryClient.invalidateQueries({ queryKey: ['printers'] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.plateChanger.refillFailed'), 'error'),
  });
  const plateChangerText = plateChangerEmpty
    ? t('printers.plateChanger.empty')
    : t('printers.plateChanger.count', { remaining: platesRemaining, capacity: plateCapacity });
  // Same colour scheme as the sibling status chips: green with plates to spare,
  // amber at the last one, red when empty (#3575).
  const plateChangerPillClass = plateChangerEmpty
    ? 'bg-status-error/20 text-status-error'
    : platesRemaining === 1
      ? 'bg-status-warning/20 text-status-warning'
      : 'bg-status-ok/20 text-status-ok';
  // Per-printer display setting; an empty changer shows regardless, the queue is blocked on it.
  const showPlateChangerCount = plateCapacity != null && (printer.plate_changer_show_count !== false || plateChangerEmpty);
  const canRefillPlates = hasPermission('printers:clear_plate');
  const refillDisabled = refillPlatesMutation.isPending || !canRefillPlates;
  const refillTitle = !canRefillPlates
    ? t('printers.permission.noControl')
    : t('printers.plateChanger.refillTitle', { capacity: plateCapacity });
  // At 0 the queue holds all jobs for this printer; resetting the count releases them,
  // so it always goes through a confirmation, never a single tap.
  const plateChangerAction = `${plateChangerText}: ${t('printers.plateChanger.refill')}`;
  // Chip for the header status row (expanded) and the compact header: icon and bare
  // numbers, the full text lives in the title and aria-label. Not gated on `connected`:
  // the count is Bambuddy-side state, like the plate-clear gate (#2864).
  const plateChangerChip = (compact: boolean) => {
    if (!showPlateChangerCount) return null;
    const chipClass = compact
      ? `inline-flex flex-shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[length:var(--pc-t10,10px)] font-medium ${plateChangerPillClass}`
      : `flex items-center gap-1 px-2 py-1 rounded-full text-xs ${plateChangerPillClass}`;
    const content = (
      <>
        {refillPlatesMutation.isPending ? (
          <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] flex-shrink-0 animate-spin" />
        ) : (
          <SquareStack className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] flex-shrink-0" />
        )}
        <span>{`${platesRemaining}/${plateCapacity}`}</span>
      </>
    );
    // Without the permission it only shows the count.
    if (!canRefillPlates) {
      return (
        <span className={chipClass} title={plateChangerText} aria-label={plateChangerText}>
          {content}
        </span>
      );
    }
    return (
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          setShowRefillConfirm(true);
        }}
        disabled={refillPlatesMutation.isPending}
        className={`${chipClass} cursor-pointer hover:opacity-80 transition-opacity disabled:opacity-50`}
        title={`${plateChangerAction} (${refillTitle})`}
        aria-label={plateChangerAction}
      >
        {content}
      </button>
    );
  };
  // Expanded view: the count lives in the header chip; only an empty changer gets the
  // prominent full-width button, next to expandedClearPlateButton in the live-status
  // block and in the slot for a powered-down or maintenance printer.
  const expandedRefillPlatesButton = plateChangerEmpty ? (
    <div className="mt-2">
      <button
        type="button"
        onClick={() => setShowRefillConfirm(true)}
        disabled={refillDisabled}
        className="w-full inline-flex items-center justify-center gap-2 px-3 py-1.5 rounded-lg bg-red-100 dark:bg-red-500/20 border border-red-300 dark:border-red-400/40 text-red-700 dark:text-red-400 hover:bg-red-500/30 transition-colors text-xs font-medium disabled:opacity-50"
        title={refillTitle}
      >
        {refillPlatesMutation.isPending ? (
          <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] animate-spin" />
        ) : (
          <PackagePlus className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
        )}
        {t('printers.plateChanger.refill')}
      </button>
    </div>
  ) : null;

  // Post-print outcome confirmation (#1898): one-tap "good" from the card,
  // reject goes through the dialog for the optional reason + reprint.
  const [showConfirmOutcome, setShowConfirmOutcome] = useState(false);
  // Only "good" is answered on the card. A reject wants a reason and possibly
  // a reprint, so that button opens the dialog instead — and the parameter
  // says as much, rather than accepting a verdict this path cannot send and
  // then reporting it as good.
  const cardVerdictMutation = useMutation({
    mutationFn: (verdict: 'good') =>
      api.updateArchive(pendingConfirmArchive!.id, {
        user_verdict: verdict,
        user_verdict_source: 'printer_card',
        // The card's own print: a plate of the archive on another printer is
        // that printer's card's question.
        ...(pendingConfirmArchive!.run_id != null ? { run_id: pendingConfirmArchive!.run_id } : {}),
      }),
    onSuccess: () => {
      showToast(t('confirmOutcome.savedGood'), 'success');
      queryClient.invalidateQueries({ queryKey: ['archives'] });
    },
    onError: (error: Error) => showToast(error.message || t('confirmOutcome.saveFailed'), 'error'),
  });

  // Rendered from two places: inside the live-status block for a connected printer,
  // and standalone below it for a powered-down one, whose status block isn't rendered
  // at all (#2864). Shared so the two can't drift apart.
  const expandedClearPlateButton = (
    <>
      {pendingConfirmArchive && (
        <div className="mt-2 flex items-center gap-1.5">
          <span
            className="flex-1 min-w-0 truncate text-xs text-bambu-gray"
            title={pendingConfirmArchive.print_name || pendingConfirmArchive.filename}
          >
            {t('confirmOutcome.cardPrompt')}
          </span>
          <button
            type="button"
            onClick={() => setShowConfirmOutcome(true)}
            disabled={cardVerdictMutation.isPending}
            className="p-1.5 rounded-lg border border-red-500/40 text-red-500 hover:bg-red-500/10 transition-colors"
            title={t('confirmOutcome.reject')}
          >
            <ThumbsDown className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
          </button>
          <button
            type="button"
            onClick={() => cardVerdictMutation.mutate('good')}
            disabled={cardVerdictMutation.isPending}
            className="p-1.5 rounded-lg border border-bambu-green/50 text-bambu-green hover:bg-bambu-green/10 transition-colors"
            title={t('confirmOutcome.good')}
          >
            <ThumbsUp className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
          </button>
        </div>
      )}
      <button
        type="button"
        onClick={() => clearPlateMutation.mutate()}
        disabled={clearPlateMutation.isPending || !hasPermission('printers:clear_plate')}
        className="mt-2 w-full inline-flex items-center justify-center gap-2 px-3 py-1.5 rounded-lg bg-yellow-100 dark:bg-yellow-500/20 border border-yellow-300 dark:border-yellow-400/40 text-yellow-700 dark:text-yellow-400 hover:bg-yellow-500/30 transition-colors text-xs font-medium disabled:opacity-50"
        title={!hasPermission('printers:clear_plate') ? t('printers.permission.noControl') : t('printers.plateStatus.markCleared')}
      >
        {clearPlateMutation.isPending ? (
          <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] animate-spin" />
        ) : (
          <PlateClearedIcon className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
        )}
        {t('printers.plateStatus.markCleared')}
      </button>
      {showConfirmOutcome && pendingConfirmArchive && (
        <ConfirmOutcomeDialog
          archiveId={pendingConfirmArchive.id}
          runId={pendingConfirmArchive.run_id}
          onClose={() => setShowConfirmOutcome(false)}
        />
      )}
    </>
  );

  const nozzleTemperatureMutation = useMutation({
    mutationFn: ({ target, nozzle }: { target: number; nozzle: number }) =>
      api.setNozzleTemperature(printer.id, target, nozzle),
    onSuccess: (result) => {
      setStatusControlMenu(null);
      showToast(result.message);
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const bedTemperatureMutation = useMutation({
    mutationFn: (target: number) => api.setBedTemperature(printer.id, target),
    onSuccess: (result) => {
      setStatusControlMenu(null);
      showToast(result.message);
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const chamberTemperatureMutation = useMutation({
    mutationFn: (target: number) => api.setChamberTemperature(printer.id, target),
    onSuccess: (result) => {
      setStatusControlMenu(null);
      showToast(result.message);
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const pandaBreathMutation = useMutation({
    mutationFn: (command: PandaBreathCommand) => api.sendPandaBreathCommand(printer.id, command),
    onSuccess: () => {
      setStatusControlMenu(null);
      showToast(t('printers.pandaBreath.sent'));
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const fanSpeedMutation = useMutation({
    mutationFn: ({ fan, speed }: { fan: 'part' | 'aux' | 'aux2' | 'chamber'; speed: number }) =>
      api.setFanSpeed(printer.id, fan, speed),
    onMutate: async ({ fan, speed }) => {
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      const fanField = {
        part: 'cooling_fan_speed',
        aux: 'big_fan1_speed',
        aux2: 'left_aux_fan_speed',
        chamber: 'big_fan2_speed',
      }[fan];
      queryClient.setQueryData(['printerStatus', printer.id], (old: PrinterStatus | undefined) =>
        old ? { ...old, [fanField]: speed } : old
      );
      return { previousStatus };
    },
    onSuccess: (result) => {
      setStatusControlMenu(null);
      showToast(result.message);
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error, _variables, context) => {
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error');
    },
  });

  const selectExtruderMutation = useMutation({
    mutationFn: (extruder: number) => api.selectExtruder(printer.id, extruder),
    onMutate: async (extruder) => {
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      queryClient.setQueryData(['printerStatus', printer.id], (old: PrinterStatus | undefined) =>
        old ? { ...old, active_extruder: extruder } : old
      );
      return { previousStatus };
    },
    onSuccess: (result) => {
      setStatusControlMenu(null);
      showToast(result.message);
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
    },
    onError: (error: Error, _extruder, context) => {
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error');
    },
  });

  // Chamber light mutation with optimistic update
  const chamberLightMutation = useMutation({
    mutationFn: (on: boolean) => api.setChamberLight(printer.id, on),
    onMutate: async (on) => {
      // Cancel any outgoing refetches
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      // Snapshot the previous value
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      // Optimistically update
      queryClient.setQueryData(['printerStatus', printer.id], (old: typeof status) => ({
        ...old,
        chamber_light: on,
      }));
      return { previousStatus };
    },
    onSuccess: (_, on) => {
      showToast(on ? t('printers.toast.chamberLightOn') : t('printers.toast.chamberLightOff'));
    },
    onError: (error: Error, _, context) => {
      // Rollback on error
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToControlChamberLight'), 'error');
    },
  });

  // Print speed mutation with optimistic update
  const printSpeedMutation = useMutation({
    mutationFn: (mode: number) => api.setPrintSpeed(printer.id, mode),
    onMutate: async (mode) => {
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      queryClient.setQueryData(['printerStatus', printer.id], (old: typeof status) => ({
        ...old,
        speed_level: mode,
      }));
      return { previousStatus };
    },
    onError: (error: Error, _, context) => {
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToSetSpeed'), 'error');
    },
  });

  const airductMutation = useMutation({
    mutationFn: (mode: 'cooling' | 'heating') => api.setAirductMode(printer.id, mode),
    onMutate: async (mode) => {
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      queryClient.setQueryData(['printerStatus', printer.id], (old: typeof status) => ({
        ...old,
        airduct_mode: mode === 'cooling' ? 0 : 1,
      }));
      return { previousStatus };
    },
    onError: (error: Error, _, context) => {
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error');
    },
  });

  const airPurifierMutation = useMutation({
    mutationFn: (mode: AirPurifierMode) => api.setAirPurifierMode(printer.id, mode),
    onMutate: async (mode) => {
      await queryClient.cancelQueries({ queryKey: ['printerStatus', printer.id] });
      const previousStatus = queryClient.getQueryData(['printerStatus', printer.id]);
      queryClient.setQueryData(['printerStatus', printer.id], (old: typeof status) =>
        old?.air_purifier ? { ...old, air_purifier: { ...old.air_purifier, mode } } : old,
      );
      return { previousStatus };
    },
    onError: (error: Error, _, context) => {
      if (context?.previousStatus) {
        queryClient.setQueryData(['printerStatus', printer.id], context.previousStatus);
      }
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error');
    },
  });

  const bedJogMutation = useMutation({
    mutationFn: ({ distance }: { distance: number }) =>
      api.bedJog(printer.id, distance),
    onError: (error: Error) =>
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const xyJogMutation = useMutation({
    mutationFn: ({ x, y }: { x: number; y: number }) =>
      api.xyJog(printer.id, x, y),
    onError: (error: Error) =>
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const extruderJogMutation = useMutation({
    mutationFn: (distance: number) =>
      api.extruderJog(printer.id, distance),
    onError: (error: Error) =>
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  const homeAxesMutation = useMutation({
    mutationFn: (axes: 'z' | 'xy' | 'all') => api.homeAxes(printer.id, axes),
    onSuccess: () => {
      showToast(t('printers.bedJog.homingStarted'));
    },
    onError: (error: Error) =>
      showToast(error.message || t('printers.toast.failedToSendCommand'), 'error'),
  });

  // Plate detection setting mutation
  const plateDetectionMutation = useMutation({
    mutationFn: (enabled: boolean) => api.updatePrinter(printer.id, { plate_detection_enabled: enabled }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      showToast(plateDetectionMutation.variables ? t('printers.toast.plateCheckEnabled') : t('printers.toast.plateCheckDisabled'));
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToUpdateSetting'), 'error'),
  });

  // Maintenance mode toggle (#1476). Wraps the `is_active` backend field that
  // already gates MQTT connection, queue dispatch, scheduler eligibility,
  // metrics, and the print picker — so flipping this flag puts the printer
  // out of service across every consumer in one place. Used from the
  // overflow menu and EditPrinterModal.
  // Reason typed in the enter dialog (#3800)
  const [maintenanceReason, setMaintenanceReason] = useState('');
  const maintenanceMutation = useMutation({
    mutationFn: ({ isActive, reason }: { isActive: boolean; reason?: string }) =>
      api.updatePrinter(printer.id, isActive ? { is_active: true } : { is_active: false, maintenance_reason: reason?.trim() || null }),
    onSuccess: (_data, { isActive }) => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      // Cleared only once saved, so a failed save keeps the typed reason
      if (!isActive) setMaintenanceReason('');
      showToast(
        isActive
          ? t('printers.maintenance.toastExited', { name: printer.name })
          : t('printers.maintenance.toastEntered', { name: printer.name }),
        'success',
      );
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToUpdateSetting'), 'error'),
  });

  // Entering maintenance asks for an optional reason (#3800). On a printing
  // printer the same dialog warns: entering the mode disconnects MQTT, which
  // stops progress tracking + completion notifications for the in-flight job.
  const [confirmMaintenanceEnter, setConfirmMaintenanceEnter] = useState(false);
  const isMidPrint = status?.state === 'RUNNING' || status?.state === 'PAUSE';
  const handleEnterMaintenance = () => setConfirmMaintenanceEnter(true);

  // Query for printable objects (for skip functionality)
  // Fetch when printing with 2+ objects OR when modal is open
  const isPrintingWithObjects = (status?.state === 'RUNNING' || status?.state === 'PAUSE') && (status?.printable_objects_count ?? 0) >= 2;
  const { data: objectsData } = useQuery({
    queryKey: ['printableObjects', printer.id],
    queryFn: () => api.getPrintableObjects(printer.id),
    enabled: showSkipObjectsModal || isPrintingWithObjects,
    refetchInterval: showSkipObjectsModal ? 5000 : (isPrintingWithObjects ? 30000 : false), // 5s when modal open, 30s otherwise
  });

  // State for tracking which AMS slot is being refreshed
  const [refreshingSlot, setRefreshingSlot] = useState<{ amsId: number; slotId: number } | null>(null);
  // Track if we've seen the printer enter "busy" state (ams_status_main !== 0)
  const seenBusyStateRef = useRef<boolean>(false);
  // Fallback timeout ref
  const refreshTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Minimum display time passed
  const minTimePassedRef = useRef<boolean>(false);

  // AMS slot refresh mutation
  const refreshAmsSlotMutation = useMutation({
    mutationFn: ({ amsId, slotId }: { amsId: number; slotId: number }) =>
      api.refreshAmsSlot(printer.id, amsId, slotId),
    onMutate: ({ amsId, slotId }) => {
      // Clear any existing timeout
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
      // Reset state
      seenBusyStateRef.current = false;
      minTimePassedRef.current = false;
      setRefreshingSlot({ amsId, slotId });
      // Minimum display time (2 seconds)
      setTimeout(() => {
        minTimePassedRef.current = true;
      }, 2000);
      // Fallback timeout (30 seconds max)
      refreshTimeoutRef.current = setTimeout(() => {
        setRefreshingSlot(null);
      }, 30000);
    },
    onSuccess: (data) => {
      showToast(data.message || t('printers.toast.rfidRereadInitiated'));
    },
    onError: (error: Error) => {
      showToast(error.message || t('printers.toast.failedToRereadRfid'), 'error');
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
      setRefreshingSlot(null);
    },
  });

  // AMS load/unload mutations (#891)
  const loadAmsTrayMutation = useMutation({
    mutationFn: ({ trayId, extruderId }: { trayId: number; extruderId?: number }) =>
      api.loadAmsTray(printer.id, trayId, extruderId),
    onSuccess: (data) => {
      setFeedDirectionRequest(null);
      showToast(data.message || t('printers.toast.loadInitiated'));
    },
    onError: (error: Error) => {
      setFeedDirectionRequest(null);
      showToast(error.message || t('printers.toast.failedToLoad'), 'error');
    },
  });

  const unloadAmsMutation = useMutation({
    mutationFn: ({ trayId }: { trayId?: number }) => api.unloadAms(printer.id, trayId),
    onSuccess: (data, { trayId }) => {
      // H3C: the AMS 3H can't rewind. The printer cuts the filament and pulls it
      // out of the hotend, then waits for it to be pulled back by hand.
      const ams3hSlot = trayId !== undefined ? locateTray(trayLayout, trayId) : null;
      if (ams3hSlot && isAms3hUnit(status?.ams?.find((unit) => unit.id === ams3hSlot[0]))) {
        showToast(t('printers.toast.unloadAms3h', { n: ams3hSlot[1] + 1 }), 'warning');
        return;
      }
      showToast(data.message || t('printers.toast.unloadInitiated'));
    },
    onError: (error: Error) => {
      showToast(error.message || t('printers.toast.failedToUnload'), 'error');
    },
  });

  // H3C / P3C: every loaded rack AMS slot in one command (#3531, #3737).
  // The variable is the unit's name, for the toast only.
  const unloadAllAmsMutation = useMutation<Awaited<ReturnType<typeof api.unloadAllAms>>, Error, string>({
    mutationFn: () => api.unloadAllAms(printer.id),
    onSuccess: (_data, unit) => showToast(t('printers.toast.unloadAllAms3h', { unit }), 'warning'),
    onError: (error: Error) => {
      showToast(error.message || t('printers.toast.failedToUnload'), 'error');
    },
  });

  // Pending "which hotend?" question, non-null only while the dialog is open.
  // A Filament Track Switch makes both hotends reachable from every slot, so the
  // load command has to name one — see FeedDirectionModal.
  const [feedDirectionRequest, setFeedDirectionRequest] = useState<{
    trayId: number;
    amsId: number;
    slotId: number;
    slotLabel: string;
  } | null>(null);

  // Whether a load from this printer has to ask which hotend to feed.
  const ftsNeedsFeedDirection = Boolean(status?.fila_switch?.installed);

  const startAmsLoad = (amsId: number, slotId: number, trayId: number) => {
    // The external holder needs no question: its two tray ids name the side
    // outright (254 = Ext-L, 255 = Ext-R). A switch cannot be fitted alongside
    // it anyway — Bambu's own guidance is to remove the switch to print from an
    // external spool, because it would occupy an extruder channel permanently.
    // An AMS-HT behind the switch is asked like any AMS, as BambuStudio does.
    const isExternal = amsId === 255;
    if (!ftsNeedsFeedDirection || isExternal) {
      loadAmsTrayMutation.mutate({ trayId });
      return;
    }
    // Nothing can be routed until every AMS is bound to an inlet, so refuse up
    // front rather than sending a command the firmware will drop. BambuStudio
    // shows the same message and returns without publishing anything.
    if (!status?.fila_switch?.ready) {
      showToast(t('printers.ams.switchNotReady'), 'warning');
      return;
    }
    setFeedDirectionRequest({
      trayId,
      amsId,
      slotId,
      slotLabel: formatSlotLabel(amsId, slotId, false, false),
    });
  };

  // Plate references state
  const [plateReferences, setPlateReferences] = useState<{
    references: Array<{ index: number; label: string; timestamp: string; has_image: boolean; thumbnail_url: string; camera?: LiveviewCamera | null }>;
    max_references: number;
  } | null>(null);
  const [editingRefLabel, setEditingRefLabel] = useState<{ index: number; label: string } | null>(null);

  // References are kept per camera and the check compares only against the live one's (#3870);
  // untagged references are the chamber's. Whether that applies is the check's answer: it
  // names the camera it used, or null when it read one camera (a single or external one; an
  // external camera saved without a type is external to the live view but not to the check).
  // Until a check has answered, the live view's rule: two cameras, no external one.
  const plateCamerasApply =
    plateCheckResult?.camera !== undefined
      ? plateCheckResult.camera !== null
      : !hasExternalCamera(printer) && (status?.cameras?.length ?? 0) > 1;
  // The camera new references come from: the one live now, which a switch since the check changes.
  const plateRefCamera: LiveviewCamera | null = plateCamerasApply
    ? (status?.active_camera ?? plateCheckResult?.camera ?? 'chamber')
    : null;
  // The camera the shown check read (the header badge, the detection area).
  const plateCheckCamera: LiveviewCamera | null = plateRefCamera && (plateCheckResult?.camera ?? plateRefCamera);

  // Each camera has its own detection area (#3870): the one of the camera the shown check read,
  // which was live then. The editor keeps the camera it started with.
  const roiCamera: LiveviewCamera | null = editingRoi ? editingRoiCamera : plateCheckCamera;

  // References of the live camera: the check compares only against these, while the slot cap is shared.
  const plateRefLiveCount = plateRefCamera
    ? (plateReferences?.references ?? []).filter((r) => (r.camera ?? 'chamber') === plateRefCamera).length
    : 0;

  // Beside Saved References, where Add Reference adds to (#3870): which camera a new one
  // comes from, and that the slots are shared.
  const plateRefHint = plateRefCamera && (
    <p className="mt-2 text-xs text-bambu-gray">
      {t('printers.plateDetection.referenceCameraHint', { camera: t(`camera.switch.names.${plateRefCamera}`), count: plateRefLiveCount })}{' '}
      {t('printers.plateDetection.referenceSlotsShared', { count: plateReferences?.max_references ?? 5 })}
    </p>
  );

  // Fetch plate references
  const fetchPlateReferences = async () => {
    try {
      const data = await api.getPlateReferences(printer.id);
      setPlateReferences(data);
    } catch {
      // Ignore errors - references will show as empty
    }
  };

  // Toggle plate detection enabled/disabled
  const handleTogglePlateDetection = () => {
    plateDetectionMutation.mutate(!printer.plate_detection_enabled);
  };

  // Open plate detection management modal (for calibration/references)
  const handleOpenPlateManagement = async () => {
    setIsCheckingPlate(true);
    setPlateCheckResult(null);

    // Auto-turn on light if it's off
    const lightWasOff = status?.chamber_light === false;
    setPlateCheckLightWasOff(lightWasOff);
    if (lightWasOff) {
      await api.setChamberLight(printer.id, true);
      // Wait for light to physically turn on and camera to adjust exposure
      // (MQTT command is async, light takes ~1s to turn on, camera needs time to adjust)
      await new Promise(resolve => setTimeout(resolve, 2500));
    }

    try {
      const result = await api.checkPlateEmpty(printer.id, { includeDebugImage: true });
      setPlateCheckResult(result);
      fetchPlateReferences();
    } catch (error) {
      showToast(error instanceof Error ? error.message : t('printers.toast.failedToCheckPlate'), 'error');
      // Restore light if check failed
      if (lightWasOff) {
        await api.setChamberLight(printer.id, false);
        setPlateCheckLightWasOff(false);
      }
    } finally {
      setIsCheckingPlate(false);
    }
  };

  // Close plate check modal and restore light state
  const closePlateCheckModal = useCallback(async () => {
    setPlateCheckResult(null);
    // Restore light to original state if we turned it on
    if (plateCheckLightWasOff) {
      await api.setChamberLight(printer.id, false);
      setPlateCheckLightWasOff(false);
    }
  }, [plateCheckLightWasOff, printer.id]);

  // Calibrate plate detection handler
  const handleCalibratePlate = async (label?: string) => {
    setIsCalibrating(true);
    try {
      const result = await api.calibratePlateDetection(printer.id, { label });
      if (result.success) {
        showToast(result.message || t('printers.toast.calibrationSaved'), 'success');
        // Refresh references and re-check
        fetchPlateReferences();
        const checkResult = await api.checkPlateEmpty(printer.id, { includeDebugImage: true });
        setPlateCheckResult(checkResult);
      } else {
        showToast(result.message || t('printers.toast.calibrationFailed'), 'error');
      }
    } catch (error) {
      showToast(error instanceof Error ? error.message : t('printers.toast.calibrationFailed'), 'error');
    } finally {
      setIsCalibrating(false);
    }
  };

  // Update reference label
  const handleUpdateRefLabel = async (index: number, label: string) => {
    try {
      await api.updatePlateReferenceLabel(printer.id, index, label);
      setEditingRefLabel(null);
      fetchPlateReferences();
    } catch (error) {
      showToast(error instanceof Error ? error.message : t('printers.toast.failedToUpdateLabel'), 'error');
    }
  };

  // Delete reference
  const handleDeleteRef = async (index: number) => {
    try {
      await api.deletePlateReference(printer.id, index);
      showToast(t('printers.toast.referenceDeleted'), 'success');
      fetchPlateReferences();
      // Re-check to update counts
      const checkResult = await api.checkPlateEmpty(printer.id, { includeDebugImage: true });
      setPlateCheckResult(checkResult);
    } catch (error) {
      showToast(error instanceof Error ? error.message : t('printers.toast.failedToDeleteReference'), 'error');
    }
  };

  // Save ROI settings
  const handleSaveRoi = async () => {
    if (!editingRoi) return;
    setIsSavingRoi(true);
    try {
      const saved = await api.updatePrinter(
        printer.id,
        editingRoiCamera === 'birdseye' ? { plate_detection_roi_birdseye: editingRoi } : { plate_detection_roi: editingRoi },
      );
      // The modal reads the printer's areas (a BirdsEye one never saved says so, #3870):
      // written before the refetch, so it never shows the old state meanwhile.
      queryClient.setQueryData<Printer[]>(['printers'], (old) =>
        old?.map((p) =>
          p.id === saved.id
            ? { ...p, plate_detection_roi: saved.plate_detection_roi, plate_detection_roi_birdseye: saved.plate_detection_roi_birdseye }
            : p,
        ),
      );
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      showToast(t('printers.toast.detectionAreaSaved'), 'success');
      setEditingRoi(null);
      // Re-check to see new ROI in action
      const checkResult = await api.checkPlateEmpty(printer.id, { includeDebugImage: true });
      setPlateCheckResult(checkResult);
    } catch (error) {
      showToast(error instanceof Error ? error.message : t('printers.toast.failedToSaveDetectionArea'), 'error');
    } finally {
      setIsSavingRoi(false);
    }
  };

  // Close plate check modal on Escape key. A layout effect, so the listener
  // that knows about the result is in place as soon as the modal is shown: an
  // Escape pressed before a passive effect ran met the listener from before,
  // which ignored it.
  useLayoutEffect(() => {
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && plateCheckResult) {
        closePlateCheckModal();
      }
    };
    window.addEventListener('keydown', handleEscape);
    return () => window.removeEventListener('keydown', handleEscape);
  }, [plateCheckResult, closePlateCheckModal]);

  // Watch ams_status_main to detect when RFID read completes
  // ams_status_main: 0=idle, 2=rfid_identifying
  const deferredClearRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!refreshingSlot) return;

    const amsStatus = status?.ams_status_main ?? 0;

    // Track when we see non-idle state (printer is working)
    if (amsStatus !== 0) {
      seenBusyStateRef.current = true;
      // Cancel any deferred clear since we're back to busy
      if (deferredClearRef.current) {
        clearTimeout(deferredClearRef.current);
        deferredClearRef.current = null;
      }
    }

    // When we've seen busy and now idle, clear (with min time check)
    if (seenBusyStateRef.current && amsStatus === 0) {
      if (minTimePassedRef.current) {
        // Min time passed - clear now
        if (refreshTimeoutRef.current) {
          clearTimeout(refreshTimeoutRef.current);
        }
        setRefreshingSlot(null);
      } else {
        // Schedule clear after min time (2 seconds from start)
        if (!deferredClearRef.current) {
          deferredClearRef.current = setTimeout(() => {
            if (refreshTimeoutRef.current) {
              clearTimeout(refreshTimeoutRef.current);
            }
            setRefreshingSlot(null);
          }, 2000);
        }
      }
    }

    return () => {
      if (deferredClearRef.current) {
        clearTimeout(deferredClearRef.current);
      }
    };
  }, [status?.ams_status_main, refreshingSlot]);

  // Above the button when it fits, below it when not, and pinned to the
  // window (scrolling) when neither side has room.
  useLayoutEffect(() => {
    if (!showMenu) {
      setActionsMenuPos(null);
      return;
    }
    const anchor = printerActionsMenuRef.current?.getBoundingClientRect();
    const panel = printerActionsPanelRef.current;
    if (!anchor || !panel) return;
    const margin = 8;
    const gap = 8;
    const height = panel.offsetHeight;
    const left = Math.max(margin, Math.min(anchor.left, window.innerWidth - panel.offsetWidth - margin));
    if (anchor.top - gap - height >= margin) {
      setActionsMenuPos({ left, top: anchor.top - gap - height });
    } else if (anchor.bottom + gap + height <= window.innerHeight - margin) {
      setActionsMenuPos({ left, top: anchor.bottom + gap });
    } else {
      setActionsMenuPos({ left, top: margin, maxHeight: window.innerHeight - 2 * margin });
    }
  }, [showMenu]);

  useEffect(() => {
    if (!showMenu) return;

    const handleClickOutside = (event: MouseEvent) => {
      const target = event.target as Node;
      if (!printerActionsMenuRef.current?.contains(target) && !printerActionsPanelRef.current?.contains(target)) {
        setShowMenu(false);
      }
    };
    // A fixed menu would stay put while its button moves away.
    const handleScroll = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Node) || !printerActionsPanelRef.current?.contains(target)) setShowMenu(false);
    };
    const handleResize = () => setShowMenu(false);

    document.addEventListener('mousedown', handleClickOutside);
    window.addEventListener('scroll', handleScroll, true);
    window.addEventListener('resize', handleResize);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      window.removeEventListener('scroll', handleScroll, true);
      window.removeEventListener('resize', handleResize);
    };
  }, [showMenu]);

  if (shouldHide) {
    return null;
  }

  // Size-based styling helpers
  // Body type and icon scale (#1848). S/M/L/XL already scaled the card's
  // width, its thumbnail and the printer name, but every label inside the
  // body was pinned at 8-11px, so an XL card showed the same tiny text as an
  // S one -- the disparity was worst exactly where someone asking for more
  // room ends up. These custom properties carry the scaled sizes into the
  // card's subtree. S and M are deliberately 1.0: nobody's card changes
  // unless they reach for a size that is already asking for more space.
  // Plain computation rather than useMemo: this sits after the card's early
  // returns, where a hook would break the rules-of-hooks ordering, and
  // building ten strings per render costs nothing.
  const cardScaleStyle = buildCardScaleStyle(cardSize);

  const getImageSize = () => {
    switch (cardSize) {
      case 1: return 'w-10 h-10';
      case 2: return 'w-14 h-14';
      case 3: return 'w-16 h-16';
      case 4: return 'w-20 h-20';
      default: return 'w-14 h-14';
    }
  };
  const getTitleSize = () => {
    switch (cardSize) {
      case 1: return 'text-base truncate';
      case 2: return 'text-lg';
      case 3: return 'text-xl';
      case 4: return 'text-2xl';
      default: return 'text-lg';
    }
  };
  const getSpacing = () => {
    switch (cardSize) {
      case 1: return 'mb-2';
      case 2: return 'mb-4';
      case 3: return 'mb-5';
      case 4: return 'mb-6';
      default: return 'mb-4';
    }
  };

  // A dropped file always becomes a queue item, so a printer that is busy,
  // offline or mid-drying is no reason to refuse the drop — it only means the
  // item waits its turn instead of starting now (#2849). Rejecting RUNNING /
  // PAUSE / disconnected sent people to the File Manager to do by hand exactly
  // what this would have done for them.
  //
  // What remains is what the flow actually performs: upload the file, then
  // create a queue item. It never touches printers:control, which is what this
  // used to check — so someone holding that but neither of these had the file
  // uploaded and then rejected by the queue, leaving it stranded. The Print
  // button below has always checked this pair.
  const canDrop = hasPermission('library:upload') && hasPermission('queue:create');
  // Direct Print removes its upload from the library once it prints (#3880), which the queue
  // only accepts from someone who may delete the file. The upload is theirs, so delete_own
  // is enough; without either the job is queued as before and the file stays.
  const canCleanupDirectPrint = hasAnyPermission('library:delete_own', 'library:delete_all');

  // Drives the wording alone. Shared with the PrintModal so the card's promise
  // and the modal's own "will start later" toast cannot disagree.
  const dropWouldQueue = !isPrinterCurrentlyDispatchable(status);

  const handleCardDragEnter = (e: React.DragEvent) => {
    e.preventDefault();
    dragCounterRef.current++;
    if (dragCounterRef.current === 1) setIsDraggingFile(true);
  };

  const handleCardDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = canDrop ? 'copy' : 'none';
  };

  const handleCardDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    dragCounterRef.current--;
    if (dragCounterRef.current === 0) setIsDraggingFile(false);
  };

  const handleCardDrop = async (e: React.DragEvent) => {
    e.preventDefault();
    dragCounterRef.current = 0;
    setIsDraggingFile(false);

    if (!canDrop) return;

    const droppedFiles = Array.from(e.dataTransfer.files);
    const file = droppedFiles[0];
    if (!file) return;

    // Sliced files only. A plain .3mf can be sliced too (a Studio plate
    // export), which only its content tells — checked after the upload.
    if (!mayBeSlicedFileName(file.name)) {
      showToast(t('printers.dropNotPrintable'), 'error');
      return;
    }

    setIsDropUploading(true);
    try {
      const result = await api.uploadLibraryFile(file, null);
      if (!isSlicedLibraryFile(result)) {
        await api.deleteLibraryFile(result.id).catch(() => {});
        showToast(t('printers.dropNotSliced'), 'error');
        return;
      }

      // Check printer compatibility if sliced_for_model is available in metadata
      const slicedFor = (result.metadata as Record<string, unknown>)?.sliced_for_model as string | undefined;
      const printerModel = mapModelCode(printer.model);
      if (slicedFor && printerModel && slicedFor.toLowerCase() !== printerModel.toLowerCase()) {
        await api.deleteLibraryFile(result.id).catch(() => {});
        showToast(
          t('printers.incompatibleFile', 'This file was sliced for {{slicedFor}}, but this printer is a {{printerModel}}', { slicedFor, printerModel }),
          'error'
        );
        return;
      }

      setPrintAfterUpload({ id: result.id, filename: result.filename });
    } catch {
      showToast(t('common.uploadFailed', 'Upload failed'), 'error');
    } finally {
      setIsDropUploading(false);
    }
  };

  const handleCardClick = (e: React.MouseEvent) => {
    if (viewMode !== 'compact' || selectionMode) return;
    const target = e.target as HTMLElement;
    if (target.closest('button, a, input, select, textarea, [role="button"]')) return;
    onOpenCompactCard?.(printer.id);
  };

  const footerActionButtonClass = '!h-8 !min-h-8 !px-2 !py-0';
  const footerIconButtonClass = '!h-8 !min-h-8 !w-8 !px-0 !py-0';

  // Opening a camera in a given mode, without touching which mode is remembered
  // -- the split button's two halves want the same action but disagree about
  // whether the choice was deliberate enough to keep.
  const webApp = isStandaloneWebApp();
  const openCameraIn = (mode: CameraViewMode) => {
    if (mode === 'embedded' && onOpenEmbeddedCamera) {
      onOpenEmbeddedCamera(printer.id, printer.name);
    } else {
      openCameraWindow(printer.id);
    }
  };

  // Picking a mode both opens the camera that way and makes it the mode the
  // plain icon uses from now on. A menu that only changed a preference would
  // leave the user with a second click to do the thing they already asked for.
  const cameraViewModeMenuItems: ContextMenuItem[] = (
    [
      {
        mode: 'window' as const,
        icon: <ExternalLink className="w-4 h-4" />,
        label: t('settings.newWindow'),
        title: t('settings.cameraWindowDescription'),
      },
      {
        mode: 'embedded' as const,
        icon: <PictureInPicture2 className="w-4 h-4" />,
        label: t('settings.embeddedOverlay'),
        title: t('settings.cameraOverlayDescription'),
      },
    ]
  ).map(({ mode, icon, label, title }) => ({
    icon,
    // The remembered mode is marked in the label itself: the icon slot already
    // carries the mode's own icon, and a separate tick column would push both
    // entries out of line with every other card menu.
    label: mode === cameraViewMode ? `${label} ✓` : label,
    title,
    onClick: () => {
      onSelectCameraViewMode?.(mode);
      openCameraIn(mode);
    },
  }));
  const renderAmsSlotActions = ({
    amsId,
    slotId,
    loadTrayId,
    isRefreshing,
    includeRfid = true,
  }: {
    amsId: number;
    slotId: number;
    loadTrayId: number;
    isRefreshing?: boolean;
    includeRfid?: boolean;
  }) => {
    const printerBusy = status?.state === 'RUNNING';

    return (
      <>
        {includeRfid && (
          <button
            className={`w-full px-2 py-1.5 text-left text-xs flex items-center gap-2 rounded transition-colors ${
              hasPermission('printers:ams_rfid')
                ? 'text-white hover:bg-bambu-dark-tertiary'
                : 'text-bambu-gray/50 cursor-not-allowed'
            }`}
            onClick={(e) => {
              e.stopPropagation();
              if (printerBusy || !hasPermission('printers:ams_rfid')) return;
              refreshAmsSlotMutation.mutate({ amsId, slotId });
            }}
            disabled={printerBusy || isRefreshing || !hasPermission('printers:ams_rfid')}
            title={printerBusy ? t('printers.bedJog.disabledWhilePrinting') : !hasPermission('printers:ams_rfid') ? t('printers.permission.noAmsRfid') : undefined}
          >
            <RefreshCw className={`w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] ${isRefreshing ? 'animate-spin' : ''}`} />
            {t('printers.rfid.reread')}
          </button>
        )}
        <button
          className={`w-full px-2 py-1.5 text-left text-xs flex items-center gap-2 rounded transition-colors ${
            hasPermission('printers:control')
              ? 'text-white hover:bg-bambu-dark-tertiary'
              : 'text-bambu-gray/50 cursor-not-allowed'
          }`}
          onClick={(e) => {
            e.stopPropagation();
            if (printerBusy || !hasPermission('printers:control')) return;
            startAmsLoad(amsId, slotId, loadTrayId);
          }}
          disabled={printerBusy || !hasPermission('printers:control')}
          title={printerBusy ? t('printers.bedJog.disabledWhilePrinting') : !hasPermission('printers:control') ? t('printers.permission.noControl') : undefined}
        >
          <LogIn className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
          {t('printers.ams.load')}
        </button>
        <button
          className={`w-full px-2 py-1.5 text-left text-xs flex items-center gap-2 rounded transition-colors ${
            hasPermission('printers:control')
              ? 'text-white hover:bg-bambu-dark-tertiary'
              : 'text-bambu-gray/50 cursor-not-allowed'
          }`}
          onClick={(e) => {
            e.stopPropagation();
            if (printerBusy || !hasPermission('printers:control')) return;
            unloadAmsMutation.mutate({ trayId: loadTrayId });
          }}
          disabled={printerBusy || !hasPermission('printers:control')}
          title={printerBusy ? t('printers.bedJog.disabledWhilePrinting') : !hasPermission('printers:control') ? t('printers.permission.noControl') : undefined}
        >
          <LogOut className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
          {t('printers.ams.unload')}
        </button>
      </>
    );
  };

  const printerActionsMenu = (
    <div ref={printerActionsMenuRef} className="relative flex-shrink-0">
      <Button
        variant="secondary"
        size="sm"
        onClick={() => setShowMenu(!showMenu)}
        title={t('common.more', 'More')}
        className={footerIconButtonClass}
      >
        <MoreVertical className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
      </Button>
      {showMenu && createPortal(
        <div
          ref={printerActionsPanelRef}
          data-testid="printer-actions-menu"
          className="fixed w-48 overflow-y-auto bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-lg z-50"
          style={{
            ...cardScaleStyle,
            left: actionsMenuPos?.left ?? 0,
            top: actionsMenuPos?.top ?? 0,
            maxHeight: actionsMenuPos?.maxHeight,
            visibility: actionsMenuPos ? 'visible' : 'hidden',
          }}
        >
          <button
            className={`w-full px-4 py-2 text-left text-sm flex items-center gap-2 ${
              hasPermission('printers:update')
                ? 'hover:bg-bambu-dark-tertiary'
                : 'opacity-50 cursor-not-allowed'
            }`}
            onClick={() => {
              if (!hasPermission('printers:update')) return;
              setShowEditModal(true);
              setShowMenu(false);
            }}
            title={!hasPermission('printers:update') ? t('printers.permission.noEdit') : undefined}
          >
            <Pencil className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('common.edit')}
          </button>
          <button
            className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2"
            onClick={() => {
              setShowPrinterInfo(true);
              setShowMenu(false);
            }}
          >
            <Info className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('printers.printerInformation')}
          </button>
          {authEnabled && isAdmin && (
            <button
              className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2"
              onClick={() => {
                setShowMenu(false);
                navigate(`/settings?tab=users&sub=printer-access&view=printers&printer=${printer.id}`);
              }}
            >
              <KeyRound className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
              {t('printerAccess.whoHasAccess')}
            </button>
          )}
          {/* Maintenance Mode toggle (#1476) — leverages backend is_active flag */}
          <button
            className={`w-full px-4 py-2 text-left text-sm flex items-center gap-2 ${
              hasPermission('printers:update')
                ? 'hover:bg-bambu-dark-tertiary'
                : 'opacity-50 cursor-not-allowed'
            }`}
            disabled={maintenanceMutation.isPending || !hasPermission('printers:update')}
            onClick={() => {
              if (!hasPermission('printers:update')) return;
              setShowMenu(false);
              if (printer.is_active !== false) {
                handleEnterMaintenance();
              } else {
                maintenanceMutation.mutate({ isActive: true });
              }
            }}
            title={!hasPermission('printers:update') ? t('printers.permission.noEdit') : undefined}
          >
            <Wrench className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {printer.is_active !== false
              ? t('printers.maintenance.menuEnter')
              : t('printers.maintenance.menuExit')}
          </button>
          <button
            className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2"
            onClick={() => {
              connectMutation.mutate();
              setShowMenu(false);
            }}
          >
            <RefreshCw className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('printers.reconnect')}
          </button>
          <button
            className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2 disabled:opacity-50"
            disabled={forceRefreshMutation.isPending}
            onClick={() => {
              forceRefreshMutation.mutate();
              setShowMenu(false);
            }}
          >
            <RotateCw className={`w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] ${forceRefreshMutation.isPending ? 'animate-spin' : ''}`} />
            {t('printers.forceRefresh')}
          </button>
          <button
            className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2"
            onClick={() => {
              setShowMQTTDebug(true);
              setShowMenu(false);
            }}
          >
            <Terminal className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('printers.mqttDebug')}
          </button>
          <button
            className="w-full px-4 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex items-center gap-2"
            onClick={() => {
              setShowDiagnostic(true);
              setShowMenu(false);
            }}
          >
            <Stethoscope className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('diagnostic.runButton')}
          </button>
          <button
            className={`w-full px-4 py-2 text-left text-sm flex items-center gap-2 ${
              hasPermission('printers:delete')
                ? 'text-red-700 dark:text-red-400 hover:bg-bambu-dark-tertiary'
                : 'text-red-700/50 dark:text-red-400/50 cursor-not-allowed'
            }`}
            onClick={() => {
              if (!hasPermission('printers:delete')) return;
              setShowDeleteConfirm(true);
              setShowMenu(false);
            }}
            title={!hasPermission('printers:delete') ? t('printers.permission.noDelete') : undefined}
          >
            <Trash2 className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
            {t('common.delete')}
          </button>
        </div>,
        document.body,
      )}
    </div>
  );

  // The drying popover's slot tiles (#3892): the slots the unit's dryer heats
  // (an AMS 3H's two dryer slots, every slot of an AMS 2 Pro or AMS HT), each
  // with the inventory spool assigned to it and that spool's last drying. With
  // `assignable`, a tile opens the same assign dialog as the slot on the card.
  const buildDryerTiles = (ams: AMSUnit, plan: DryingPlan | undefined, assignable: boolean): DryerTile[] => {
    const isHt = isAmsHtUnit(ams.id);
    const rack = isAms3hUnit(ams) || isAms3pUnit(ams);
    const slots = isHt
      ? [ams.tray[0]?.id ?? 0]
      : isAms3hUnit(ams)
        ? (ams.dryer_slots ?? [])
        : Array.from({ length: amsUnitSlotCount(ams) }, (_, slotIdx) => slotIdx);
    // Inventory is offered as on the card: Spoolman's while it is connected and
    // loaded, the built-in one when Spoolman is off; neither while it is down (#3430).
    const inventoryReady = spoolmanEnabled ? !spoolmanLoading : !spoolmanModeOn;
    return [...slots].sort((a, b) => a - b).map((slot) => {
      const slotTray = isHt ? ams.tray[0] : trayForSlot(ams.tray, slot);
      // Filament fed through the hotend's bypass inlet (soft TPU): the slot
      // reports empty and the filament is on the hotend's external input, which
      // the card shows on the slot (#3927). The drying plan dries it as this
      // slot's spool, so the row shows it, and acts on the input as the card does.
      const bypassTray = rack && getEmptySlotKind(slotTray) === 'physical' ? rackExternalForSlot(status?.vt_tray, slot) : undefined;
      const tray = bypassTray ?? slotTray;
      const assignAmsId = bypassTray ? EXTERNAL_AMS_ID : ams.id;
      const assignTrayId = bypassTray ? externalSlotIndex(bypassTray.id ?? 254) : slot;
      const material = tray?.tray_type || null;
      // The slot's assignment and spool, found as the card finds them
      // (slotSpoolForFill in Spoolman mode, onGetAssignment otherwise).
      const spoolmanAssignment = spoolmanEnabled
        ? spoolmanSlotAssignments?.find(a => a.printer_id === printer.id && a.ams_id === assignAmsId && a.tray_id === assignTrayId)
        : undefined;
      const inventoryAssignment = spoolmanEnabled ? undefined : onGetAssignment?.(printer.id, assignAmsId, assignTrayId);
      const assigned = !!(spoolmanAssignment ?? inventoryAssignment);
      const spool = spoolmanEnabled
        ? (spoolmanAssignment ? spoolmanSpools?.find(s => s.id === spoolmanAssignment.spoolman_spool_id) : undefined)
        : inventoryAssignment?.spool ?? undefined;
      // A spool put in without feeding its filament: the printer reports the
      // slot blank, the inventory says which spool is there, and the drying
      // plan counts it. The built-in inventory's assignment, or Spoolman's
      // slot row, which Spoolman keeps on a blank slot while the presence bit
      // says a spool is there. (onGetAssignment has no built-in rows in
      // Spoolman mode, connected or not, #3430.)
      const notLoaded = !material && !!spool?.material;
      const colorName = material && tray?.tray_color ? getColorName(tray.tray_color, tray.tray_sub_brands, tray.tray_info_idx) : null;
      const planRow = plan?.trays.find(row => row.slot === slot);
      const planName = planRow?.name;
      const label = spool && (material || notLoaded)
        ? [spool.material, spool.subtype, spool.color_name].filter(Boolean).join(' ')
        : [tray?.tray_sub_brands || planName || material, colorName].filter(Boolean).join(' ');
      // The trayInfo the card's own assign buttons send for this slot.
      const slotPreset = slotPresets?.[bypassTray ? EXTERNAL_AMS_ID * 4 + assignTrayId : getGlobalTrayId(ams.id, slot, false, ams.ams_type)];
      const slotPresetName = slotPresetDescribesTray(slotPreset?.preset_id, tray?.tray_info_idx, slotPreset?.tray_info_idx)
        ? slotPreset?.preset_name
        : undefined;
      const cloudInfo = tray?.tray_info_idx ? filamentInfo?.[tray.tray_info_idx] : null;
      const profile = material
        ? slotPresetName || spool?.slicer_filament_name || cloudInfo?.name || tray?.tray_sub_brands || material
        : '';
      const location = bypassTray
        ? externalSlotName(externalSlots, bypassTray.id ?? 254) ?? rackExternalLabel(bypassTray.id ?? 254)
        : isHt
          ? getAmsLabel(ams.id)
          : t('configureAmsSlot.slotLabel', { ams: getAmsLabel(ams.id, ams.ams_type), slot: slot + 1 });
      // Assign where the card's slot offers it: on a loaded slot only while no
      // spool is assigned and the spool has no RFID tag (whose tag decides
      // which spool it is); on a blank slot only while it shows no assigned
      // spool. Elsewhere the card offers Unassign, and so does the row
      // (onUnassign): on a loaded slot for an assigned spool without an RFID
      // tag, on a blank slot for any assigned spool.
      const canEdit = assignable && inventoryReady && hasPermission('inventory:update');
      const canAssign = canEdit && (material ? !assigned && !isBambuLabSpool(tray) : !spool);
      const mayUnassign = material ? !isBambuLabSpool(tray) : notLoaded;
      const unassign = canEdit && mayUnassign
        ? spoolmanEnabled
          ? (spool ? () => onUnassignSpoolmanSpool?.(spool.id) : undefined)
          : (inventoryAssignment ? () => onUnassignSpool?.(printer.id, assignAmsId, assignTrayId) : undefined)
        : undefined;
      // The button goes with the assignment: focus moves to the popover, or it
      // would fall to the page behind it.
      const onUnassign = unassign && (() => {
        dryingPopoverRef.current?.focus({ preventScroll: true });
        unassign();
      });
      return {
        slot,
        material: notLoaded ? spool!.material : material,
        colorHex: material ? tray?.tray_color || null : notLoaded ? spool!.rgba || null : null,
        colorName: notLoaded ? spool!.color_name || null : colorName,
        label: label || material || '',
        emptyKind: material || notLoaded ? null : getEmptySlotKind(tray),
        notLoaded,
        bypass: !!bypassTray,
        lastDried: spool?.last_dried_at
          ? { at: spool.last_dried_at, temp: spool.last_dried_temp ?? null, hours: spool.last_dried_hours ?? null }
          : null,
        // The temperature this spool alone would get; undefined without a plan.
        planTemp: plan && plan.temp != null ? planRow?.temp ?? null : undefined,
        onAssign: canAssign
          ? () => setAssignSpoolModal({
              printerId: printer.id,
              amsId: assignAmsId,
              trayId: assignTrayId,
              trayInfo: material
                ? { type: material, material, profile, color: tray?.tray_color || '', location }
                : { type: '', material: undefined, profile: '', color: '', location, emptyKind: getEmptySlotKind(tray) },
            })
          : undefined,
        onUnassign,
        unassigning: unassigningSpool,
      };
    });
  };

  return (
    <Card
      id={`printer-card-${printer.id}`}
      className={`relative flex h-full flex-col ${isSelected ? 'ring-2 ring-bambu-green' : ''} `}
      style={cardScaleStyle}
      // Card adds the pointer cursor whenever it has an onClick, and the click
      // only does something in compact view or selection mode.
      onClick={selectionMode || viewMode === 'compact' ? handleCardClick : undefined}
      onDragEnter={handleCardDragEnter}
      onDragOver={handleCardDragOver}
      onDragLeave={handleCardDragLeave}
      onDrop={handleCardDrop}
    >
      {/* Selection mode click overlay — captures all clicks, preventing nested interactions */}
      {selectionMode && (
        <div
          className="absolute inset-0 z-20 flex items-start p-2"
          onClick={(e) => { e.stopPropagation(); onToggleSelect?.(printer.id); }}
        >
          {isSelected ? (
            <CheckSquare className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-bambu-green" />
          ) : (
            <Square className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-bambu-gray" />
          )}
        </div>
      )}
      {/* Drop zone overlay */}
      {(isDraggingFile || isDropUploading) && (
        <div
          className={`absolute inset-0 z-10 rounded-xl border-2 border-dashed flex items-center justify-center transition-colors ${
            isDropUploading
              ? 'bg-bambu-green/10 border-bambu-green/50'
              : canDrop
                ? 'bg-bambu-green/10 border-bambu-green'
                : 'bg-red-50 dark:bg-red-500/10 border-red-300 dark:border-red-500/50'
          }`}
        >
          <div className="text-center">
            {isDropUploading ? (
              <>
                <Loader2 className="w-8 h-8 mx-auto mb-2 text-bambu-green animate-spin" />
                <p className="text-sm font-medium text-bambu-green">{t('common.uploading', 'Uploading...')}</p>
              </>
            ) : canDrop ? (
              <>
                <PrinterIcon className="w-8 h-8 mx-auto mb-2 text-bambu-green" />
                <p className="text-sm font-medium text-bambu-green">
                  {dropWouldQueue ? t('printers.dropToQueue') : t('printers.dropToPrint')}
                </p>
              </>
            ) : (
              <>
                <X className="w-8 h-8 mx-auto mb-2 text-red-600 dark:text-red-400" />
                <p className="text-sm font-medium text-red-700 dark:text-red-400">
                  {!hasPermission('library:upload')
                    ? t('fileManager.noPermissionUpload')
                    : t('fileManager.noPermissionAddToQueue')}
                </p>
              </>
            )}
          </div>
        </div>
      )}
      <CardContent className={`${cardSize >= 3 ? 'p-5' : ''} flex flex-1 flex-col`}>
        {/* Header */}
        <div className={getSpacing()}>
          {/* Top row: Image, Name, Menu */}
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-3 min-w-0 flex-1">
              {/* Printer Model Image */}
              <img
                src={getPrinterImage(printer.model)}
                alt={printer.model || t('common.printer')}
                className={`object-contain rounded-lg flex-shrink-0 ${getImageSize()}`}
              />
              <div className="min-w-0 flex-1">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <h3 className={`font-semibold text-white ${getTitleSize()}`}>{printer.name}</h3>
                    {/* Connection indicator dot for compact mode */}
                    {viewMode === 'compact' && (() => {
                      const hmsErrors = status?.connected && status.hms_errors ? filterKnownHMSErrors(status.hms_errors) : [];
                      const hasSevere = hmsErrors.some(isSevereHMSError);
                      const hasWarning = hmsErrors.length > 0;
                      const pipColor = connectionState === 'pending' || connectionState === 'unavailable'
                        ? 'bg-bambu-gray'
                        : !status?.connected
                        ? 'bg-status-error'
                        : hasSevere
                          ? 'bg-status-error'
                          : hasWarning
                            ? 'bg-status-warning'
                            : 'bg-status-ok';
                      const pipTitle = connectionState === 'pending'
                        ? t('printers.connection.pending')
                        : connectionState === 'unavailable'
                        ? t('printers.connection.unavailable')
                        : !status?.connected
                        ? t('printers.connection.offline')
                        : hasWarning
                          ? `${hmsErrors.length} HMS ${hmsErrors.length === 1 ? 'error' : 'errors'}`
                          : t('printers.connection.connected');
                      return (
                        <div
                          className={`w-[var(--pc-i2,0.5rem)] h-[var(--pc-i2,0.5rem)] rounded-full flex-shrink-0 ${pipColor}`}
                          title={pipTitle}
                        />
                      );
                    })()}
                  </div>
                  {viewMode === 'compact' && plateChangerChip(true)}
                  {viewMode === 'compact' && showClearPlateButton && (
                    <button
                      type="button"
                      onClick={() => clearPlateMutation.mutate()}
                      disabled={clearPlateMutation.isPending || !hasPermission('printers:clear_plate')}
                      aria-label={t('printers.plateStatus.markCleared')}
                      className="inline-flex h-5 w-5 flex-shrink-0 items-center justify-center rounded-md bg-yellow-100 dark:bg-yellow-500/20 border border-yellow-300 dark:border-yellow-400/40 text-yellow-700 dark:text-yellow-400 hover:bg-yellow-500/30 transition-colors disabled:opacity-50"
                      title={!hasPermission('printers:clear_plate') ? t('printers.permission.noControl') : t('printers.plateStatus.markCleared')}
                    >
                      {clearPlateMutation.isPending ? (
                        <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] animate-spin" />
                      ) : (
                        <PlateClearedIcon className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                      )}
                    </button>
                  )}
                </div>
                <p className="text-sm text-bambu-gray">
                  {printer.model || t('printers.unknownModel')}
                  {/* Nozzle Info - only in expanded. Every fitted size, not
                      just nozzles[0]: the array is indexed by extruder, so on a
                      dual-nozzle machine with two sizes fitted showing the
                      first entry alone named one hotend and implied it was the
                      whole printer. Deduplicated, so the usual matching pair
                      still reads as a single "0.4mm". */}
                  {viewMode === 'expanded' && installedNozzleDiameters(status).length > 0 && (
                    <span className="ml-1.5 text-bambu-gray" title={status?.nozzles?.[0]?.nozzle_type || t('printers.temperatures.nozzle')}>
                      • {installedNozzleDiameters(status).join(' / ')}mm
                    </span>
                  )}
                  {viewMode === 'expanded' && maintenanceInfo && maintenanceInfo.total_print_hours > 0 && (
                    <span className="ml-2 text-bambu-gray">
                      <Clock className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] inline-block mr-1" />
                      {Math.round(maintenanceInfo.total_print_hours)}h
                    </span>
                  )}
                </p>
              </div>
            </div>
          </div>

          {/* Badges row - only in expanded mode */}
          {viewMode === 'expanded' && (
            <div className="mt-2">
              <div className="flex flex-wrap items-center gap-2">
              {/* Connection status badge (or Maintenance pill when out of service).
                  Defensive: only swap when is_active is EXPLICITLY false. An
                  undefined / missing field defaults to "active" so the regular
                  pill renders — matches the backend default and prevents test
                  fixtures (or stale clients) from accidentally tripping the
                  maintenance UI. */}
              {printer.is_active === false ? (
                <span
                  className="flex items-center gap-1.5 px-2 py-1 rounded-full text-xs bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400"
                  title={printer.maintenance_reason || t('printers.maintenance.subtitle')}
                >
                  <Wrench className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {t('printers.maintenance.pillLabel')}
                </span>
              ) : (
                <span
                  data-testid="printer-connection-badge"
                  data-connection={connectionState}
                  className={`flex items-center gap-1.5 px-2 py-1 rounded-full text-xs ${
                    connectionState === 'connected'
                      ? 'bg-status-ok/20 text-status-ok'
                      : connectionState === 'offline'
                        ? 'bg-status-error/20 text-status-error'
                        : 'bg-bambu-dark-tertiary text-bambu-gray'
                  }`}
                >
                  {connectionState === 'connected' ? (
                    <Link className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  ) : connectionState === 'pending' ? (
                    <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] animate-spin" />
                  ) : (
                    <Unlink className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  )}
                  {connectionState === 'connected'
                    ? t('printers.connection.connected')
                    : connectionState === 'offline'
                      ? t('printers.connection.offline')
                      : connectionState === 'pending'
                        ? t('printers.connection.pending')
                        : t('printers.connection.unavailable')}
                </span>
              )}
              {/* Run connection diagnostic — offered once the printer is known to be offline, NOT in maintenance */}
              {printer.is_active !== false && connectionState === 'offline' && (
                <button
                  onClick={() => setShowDiagnostic(true)}
                  className="flex items-center gap-1 px-2 py-1 rounded-full text-xs cursor-pointer bg-bambu-dark-tertiary text-bambu-gray hover:text-white transition-colors"
                  title={t('diagnostic.runButton')}
                >
                  <Stethoscope className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {t('diagnostic.runButton')}
                </button>
              )}
              {/* Network connection indicator */}
              {status?.connected && status?.wired_network && (
                <span
                  className="flex items-center gap-1 px-2 py-1 rounded-full text-xs bg-status-ok/20 text-status-ok"
                  title={t('printers.connection.ethernet', 'Ethernet')}
                >
                  <Cable className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {t('printers.connection.ethernet', 'Ethernet')}
                </span>
              )}
              {/* WiFi signal indicator */}
              {status?.connected && !status?.wired_network && wifiSignal != null && (
                <span
                  className={`flex items-center gap-1 px-2 py-1 rounded-full text-xs ${
                    wifiSignal >= -50
                      ? 'bg-status-ok/20 text-status-ok'
                      : wifiSignal >= -60
                      ? 'bg-status-ok/20 text-status-ok'
                      : wifiSignal >= -70
                      ? 'bg-status-warning/20 text-status-warning'
                      : wifiSignal >= -80
                      ? 'bg-orange-500/20 text-orange-600'
                      : 'bg-status-error/20 text-status-error'
                  }`}
                  title={t('printers.wifiTitle', { signal: wifiSignal, strength: t(getWifiStrength(wifiSignal).labelKey) })}
                >
                  <Signal className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {wifiSignal}dBm
                </span>
              )}
              {/* HMS Status Indicator */}
              {status?.connected && (() => {
                const knownErrors = status.hms_errors ? filterKnownHMSErrors(status.hms_errors) : [];
                return (
                  <button
                    onClick={() => setShowHMSModal(true)}
                    className={`flex items-center gap-1 px-2 py-1 rounded-full text-xs cursor-pointer hover:opacity-80 transition-opacity ${
                      knownErrors.length > 0
                        ? knownErrors.some(isSevereHMSError)
                          ? 'bg-status-error/20 text-status-error'
                          : 'bg-status-warning/20 text-status-warning'
                        : 'bg-status-ok/20 text-status-ok'
                    }`}
                    title={t('printers.clickToViewHmsErrors')}
                  >
                    <AlertTriangle className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                    {knownErrors.length > 0 ? knownErrors.length : t('printers.badgeOk')}
                  </button>
                );
              })()}
              {/* AI failure detection badge (#1546) — always shown while detection
                  is enabled for this printer, like the other health badges. Gray
                  "Idle" outside a monitored print, class-colored during one. */}
              {aiDetectionEnabled && (() => {
                const cls = aiDetectionClass(aiDetection);
                const colorClass =
                  cls === 'failure'
                    ? 'bg-status-error/20 text-status-error'
                    : cls === 'warning'
                      ? 'bg-status-warning/20 text-status-warning'
                      : cls === 'safe'
                        ? 'bg-status-ok/20 text-status-ok'
                        : cls === 'error'
                          ? 'bg-amber-500/20 text-amber-600 dark:text-amber-400'
                          : 'bg-bambu-dark-tertiary text-bambu-gray';
                // 'error' and 'unknown' have no score to quote — saying
                // "Safe (0.000)" for a print nothing is looking at is the
                // whole of #2952.
                const title =
                  cls === 'error'
                    ? t('printers.aiDetection.tooltipError', {
                        // A pause for the camera is worded here for every
                        // viewer; the backend's reason is English (#3870).
                        reason: isPausedForCamera(aiDetection)
                          ? t('printers.aiDetection.cameraNotLiveReason', {
                              camera: t(`camera.switch.names.${detectionCameras(printer.detection_camera).other}`),
                            })
                          : hasPermission('settings:read')
                            ? aiDetection?.error_code === OCTOEVERYWHERE_USAGE_LIMIT
                              ? t('octoeverywhere.limitReached')
                              : aiDetection?.error ?? t('printers.aiDetection.error')
                            : t('printers.aiDetection.error'),
                      })
                    : cls === 'unknown'
                      ? t('printers.aiDetection.tooltipUnknown')
                      : aiDetection
                        ? 'print_quality' in aiDetection
                          ? t('octoeverywhere.tooltipQuality', {
                              status: t(`printers.aiDetection.${cls}`),
                              quality: aiDetection.print_quality ?? '—',
                            })
                          : t('printers.aiDetection.tooltip', {
                              status: t(`printers.aiDetection.${cls}`),
                              score: aiDetection.score.toFixed(3),
                            })
                        : t('printers.aiDetection.tooltipIdle');
                // A pause for the camera keeps the detection icon and names its
                // subject: a bare "Paused" with a pause icon read as the print's
                // state, an amber Pause button below it (#3870).
                const pausedForCamera = isPausedForCamera(aiDetection);
                const Icon = cls === 'error' && !pausedForCamera ? EyeOff : ScanEye;
                return (
                  <button
                    onClick={() => setShowAiModal(true)}
                    className={`flex items-center gap-1 px-2 py-1 rounded-full text-xs cursor-pointer hover:opacity-80 transition-opacity ${colorClass}`}
                    title={title}
                  >
                    <Icon className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                    {/* M cards (S has no badge row) wrap the full label onto its own line. */}
                    {pausedForCamera && cardSize <= 2
                      ? t('printers.aiDetection.pausedShort')
                      : t(`printers.aiDetection.${aiDetectionLabel(aiDetection)}`)}
                  </button>
                );
              })()}
              {/* Maintenance Status Indicator */}
              {maintenanceInfo && (
                <button
                  onClick={() => navigate('/maintenance')}
                  className={`flex items-center gap-1 px-2 py-1 rounded-full text-xs cursor-pointer hover:opacity-80 transition-opacity ${
                    maintenanceInfo.due_count > 0
                      ? 'bg-status-error/20 text-status-error'
                      : maintenanceInfo.warning_count > 0
                      ? 'bg-status-warning/20 text-status-warning'
                      : 'bg-status-ok/20 text-status-ok'
                  }`}
                  title={
                    maintenanceInfo.due_count > 0 || maintenanceInfo.warning_count > 0
                      ? maintenanceInfo.due_count > 0 && maintenanceInfo.warning_count > 0
                        ? t('printers.maintenanceBadge.dueAndSoon', { due: maintenanceInfo.due_count, soon: maintenanceInfo.warning_count })
                        : maintenanceInfo.due_count > 0
                          ? t('printers.maintenanceBadge.due', { due: maintenanceInfo.due_count })
                          : t('printers.maintenanceBadge.soon', { soon: maintenanceInfo.warning_count })
                      : t('printers.maintenanceUpToDate')
                  }
                >
                  <Wrench className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {maintenanceInfo.due_count > 0 || maintenanceInfo.warning_count > 0
                    ? maintenanceInfo.due_count + maintenanceInfo.warning_count
                    : t('printers.badgeOk')}
                </button>
              )}
              {/* Queue Count Badge */}
              {queueCount > 0 && (
                <button
                  onClick={() => navigate('/queue')}
                  className="flex items-center gap-1 px-2 py-1 rounded-full text-xs bg-indigo-100 dark:bg-indigo-500/20 text-indigo-700 dark:text-indigo-400 hover:opacity-80 transition-opacity"
                  title={t('printers.queue.inQueue', { count: queueCount })}
                >
                  <Layers className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                  {queueCount}
                </button>
              )}
              {/* Plate changer count (#3575) */}
              {plateChangerChip(false)}
              {/* Firmware Version Badge */}
              {checkPrinterFirmware && firmwareInfo?.current_version && firmwareInfo?.latest_version ? (
                <button
                  onClick={() => setShowFirmwareModal(true)}
                  className={`flex items-center gap-1 px-2 py-1 rounded-full text-xs hover:opacity-80 transition-opacity ${
                    firmwareInfo.update_available
                      ? 'bg-orange-100 dark:bg-orange-500/20 text-orange-700 dark:text-orange-400'
                      : 'bg-status-ok/20 text-status-ok'
                  }`}
                  title={
                    firmwareInfo.update_available
                      ? t('printers.firmwareUpdateAvailable', { current: firmwareInfo.current_version, latest: firmwareInfo.latest_version })
                      : t('printers.firmwareUpToDate', { version: firmwareInfo.current_version })
                  }
                >
                  {firmwareInfo.update_available ? <Download className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <CheckCircle className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />}
                  {firmwareInfo.current_version}
                </button>
              ) : status?.firmware_version ? (
                <span className="flex items-center gap-1 px-2 py-1 rounded-full text-xs bg-bambu-dark-tertiary/50 text-bambu-gray">
                  {status.firmware_version}
                </span>
              ) : null}

              {/* Enclosure Door Badge — models with an actual door sensor.
                  P1S has an enclosure door but no sensor; P1P has no enclosure at all. */}
              {status?.connected && ['X1C', 'X1', 'X1E', 'X2D', 'P2S', 'H2D', 'H2D Pro', 'H2C', 'H2S', 'H3C', 'P3C'].includes(printer.model ?? '') && (
                <span
                  className={`flex items-center px-2 py-1 rounded-full text-xs ${
                    status.door_open
                      ? 'bg-yellow-100 dark:bg-yellow-500/20 text-yellow-700 dark:text-yellow-400'
                      : 'bg-status-ok/20 text-status-ok'
                  }`}
                  title={status.door_open ? t('printers.door.open') : t('printers.door.closed')}
                >
                  {status.door_open ? <DoorOpen className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <DoorClosed className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />}
                </span>
              )}
              </div>
            </div>
          )}
        </div>

        {/* Delete Confirmation */}
        {showDeleteConfirm && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
            <Card className="w-full max-w-md mx-4">
              <CardContent>
                <div className="flex items-start gap-3 mb-4">
                  <div className="p-2 rounded-full bg-red-100 dark:bg-red-500/20">
                    <AlertTriangle className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-red-600 dark:text-red-400" />
                  </div>
                  <div>
                    <h3 className="text-lg font-semibold text-white">{t('printers.confirm.deleteTitle')}</h3>
                    <p className="text-sm text-bambu-gray mt-1">
                      {t('printers.confirm.deleteMessage', { name: printer.name })}
                    </p>
                  </div>
                </div>

                <div className="bg-bambu-dark rounded-lg p-3 mb-4">
                  <label className="flex items-start gap-3 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={deleteArchives}
                      onChange={(e) => setDeleteArchives(e.target.checked)}
                      className="mt-0.5 w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] rounded border-bambu-gray bg-bambu-dark-secondary text-bambu-green focus:ring-bambu-green focus:ring-offset-0"
                    />
                    <div>
                      <span className="text-sm text-white">{t('printers.deleteArchives')}</span>
                      <p className="text-xs text-bambu-gray mt-0.5">
                        {deleteArchives
                          ? t('printers.confirm.deleteArchivesNote')
                          : t('printers.confirm.keepArchivesNote')}
                      </p>
                    </div>
                  </label>
                </div>

                <div className="flex justify-end gap-2">
                  <Button
                    variant="secondary"
                    onClick={() => {
                      setShowDeleteConfirm(false);
                      setDeleteArchives(true);
                    }}
                  >
                    {t('common.cancel')}
                  </Button>
                  <Button
                    variant="danger"
                    onClick={() => {
                      deleteMutation.mutate({ deleteArchives });
                      setShowDeleteConfirm(false);
                      setDeleteArchives(true);
                    }}
                  >
                    {t('common.delete')}
                  </Button>
                </div>
              </CardContent>
            </Card>
          </div>
        )}

        {/* Status — see the equivalent defensive `=== false` check on the
            header pill above for why this is not `!printer.is_active`. */}
        {printer.is_active === false ? (
          // Maintenance mode (#1476) — replaces the cover/progress container
          // so the card keeps the same height. Renders for both compact and
          // expanded view modes so the printer stays visible but plainly
          // out-of-service.
          <>
            {viewMode === 'compact' ? (
              <div
                className="mt-2 flex items-center gap-2 px-2 py-1.5 rounded-full bg-amber-50 dark:bg-amber-500/15 border border-amber-300 dark:border-amber-500/30"
                title={printer.maintenance_reason || undefined}
              >
                <Wrench className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-amber-600 dark:text-amber-400 shrink-0" />
                <span className="text-[length:var(--pc-t11,11px)] text-amber-700 dark:text-amber-400 font-medium truncate">
                  {t('printers.maintenance.pillLabel')}
                  {printer.maintenance_reason && `: ${printer.maintenance_reason}`}
                </span>
              </div>
            ) : (
              <>
                <div className="flex items-center gap-2 mb-2">
                  <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">
                    {t('printers.status.title', 'Status')}
                  </span>
                  <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                </div>
                <div className="p-3 bg-amber-50 dark:bg-amber-500/10 border border-amber-300 dark:border-amber-500/30 rounded-[10px] flex items-center gap-3">
                  <Wrench className="w-6 h-6 text-amber-600 dark:text-amber-400 shrink-0" />
                  <div className="flex-1 min-w-0">
                    <p className="text-sm text-amber-700 dark:text-amber-400 font-medium">
                      {t('printers.maintenance.title')}
                    </p>
                    {printer.maintenance_reason && (
                      <p className="text-sm text-white mt-0.5 break-words">{printer.maintenance_reason}</p>
                    )}
                    <p className="text-xs text-bambu-gray mt-0.5">
                      {t('printers.maintenance.subtitle')}
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={maintenanceMutation.isPending || !hasPermission('printers:update')}
                    onClick={() => maintenanceMutation.mutate({ isActive: true })}
                    title={!hasPermission('printers:update') ? t('printers.permission.noEdit') : undefined}
                  >
                    {t('printers.maintenance.exitButton')}
                  </Button>
                </div>
              </>
            )}
          </>
        ) : status?.connected && (
          <>
            {/* Compact: Simple status bar */}
            {viewMode === 'compact' ? (
              (() => {
                const hmsErrors = status.hms_errors ? filterKnownHMSErrors(status.hms_errors) : [];
                const hasProblem = status.state === 'FAILED' || hmsErrors.length > 0;
                const compactProgress = status.state === 'RUNNING' || status.state === 'PAUSE'
                  ? Math.max(0, Math.min(100, status.progress || 0))
                  : showClearPlateButton
                    ? 100
                    : hasProblem
                      ? 100
                      : 0;
                const isActiveCompactPrint = status.state === 'RUNNING' || status.state === 'PAUSE';
                // A queue job heating the printer before it is sent (#3839).
                const compactPreheat = !isActiveCompactPrint ? queuePreheat : null;
                const compactProgressClass = compactPreheat
                  ? 'bg-orange-400'
                  : hasProblem
                  ? 'bg-status-error'
                  : status.state === 'PAUSE'
                    ? 'bg-status-warning'
                    : 'bg-bambu-green';

                const hasCompactEta = isActiveCompactPrint && status.remaining_time != null && status.remaining_time > 0;
                const hasCompactLayers =
                  isActiveCompactPrint &&
                  status.layer_num != null &&
                  status.total_layers != null &&
                  status.total_layers > 0;

                return (
                  <>
                    <div className="relative mt-2 flex items-center gap-2">
                      <div className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-bambu-dark-tertiary">
                        <div
                          className={`${compactProgressClass} h-1.5 rounded-full transition-all`}
                          style={{
                            width: `${compactPreheat ? preheatProgress(compactPreheat, status.temperatures, soakSecondsLeft) : compactProgress}%`,
                          }}
                        />
                      </div>
                      <span className={`w-9 shrink-0 text-right text-[length:var(--pc-t11,11px)] leading-none ${isActiveCompactPrint ? 'text-white' : 'text-bambu-gray'}`}>
                        {isActiveCompactPrint ? `${Math.round(compactProgress)}%` : '---%'}
                      </span>
                    </div>
                    {/* #2674: size S showed only a name, a pip and a progress bar — not
                        enough to answer "which printer finishes first", which is what a
                        wall-mounted fleet view is for. One line of the metrics the
                        expanded card already renders, using the same formatters and the
                        same ETA styling so S and M read alike. The row keeps its height
                        when idle so cards don't shift as prints start and stop. */}
                    <div className="mt-1 flex min-h-[14px] items-center gap-2 overflow-hidden text-[length:var(--pc-t11,11px)] leading-none text-bambu-gray">
                      {compactPreheat && (
                        <span className="flex min-w-0 items-center gap-1 truncate text-orange-400" data-testid="compact-preheat">
                          {preheatStageLabel(compactPreheat, t)}
                          {soakSecondsLeft != null && ` · ${t('printers.queuePreheat.soakLeft', { time: formatCountdown(soakSecondsLeft) })}`}
                        </span>
                      )}
                      {hasCompactEta && (
                        <>
                          <span className="flex shrink-0 items-center gap-1">
                            <Clock className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                            {formatDuration(status.remaining_time! * 60)}
                          </span>
                          <span
                            className="shrink-0 font-medium text-bambu-green"
                            title={t('printers.estimatedCompletion')}
                          >
                            ETA {formatETA(status.remaining_time!, timeFormat, t)}
                          </span>
                        </>
                      )}
                      {hasCompactLayers && (
                        <span className="flex min-w-0 items-center gap-1 truncate">
                          <Layers className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] shrink-0" />
                          {status.layer_num}/{status.total_layers}
                        </span>
                      )}
                    </div>
                  </>
                );
              })()
            ) : (
              /* Expanded: Full status section */
              <>
                <div className="flex items-center gap-2 mb-2">
                  <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">
                    {t('printers.status.title', 'Status')}
                  </span>
                  <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                </div>

                {/* Current Print or Idle Placeholder */}
                {(() => {
                  const isActivePrint = !!(status.current_print && (status.state === 'RUNNING' || status.state === 'PAUSE'));
                  // A queue job heating this printer before it is sent (#3839):
                  // the card shows it instead of the finished print before it.
                  const preheat = !isActivePrint ? queuePreheat : null;
                  const showRetainedPrint = !isActivePrint && !preheat && needsPlateClear && retainedPrintJob;
                  const printName = isActivePrint ? activePrintName : preheat ? preheat.job_name : showRetainedPrint ? retainedPrintJob.name : null;
                  const coverUrl = isActivePrint ? status.cover_url : showRetainedPrint ? retainedPrintJob.coverUrl : null;
                  const progress = isActivePrint
                    ? (status.progress || 0)
                    : preheat
                      ? preheatProgress(preheat, status.temperatures, soakSecondsLeft)
                      : showRetainedPrint ? 100 : 0;

                  // A running print always has at least one object, so a count of
                  // zero means "not loaded", not "nothing to skip" — after a
                  // restart mid-print the list is empty until something rebuilds
                  // it. Treating that as nothing-to-skip disabled the only
                  // control that opens the modal, and the modal's own fetch is
                  // what rebuilds the list, so the print could never get it back.
                  // Exactly one object is the real nothing-to-skip case.
                  const objectCount = status.printable_objects_count ?? 0;
                  const canSkipObjects = isActivePrint && objectCount !== 1 && hasPermission('printers:control');

                  return (
                    <div className="p-2 bg-bambu-dark rounded-[10px] relative overflow-hidden">
                      <button
                        onClick={() => setShowSkipObjectsModal(true)}
                        disabled={!canSkipObjects}
                        className={`absolute top-2 right-2 p-1.5 rounded transition-colors z-10 ${
                          canSkipObjects
                            ? 'text-bambu-gray hover:text-white hover:bg-white/10'
                            : 'text-bambu-gray/30 cursor-not-allowed'
                        }`}
                        title={
                          !hasPermission('printers:control')
                            ? t('printers.permission.noControl')
                            : !isActivePrint
                              ? t('printers.skipObjects.onlyWhilePrinting')
                              : objectCount === 1
                                ? t('printers.skipObjects.requiresMultiple')
                                : t('printers.skipObjects.tooltip')
                        }
                      >
                        <SkipObjectsIcon className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                        {objectsData && objectsData.skipped_count > 0 && (
                          <span className="absolute -top-1 -right-1 min-w-[16px] h-4 px-1 flex items-center justify-center text-[length:var(--pc-t10,10px)] font-bold bg-red-500 text-white rounded-full">
                            {objectsData.skipped_count}
                          </span>
                        )}
                      </button>
                      <div className="flex items-stretch gap-2">
                        <CoverImage
                          url={coverUrl}
                          printName={printName || undefined}
                          className="w-24 h-24 max-[520px]:w-20 max-[520px]:h-20"
                        />
                        <div className="flex h-24 max-[520px]:h-20 min-w-0 flex-1 flex-col justify-between pt-1">
                          <div className="flex min-h-[18px] items-center gap-2 pr-8">
                            <p className={`min-w-0 truncate text-sm ${preheat ? 'text-orange-400' : 'text-bambu-gray'}`}>
                              {preheat ? preheatStageLabel(preheat, t) : getStatusDisplay(status.state, status.stg_cur_name, t)}
                            </p>
                            {plateStatusPill}
                          </div>
                          <p className={`min-h-[18px] truncate pr-8 text-sm ${printName ? 'text-white' : 'text-bambu-gray/70'}`}>
                            {printName || t('printers.noActiveJob', 'No active job')}
                          </p>
                          <div className="flex h-3 items-center gap-2 text-sm">
                            <div className="h-1.5 min-w-0 flex-1 rounded-full bg-bambu-dark-tertiary">
                              <div
                                className={`${isActivePrint ? (status.state === 'PAUSE' ? 'bg-status-warning' : 'bg-bambu-green') : preheat ? 'bg-orange-400' : showRetainedPrint ? 'bg-bambu-green' : 'bg-bambu-dark-tertiary'} h-1.5 rounded-full transition-all`}
                                style={{ width: `${progress}%` }}
                              />
                            </div>
                            {preheat ? (
                              <span className="shrink-0 pr-1 text-right text-[length:var(--pc-t11,11px)] leading-none text-white" data-testid="preheat-soak-left">
                                {soakSecondsLeft != null ? t('printers.queuePreheat.soakLeft', { time: formatCountdown(soakSecondsLeft) }) : ''}
                              </span>
                            ) : (
                              <span className={`w-9 shrink-0 pr-1 text-right text-[length:var(--pc-t11,11px)] leading-none ${isActivePrint || showRetainedPrint ? 'text-white' : 'text-bambu-gray'}`}>{isActivePrint || showRetainedPrint ? `${Math.round(progress)}%` : '---%'}</span>
                            )}
                          </div>
                          <div className="flex min-h-[16px] items-center gap-2 text-xs text-bambu-gray">
                            {preheat ? (
                              <>
                                {preheatTimedOutText(preheat, t) ? (
                                  <span className="min-w-0 truncate text-amber-400" title={preheatTimedOutText(preheat, t) ?? undefined}>
                                    {preheatTimedOutText(preheat, t)}
                                  </span>
                                ) : (
                                  <PreheatTemperatures preheat={preheat} temperatures={status.temperatures} />
                                )}
                                <PreheatStartNowButton preheat={preheat} className="ml-auto" />
                              </>
                            ) : isActivePrint ? (
                              <>
                                {status.remaining_time != null && status.remaining_time > 0 && (
                                  <>
                                    <span className="flex items-center gap-1">
                                      <Clock className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                      {formatDuration(status.remaining_time * 60)}
                                    </span>
                                    <span className="text-bambu-green font-medium" title={t('printers.estimatedCompletion')}>
                                      ETA {formatETA(status.remaining_time, timeFormat, t)}
                                    </span>
                                  </>
                                )}
                                {/* #2984: the next pause the slicer put into the print, so
                                    nobody has to watch the layer count to be there for it. */}
                                {status.next_pause && (
                                  <span
                                    className="flex min-w-0 items-center gap-1 text-blue-400"
                                    title={t('printers.nextPauseAtLayer', { layer: status.next_pause.layer })}
                                    data-testid="next-pause"
                                  >
                                    <Pause className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] shrink-0" />
                                    <span className="truncate">
                                      {status.next_pause.minutes != null
                                        ? t('printers.pauseIn', {
                                          time: formatDuration(Math.max(status.next_pause.minutes, 1) * 60),
                                          eta: formatETA(status.next_pause.minutes, timeFormat, t),
                                        })
                                        : t('printers.pauseAtLayer', { layer: status.next_pause.layer })}
                                    </span>
                                  </span>
                                )}
                                {status.layer_num != null && status.total_layers != null && status.total_layers > 0 && (
                                  <span className="flex items-center gap-1">
                                    <Layers className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                    {status.layer_num}/{status.total_layers}
                                  </span>
                                )}
                                {currentPrintUser && (
                                  <span className="flex items-center gap-1" title={t('printers.startedBy', { user: currentPrintUser })}>
                                    <User className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                    {currentPrintUser}
                                  </span>
                                )}
                              </>
                            ) : lastPrint ? (
                              <p className="truncate" title={lastPrint.print_name || lastPrint.filename}>
                                {t('printers.lastPrint', { name: lastPrint.print_name || lastPrint.filename })}
                                {lastPrint.completed_at && (
                                  <span className="ml-1 text-bambu-gray/60">
                                    • {formatDateOnly(lastPrint.completed_at, { month: 'short', day: 'numeric' })}
                                  </span>
                                )}
                              </p>
                            ) : (
                              <span>{t('printers.readyToPrint')}</span>
                            )}
                          </div>
                        </div>
                      </div>
                      <PrinterQueueWidget
                        printerId={printer.id}
                        printerModel={printer.model}
                        loadedFilamentTypes={loadedFilamentTypes}
                        loadedFilaments={loadedFilaments}
                        loadedVariants={loadedVariants}
                        externalSpools={externalSpools}
                        variant="panelExtension"
                      />
                    </div>
                  );
                })()}
              </>
            )}

            {/* Temperatures */}
            {status.temperatures && viewMode === 'expanded' && (() => {
              // Use actual heater states from MQTT stream
              const nozzleHeating = status.temperatures.nozzle_heating || status.temperatures.nozzle_2_heating || false;
              const bedHeating = status.temperatures.bed_heating || false;
              const chamberHeating = status.temperatures.chamber_heating || false;
              const isDualNozzle = printer.nozzle_count === 2 || status.temperatures.nozzle_2 !== undefined;
              const availableHeaterKinds: HeaterSensorKind[] = (() => {
                const kinds: HeaterSensorKind[] = ['nozzle'];
                if (status.temperatures.nozzle_2 !== undefined) kinds.push('nozzle_2');
                kinds.push('bed');
                if (status.temperatures.chamber !== undefined) kinds.push('chamber');
                return kinds;
              })();
              // active_extruder: 0=right, 1=left
              const activeNozzle = status.active_extruder === 1 ? 'L' : 'R';
              // Extended nozzle data from nozzle_rack (H2 series: wear, serial, max_temp, etc.)
              // nozzle_rack id 0 = extruder 0 = RIGHT, id 1 = extruder 1 = LEFT
              const leftNozzleSlot = status.nozzle_rack?.find(s => s.id === 1);
              const rightNozzleSlot = status.nozzle_rack?.find(s => s.id === 0);
              // Single-nozzle models (H2D, H2C): use the primary nozzle (id 0)
              const singleNozzleSlot = rightNozzleSlot || leftNozzleSlot;
              // A rack printer (H3C) shows the nozzle on its toolhead, named by its
              // rack position as in the rack card (#3442).
              const mountedHotend = trayLayout.rack && singleNozzleSlot?.id === 0 && typeof singleNozzleSlot.addr_id === 'number'
                ? singleNozzleSlot.addr_id + 1
                : null;
              const canUseStatusControls = status.connected && hasPermission('printers:control');
              const statusControlTitle = canUseStatusControls ? undefined : t('printers.permission.noControl');
              const statusControlClass = `relative text-center px-2 py-1.5 bg-bambu-dark rounded-lg flex-1 flex flex-col justify-center items-center transition-colors ${
                canUseStatusControls ? 'cursor-pointer hover:bg-bambu-dark-tertiary' : 'cursor-default opacity-80'
              }`;
              // Chamber fan only exists on enclosed Bambu models. Open-frame
              // printers (A1, A1 Mini, A2L, P1P) have no chamber fan — showing
              // the widget there is at best dead UI and at worst suggests a
              // control that does nothing. Mirrors the enclosure-door badge
              // gate above.
              const hasChamberFan = MODELS_WITH_CHAMBER_FAN.has(printer.model ?? '');
              // The big_fan2 fan is "Exhaust" in Bambu's naming on the models in
              // MODELS_WITH_EXHAUST_LABEL and "Chamber Fan" on the rest. On
              // P2S/X2D it is an add-on kit, not preinstalled: show it only when
              // the printer actually reports it (airduct part id 3, surfaced as
              // exhaust_fan_present). Elsewhere it is built in and always shown.
              const chamberFanLabel = MODELS_WITH_EXHAUST_LABEL.has(printer.model ?? '')
                ? t('printers.fans.exhaust')
                : t('printers.fans.chamber');
              const isExhaustKitModel = MODELS_WITH_EXHAUST_KIT.has(printer.model ?? '');
              // Composed rather than either/or so both lists stay live for
              // P2S/X2D: the model must have an enclosure fan at all, AND —
              // where that fan is an add-on kit — actually report it. Written
              // as `isExhaustKitModel ? exhaust_fan_present : hasChamberFan` the
              // P2S/X2D entries in MODELS_WITH_CHAMBER_FAN became unreachable,
              // which reads as if removing them were safe.
              const showChamberFan = hasChamberFan && (!isExhaustKitModel || status.exhaust_fan_present);
              // The second auxiliary part cooling fan (airduct part id 10):
              // the left one on the P2S (an accessory kit), the right one on
              // the X2D, where part 2 is the left. Only reported (non-null)
              // when the firmware lists part 10, i.e. when the fan is fitted.
              const leftAuxFirst = MODELS_WITH_LEFT_AUX_FIRST.has(printer.model ?? '');
              const auxFan = {
                key: 'aux',
                label: leftAuxFirst ? t('printers.fans.leftAuxiliary') : t('printers.fans.auxiliary'),
                value: status.big_fan1_speed ?? 0,
                Icon: Wind,
                activeClass: 'text-blue-600 dark:text-blue-400',
              };
              const aux2Fan =
                status.left_aux_fan_speed != null
                  ? {
                      key: 'aux2',
                      label: leftAuxFirst ? t('printers.fans.rightAuxiliary') : t('printers.fans.leftAuxiliary'),
                      value: status.left_aux_fan_speed,
                      Icon: Wind,
                      activeClass: 'text-indigo-600 dark:text-indigo-400',
                    }
                  : null;
              const auxFanItems = (leftAuxFirst ? [auxFan, aux2Fan] : [aux2Fan, auxFan]).filter(
                (item): item is typeof auxFan => item !== null,
              );
              const fanItems: {
                key: string;
                label: string;
                value: number;
                Icon: typeof Fan;
                activeClass: string;
              }[] = [
                {
                  key: 'part',
                  label: t('printers.fans.partCooling'),
                  value: status.cooling_fan_speed ?? 0,
                  Icon: Fan,
                  activeClass: 'text-cyan-600 dark:text-cyan-400',
                },
                // The two aux badges read left-to-right, in the same order as
                // the physical hardware, so which comes first depends on the
                // model (#3373).
                ...auxFanItems,
                ...(showChamberFan
                  ? [
                      {
                        key: 'chamber',
                        label: chamberFanLabel,
                        value: status.big_fan2_speed ?? 0,
                        Icon: AirVent,
                        activeClass: 'text-green-600 dark:text-green-400',
                      },
                    ]
                  : []),
              ];

              return (
                <>
                  <div className="mt-2 flex items-stretch gap-1.5 flex-wrap">
                    {/* Nozzle temp - combined for dual nozzle */}
                    <div
                      className={statusControlClass}
                      title={statusControlTitle}
                      onClick={() => canUseStatusControls && setStatusControlMenu(statusControlMenu === 'nozzle-temp' ? null : 'nozzle-temp')}
                    >
                      <button
                        type="button"
                        className="absolute top-0.5 right-0.5 p-0.5 rounded text-bambu-gray hover:text-white hover:bg-white/10 transition-colors"
                        title={t('printers.heaterHistory.openLabel', 'View heater history')}
                        onClick={(e) => {
                          e.stopPropagation();
                          setHeaterHistoryModal({ initialKind: 'nozzle', availableKinds: availableHeaterKinds });
                        }}
                      >
                        <LineChartIcon className="w-[var(--pc-i25,0.625rem)] h-[var(--pc-i25,0.625rem)]" />
                      </button>
                      <HeaterThermometer className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] mb-0.5" color="text-orange-400" isHeating={nozzleHeating} />
                      {status.temperatures.nozzle_2 !== undefined ? (
                        <>
                          <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">L / R</p>
                          <p className="text-[length:var(--pc-t11,11px)] text-white">
                            {Math.round(status.temperatures.nozzle || 0)}° / {Math.round(status.temperatures.nozzle_2 || 0)}°
                          </p>
                        </>
                      ) : singleNozzleSlot ? (
                        <NozzleSlotHoverCard slot={singleNozzleSlot} index={0} activeStatus filamentName={singleNozzleSlot.filament_id ? filamentInfo?.[singleNozzleSlot.filament_id]?.name : undefined}>
                          <div className="cursor-default">
                            <p data-testid="nozzle-temp-label" className="text-[length:var(--pc-t9,9px)] text-bambu-gray">
                              {mountedHotend !== null ? t('printers.temperatures.mounted', { n: mountedHotend }) : t('printers.temperatures.nozzle')}
                            </p>
                            <p className="text-[length:var(--pc-t11,11px)] text-white">
                              {Math.round(status.temperatures.nozzle || 0)}°C
                            </p>
                          </div>
                        </NozzleSlotHoverCard>
                      ) : (
                        <>
                          <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">{t('printers.temperatures.nozzle')}</p>
                          <p className="text-[length:var(--pc-t11,11px)] text-white">
                            {Math.round(status.temperatures.nozzle || 0)}°C
                          </p>
                        </>
                      )}
                      {statusControlMenu === 'nozzle-temp' && (
                        isDualNozzle ? (
                          <IndicatorControlPopover
                            title={t('printers.control.setNozzleTemperatures')}
                            widthClass="w-[300px]"
                            popoverWidth={300}
                            popoverHeight={260}
                            isPending={nozzleTemperatureMutation.isPending}
                            onClose={() => setStatusControlMenu(null)}
                          >
                            <div className="grid grid-cols-2 gap-2 px-3 py-2.5">
                              <NozzleTemperatureControlBox
                                label={t('printers.control.leftTemp')}
                                current={status.temperatures.nozzle}
                                target={status.temperatures.nozzle_target}
                                isActive={activeNozzle === 'L'}
                                isPending={nozzleTemperatureMutation.isPending}
                                onSubmit={(target) => nozzleTemperatureMutation.mutate({ target, nozzle: 1 })}
                                options={buildPresetOptions(nozzleTempPresets, 'C', t('common.off'))}
                              />
                              <NozzleTemperatureControlBox
                                label={t('printers.control.rightTemp')}
                                current={status.temperatures.nozzle_2}
                                target={status.temperatures.nozzle_2_target}
                                isActive={activeNozzle === 'R'}
                                isPending={nozzleTemperatureMutation.isPending}
                                onSubmit={(target) => nozzleTemperatureMutation.mutate({ target, nozzle: 0 })}
                                options={buildPresetOptions(nozzleTempPresets, 'C', t('common.off'))}
                              />
                            </div>
                          </IndicatorControlPopover>
                        ) : (
                          <IndicatorControlPopover
                            title={t('printers.control.setNozzleTemperature')}
                            unit="°C"
                            customMin={0}
                            customMax={320}
                            isPending={nozzleTemperatureMutation.isPending}
                            options={buildPresetOptions(nozzleTempPresets, 'C', t('common.off'))}
                            onClose={() => setStatusControlMenu(null)}
                            onSubmit={(target) => nozzleTemperatureMutation.mutate({ target, nozzle: status.active_extruder ?? 0 })}
                          />
                        )
                      )}
                    </div>
                    <div
                      className={statusControlClass}
                      title={statusControlTitle}
                      onClick={() => canUseStatusControls && setStatusControlMenu(statusControlMenu === 'bed-temp' ? null : 'bed-temp')}
                    >
                      <button
                        type="button"
                        className="absolute top-0.5 right-0.5 p-0.5 rounded text-bambu-gray hover:text-white hover:bg-white/10 transition-colors"
                        title={t('printers.heaterHistory.openLabel', 'View heater history')}
                        onClick={(e) => {
                          e.stopPropagation();
                          setHeaterHistoryModal({ initialKind: 'bed', availableKinds: availableHeaterKinds });
                        }}
                      >
                        <LineChartIcon className="w-[var(--pc-i25,0.625rem)] h-[var(--pc-i25,0.625rem)]" />
                      </button>
                      <HeaterThermometer className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] mb-0.5" color="text-blue-400" isHeating={bedHeating} />
                      <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">{t('printers.temperatures.bed')}</p>
                      <p className="text-[length:var(--pc-t11,11px)] text-white">
                        {Math.round(status.temperatures.bed || 0)}°C
                      </p>
                      {statusControlMenu === 'bed-temp' && (
                        <IndicatorControlPopover
                          title={t('printers.control.setBedTemperature')}
                          unit="°C"
                          customMin={0}
                          customMax={140}
                          isPending={bedTemperatureMutation.isPending}
                          options={buildPresetOptions(bedTempPresets, 'C', t('common.off'))}
                          onClose={() => setStatusControlMenu(null)}
                          onSubmit={(target) => bedTemperatureMutation.mutate(target)}
                        />
                      )}
                    </div>
                    {status.temperatures.chamber !== undefined && (() => {
                      // Sensor-only models (X1C, P2S) show the chamber reading
                      // but can't act on M141, so we keep the card read-only there.
                      const hasChamberHeater = status.supports_chamber_heater === true;
                      return (
                        <div
                          className={hasChamberHeater
                            ? statusControlClass
                            : 'relative text-center px-2 py-1.5 bg-bambu-dark rounded-lg flex-1 flex flex-col justify-center items-center'}
                          title={hasChamberHeater ? statusControlTitle : undefined}
                          onClick={hasChamberHeater
                            ? () => canUseStatusControls && setStatusControlMenu(statusControlMenu === 'chamber-temp' ? null : 'chamber-temp')
                            : undefined}
                        >
                          <button
                            type="button"
                            className="absolute top-0.5 right-0.5 p-0.5 rounded text-bambu-gray hover:text-white hover:bg-white/10 transition-colors"
                            title={t('printers.heaterHistory.openLabel', 'View heater history')}
                            onClick={(e) => {
                              e.stopPropagation();
                              setHeaterHistoryModal({ initialKind: 'chamber', availableKinds: availableHeaterKinds });
                            }}
                          >
                            <LineChartIcon className="w-[var(--pc-i25,0.625rem)] h-[var(--pc-i25,0.625rem)]" />
                          </button>
                          <HeaterThermometer className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] mb-0.5" color="text-green-400" isHeating={chamberHeating} />
                          <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">{t('printers.temperatures.chamber')}</p>
                          <p className="text-[length:var(--pc-t11,11px)] text-white">
                            {Math.round(status.temperatures.chamber || 0)}°C
                          </p>
                          {hasChamberHeater && statusControlMenu === 'chamber-temp' && (
                            <IndicatorControlPopover
                              title={t('printers.control.setChamberTemperature')}
                              unit="°C"
                              customMin={0}
                              customMax={MAX_CHAMBER_TEMP_C}
                              isPending={chamberTemperatureMutation.isPending}
                              options={buildPresetOptions(chamberTempPresets, 'C', t('common.off'))}
                              onClose={() => setStatusControlMenu(null)}
                              onSubmit={(target) => chamberTemperatureMutation.mutate(target)}
                            />
                          )}
                        </div>
                      );
                    })()}
                    {status.panda_breath && (
                      <PandaBreathTile
                        panda={status.panda_breath}
                        canControl={hasPermission('printers:control')}
                        open={statusControlMenu === 'panda-breath'}
                        onOpenChange={(open) => setStatusControlMenu(open ? 'panda-breath' : null)}
                        isPending={pandaBreathMutation.isPending}
                        onCommand={(command) => pandaBreathMutation.mutate(command)}
                      />
                    )}
                    {/* Active nozzle indicator for dual-nozzle printers */}
                    {isDualNozzle && (
                      <DualNozzleHoverCard
                        leftSlot={leftNozzleSlot}
                        rightSlot={rightNozzleSlot}
                        activeNozzle={activeNozzle}
                        filamentInfo={filamentInfo}
                      >
                        <div
                          className={`relative text-center px-3 py-1.5 bg-bambu-dark rounded-lg h-full flex flex-col justify-center items-center transition-colors ${
                            canUseStatusControls ? 'cursor-pointer hover:bg-bambu-dark-tertiary' : 'cursor-default opacity-80'
                          }`}
                          title={canUseStatusControls ? t('printers.activeNozzle', { nozzle: activeNozzle === 'L' ? t('common.left') : t('common.right') }) : statusControlTitle}
                          onClick={() => canUseStatusControls && setStatusControlMenu(statusControlMenu === 'nozzle-select' ? null : 'nozzle-select')}
                        >
                          <NozzleIcon className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] mb-0.5 text-amber-600 dark:text-amber-400" />
                          <div className="flex items-center gap-2">
                            <span className={`text-[length:var(--pc-t11,11px)] font-bold ${activeNozzle === 'L' ? 'text-amber-700 dark:text-amber-400' : 'text-gray-500'}`}>
                              L{leftNozzleSlot?.nozzle_diameter ? ` ${leftNozzleSlot.nozzle_diameter}` : ''}
                            </span>
                            <span className="text-[length:var(--pc-t9,9px)] text-bambu-gray/40">·</span>
                            <span className={`text-[length:var(--pc-t11,11px)] font-bold ${activeNozzle === 'R' ? 'text-amber-700 dark:text-amber-400' : 'text-gray-500'}`}>
                              R{rightNozzleSlot?.nozzle_diameter ? ` ${rightNozzleSlot.nozzle_diameter}` : ''}
                            </span>
                          </div>
                          <p className="text-[length:var(--pc-t9,9px)] text-bambu-gray">{t('printers.temperatures.nozzle')}</p>
                          {statusControlMenu === 'nozzle-select' && (
                            <IndicatorControlPopover
                              title={t('printers.control.setNozzleSelection')}
                              widthClass="w-[300px]"
                              popoverWidth={300}
                              popoverHeight={140}
                              isPending={selectExtruderMutation.isPending}
                              options={[
                                { label: t('common.left'), value: 1 },
                                { label: t('common.right'), value: 0 },
                              ]}
                              onClose={() => setStatusControlMenu(null)}
                              onSubmit={(extruder) => selectExtruderMutation.mutate(extruder)}
                            />
                          )}
                        </div>
                      </DualNozzleHoverCard>
                    )}
                    {/* H2C nozzle rack (tool-changer dock) — only show when rack nozzles exist (IDs >= 2) */}
                    {status.nozzle_rack && status.nozzle_rack.some(s => s.id >= 2) && (
                      <NozzleRackCard
                        slots={status.nozzle_rack}
                        filamentInfo={filamentInfo}
                        rackPrinter={trayLayout.rack}
                        rackSize={rackSlotCount(trayLayout.units.find((unit) => isRackAms(unit.type))?.type) || RACK_SLOT_COUNT}
                      />
                    )}
                  </div>
                  <div className="mt-2 flex items-center gap-1.5">
                    {fanItems.map(({ key, label, value, Icon, activeClass }) => {
                      const active = value > 0;
                      return (
                        <div
                          key={key}
                          className={`relative px-2 py-1.5 bg-bambu-dark rounded-lg flex-1 min-w-0 flex items-center justify-center gap-1 transition-colors ${
                            canUseStatusControls ? 'cursor-pointer hover:bg-bambu-dark-tertiary' : 'cursor-default opacity-80'
                          }`}
                          title={canUseStatusControls ? label : statusControlTitle}
                          onClick={() => canUseStatusControls && setStatusControlMenu(statusControlMenu === `fan-${key}` ? null : `fan-${key}`)}
                        >
                          <Icon className={`w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] shrink-0 ${active ? activeClass : 'text-bambu-gray/50'}`} />
                          <span className={`text-[length:var(--pc-t10,10px)] leading-none ${active ? 'text-white' : 'text-bambu-gray/50'}`}>
                            {value}%
                          </span>
                          {statusControlMenu === `fan-${key}` && (
                            <IndicatorControlPopover
                              title={t('printers.control.setFanSpeed', { fan: label })}
                              unit="%"
                              customMin={0}
                              customMax={100}
                              isPending={fanSpeedMutation.isPending}
                              options={buildPresetOptions(fanSpeedPresets, '%', t('common.off'))}
                              onClose={() => setStatusControlMenu(null)}
                              onSubmit={(speed) => fanSpeedMutation.mutate({ fan: key as 'part' | 'aux' | 'aux2' | 'chamber', speed })}
                            />
                          )}
                        </div>
                      );
                    })}
                  </div>
                </>
              );
            })()}

            {viewMode === 'expanded' && showClearPlateButton && expandedClearPlateButton}
            {viewMode === 'expanded' && expandedRefillPlatesButton}

            {/* Controls */}
            {viewMode === 'expanded' && (() => {
              // Determine print state for control buttons
              const isRunning = status.state === 'RUNNING';
              const isPaused = status.state === 'PAUSE';
              const isPrinting = isRunning || isPaused;
              const isControlBusy = stopPrintMutation.isPending || pausePrintMutation.isPending || resumePrintMutation.isPending;
              // A queue job heating the idle printer: Stop cancels that job (#3839).
              const preheatJob = !isPrinting ? queuePreheat : null;
              const canCancelPreheat = preheatJob != null && canModify('queue', 'update', preheatJob.created_by_id ?? null);
              const unavailablePrintActionClass = 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed opacity-50';
              const iconControlClass = 'flex h-8 w-8 items-center justify-center rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed';
              const printControlClass = 'flex h-8 items-center justify-center gap-1 px-2 whitespace-nowrap rounded-lg text-xs font-medium transition-colors';

              return (
                <div className="mt-3">
                  {/* Section Header */}
                  <div className="flex items-center gap-2 mb-2">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">
                      {t('printers.controls')}
                    </span>
                    <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                  </div>

                  {/* Pause/Stop stay on the icons' row where it fits; wrapped, they line
                      up on the left under the icons (justify-between puts a
                      line's only item at its start) (#3663). */}
                  <div className="flex flex-wrap items-center justify-between gap-1.5">
                    {/* Left: Secondary controls */}
                    <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                      <button
                        onClick={() => chamberLightMutation.mutate(!status.chamber_light)}
                        disabled={!status.connected || chamberLightMutation.isPending || !hasPermission('printers:control')}
                        className={`${iconControlClass} ${
                          status.chamber_light
                            ? 'bg-yellow-50 dark:bg-yellow-500/10 text-yellow-700 dark:text-yellow-400 hover:bg-yellow-500/20'
                            : 'bg-bambu-dark text-bambu-gray/50 hover:bg-bambu-dark-tertiary hover:text-white'
                        }`}
                        title={!hasPermission('printers:control') ? t('printers.permission.noControl') : (status.chamber_light ? t('printers.chamberLightOff') : t('printers.chamberLightOn'))}
                      >
                        <ChamberLight on={status.chamber_light ?? false} className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                      </button>

                      {/* Airduct Mode (P2S / X2D / H2* / H3C, an H2D Pro stored as "H2D Pro", #3335) */}
                      {(['P2S', 'X2D', 'H2D', 'H2D Pro', 'H2C', 'H2S', 'H3C', 'P3C'].includes(printer.model ?? '')) && (() => {
                        const isHeating = status.airduct_mode === 1;
                        const Icon = isHeating ? Flame : Snowflake;
                        const color = isHeating ? 'text-orange-600 dark:text-orange-400' : 'text-sky-600 dark:text-sky-400';
                        const bg = isHeating ? 'bg-orange-50 dark:bg-orange-500/10 text-orange-700 dark:text-orange-400 hover:bg-orange-500/20' : 'bg-sky-50 dark:bg-sky-500/10 text-sky-700 dark:text-sky-400 hover:bg-sky-500/20';
                        return (
                          <div className="relative">
                            <button
                              onClick={() => setShowAirductMenu(showAirductMenu === printer.id ? null : printer.id)}
                              disabled={!hasPermission('printers:control')}
                              className={`${iconControlClass} ${bg}`}
                              title={`${t('printers.airduct.title')}: ${isHeating ? t('printers.airduct.heating') : t('printers.airduct.cooling')}`}
                            >
                              <Icon className={`w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] ${color}`} />
                            </button>
                            {showAirductMenu === printer.id && (
                              <>
                                <div className="fixed inset-0 z-40" onClick={() => setShowAirductMenu(null)} />
                                <div className="absolute bottom-full left-0 mb-1 z-50 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-lg py-1 min-w-[130px]">
                                  {([
                                    { mode: 'cooling', label: t('printers.airduct.cooling'), modeId: 0 },
                                    { mode: 'heating', label: t('printers.airduct.heating'), modeId: 1 },
                                  ] as const).map(({ mode, label, modeId }) => (
                                    <button
                                      key={mode}
                                      onClick={() => {
                                        airductMutation.mutate(mode);
                                        setShowAirductMenu(null);
                                      }}
                                      className={`w-full text-left px-3 py-1.5 text-xs transition-colors flex items-center gap-2 ${
                                        status.airduct_mode === modeId
                                          ? 'text-bambu-green bg-bambu-green/10'
                                          : 'text-white hover:bg-bambu-dark-tertiary'
                                      }`}
                                    >
                                      {mode === 'heating' ? <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <Snowflake className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />}
                                      {label}
                                    </button>
                                  ))}
                                </div>
                              </>
                            )}
                          </div>
                        );
                      })()}

                      {/* E1 Air Purifier, when one is attached (#4064). Colored by the
                          PM2.5 it reads in its filtered exhaust, like Bambu Studio's card: orange over 50,
                          red over 100 µg/m³. */}
                      {status.air_purifier && (() => {
                        const purifier = status.air_purifier;
                        const pm25 = purifier.pm25;
                        const isOff = purifier.mode === 'off';
                        const tone = pm25 != null && pm25 > 100
                          ? 'bg-red-50 dark:bg-red-500/10 text-red-700 dark:text-red-400 hover:bg-red-500/20'
                          : pm25 != null && pm25 > 50
                            ? 'bg-orange-50 dark:bg-orange-500/10 text-orange-700 dark:text-orange-400 hover:bg-orange-500/20'
                            : isOff
                              ? 'bg-bambu-dark text-bambu-gray/50 hover:bg-bambu-dark-tertiary hover:text-white'
                              : 'bg-emerald-50 dark:bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 hover:bg-emerald-500/20';
                        const pmColor = pm25 != null && pm25 > 100
                          ? 'text-red-400'
                          : pm25 != null && pm25 > 50
                            ? 'text-orange-400'
                            : 'text-white';
                        const modeLabel = purifier.mode ? t(`printers.airPurifier.modes.${purifier.mode}`) : '—';
                        const canControl = hasPermission('printers:control');
                        // Bambu Studio's order.
                        const modes: AirPurifierMode[] = ['auto', 'max', 'standard', 'silent', 'off'];
                        return (
                          <div className="relative">
                            <button
                              onClick={() => setShowAirPurifierMenu(showAirPurifierMenu === printer.id ? null : printer.id)}
                              className={`${iconControlClass} ${tone}`}
                              title={`${t('printers.airPurifier.title')}: ${modeLabel}${pm25 != null ? ` · ${t('printers.airPurifier.pm25')} ${pm25} µg/m³` : ''}`}
                            >
                              <AirPurifierIcon className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                            </button>
                            {showAirPurifierMenu === printer.id && (
                              <>
                                <div className="fixed inset-0 z-40" onClick={() => setShowAirPurifierMenu(null)} />
                                <div className="absolute bottom-full left-0 mb-1 z-50 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-lg py-1 min-w-[170px]">
                                  <p className="px-3 pt-1 pb-1.5 text-xs font-medium text-white">{t('printers.airPurifier.title')}</p>
                                  <dl className="px-3 pb-1.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-xs">
                                    <dt className="text-bambu-gray">{t('printers.airPurifier.pm25')}</dt>
                                    <dd className={`text-right tabular-nums ${pmColor}`}>{pm25 != null ? `${pm25} µg/m³` : '—'}</dd>
                                    <dt className="text-bambu-gray">{t('printers.airPurifier.fan')}</dt>
                                    <dd className="text-right tabular-nums text-white">{purifier.fan_rpm != null ? `${purifier.fan_rpm.toLocaleString()} rpm` : '—'}</dd>
                                    {/* No filter counter (f_to 0): no row. */}
                                    {purifier.filter_used_percent != null && (
                                      <>
                                        <dt className="text-bambu-gray">{t('printers.airPurifier.filterUsed')}</dt>
                                        <dd className="text-right tabular-nums text-white">{purifier.filter_used_percent}%</dd>
                                      </>
                                    )}
                                  </dl>
                                  <div className="border-t border-bambu-dark-tertiary pt-1">
                                    {modes.map((mode) => (
                                      <button
                                        key={mode}
                                        disabled={!status.connected || !canControl}
                                        title={canControl ? undefined : t('printers.permission.noControl')}
                                        onClick={() => {
                                          airPurifierMutation.mutate(mode);
                                          setShowAirPurifierMenu(null);
                                        }}
                                        className={`w-full text-left px-3 py-1.5 text-xs transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                                          purifier.mode === mode
                                            ? 'text-bambu-green bg-bambu-green/10'
                                            : 'text-white hover:bg-bambu-dark-tertiary'
                                        }`}
                                      >
                                        {t(`printers.airPurifier.modes.${mode}`)}
                                      </button>
                                    ))}
                                  </div>
                                </div>
                              </>
                            )}
                          </div>
                        );
                      })()}

                      {/* Movement — compact badge, popover holds XY, Z, and home controls */}
                      {(() => {
                        const canControl = hasPermission('printers:control');
                        const disabled = isPrinting || !canControl;
                        const jogButtonClass = 'flex h-8 w-8 items-center justify-center rounded bg-indigo-100 dark:bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 transition-colors hover:bg-indigo-200 dark:hover:bg-indigo-500/30 disabled:cursor-not-allowed disabled:opacity-50';
                        // Which part the Z axis moves (#1334). The endpoint takes a signed
                        // nozzle-bed gap that means the same thing on every printer, so the
                        // arrows are ours to interpret: on a bed-slinger "up" lifts the
                        // toolhead and opens the gap, on a bed-on-Z printer it raises the
                        // plate toward the nozzle and closes it.
                        const zMovesToolhead = isBedSlinger(printer.model);
                        const requestZJog = (arrow: 'up' | 'down') => {
                          const opensGap = zMovesToolhead ? arrow === 'up' : arrow === 'down';
                          // No not-homed gate here, and no endstop bypass to gate either:
                          // since #2579 the jog is a bare move that never touches M211. That
                          // does not make it clamped — the firmware ignores soft endstops on
                          // MQTT G-code entirely, which is what the banner above warns about.
                          bedJogMutation.mutate({ distance: opensGap ? bedJogStep : -bedJogStep });
                        };
                        const requestXyJog = (x: number, y: number) => {
                          xyJogMutation.mutate({ x, y });
                        };
                        const requestExtruderJog = (distance: number) => {
                          extruderJogMutation.mutate(distance);
                        };
                        return (
                          <div className="relative">
                            <button
                              onClick={() => setShowBedJogMenu(showBedJogMenu === printer.id ? null : printer.id)}
                              disabled={disabled}
                              className={`${iconControlClass} ${
                                disabled
                                  ? 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed'
                                  : 'bg-indigo-50 dark:bg-indigo-500/10 text-indigo-700 dark:text-indigo-400 hover:bg-indigo-500/20'
                              }`}
                              title={!canControl ? t('printers.permission.noControl') : isPrinting ? t('printers.bedJog.disabledWhilePrinting') : t('printers.bedJog.title')}
                            >
                              <Move className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                            </button>
                            {showBedJogMenu === printer.id && (
                              <>
                                <div className="fixed inset-0 z-40" onClick={() => setShowBedJogMenu(null)} />
                                <div className="absolute bottom-full left-0 mb-1 z-50 flex w-[216px] flex-col overflow-hidden rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary shadow-2xl">
                                  <div className="shrink-0 px-3 py-2.5 text-center text-sm font-medium text-white">
                                    {t('printers.bedJog.title')}
                                  </div>
                                  <div className="h-px bg-bambu-dark-tertiary" />
                                  {/* #2579: Bambu firmware does not enforce soft endstops on
                                      G-code sent over MQTT, so manual moves can drive past the
                                      travel limits and cause a collision. Not fixable from our
                                      side — warn prominently. */}
                                  <div className="flex items-start gap-1.5 bg-yellow-500/10 px-3 py-2 text-[length:var(--pc-t11,11px)] leading-snug text-yellow-700 dark:text-yellow-400">
                                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    <span>{t('printers.bedJog.limitWarning')}</span>
                                  </div>
                                  <div className="h-px bg-bambu-dark-tertiary" />
                                  <div className="flex justify-center px-3 py-2.5">
                                    <div className="flex items-center justify-center gap-3">
                                    <div className="grid grid-cols-3 gap-1">
                                      <div />
                                      <button
                                        onClick={() => requestXyJog(0, bedJogStep)}
                                        disabled={xyJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.moveYForward')}
                                      >
                                        <ArrowUp className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <div />
                                      <button
                                        onClick={() => requestXyJog(-bedJogStep, 0)}
                                        disabled={xyJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.moveXLeft')}
                                      >
                                        <ArrowLeft className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <button
                                        onClick={() => {
                                          setShowBedJogMenu(null);
                                          homeAxesMutation.mutate('all');
                                        }}
                                        disabled={homeAxesMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.homeZ')}
                                      >
                                        <Home className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <button
                                        onClick={() => requestXyJog(bedJogStep, 0)}
                                        disabled={xyJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.moveXRight')}
                                      >
                                        <ArrowRight className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <div />
                                      <button
                                        onClick={() => requestXyJog(0, -bedJogStep)}
                                        disabled={xyJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.moveYBack')}
                                      >
                                        <ArrowDown className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <div />
                                    </div>
                                    <div className="flex flex-col items-center gap-1">
                                      <button
                                        onClick={() => requestZJog('up')}
                                        disabled={bedJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t(zMovesToolhead ? 'printers.bedJog.toolheadUp' : 'printers.bedJog.up')}
                                      >
                                        <ArrowUp className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <div className="flex h-8 w-8 items-center justify-center text-bambu-gray/80">
                                        <Layers className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </div>
                                      <button
                                        onClick={() => requestZJog('down')}
                                        disabled={bedJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t(zMovesToolhead ? 'printers.bedJog.toolheadDown' : 'printers.bedJog.down')}
                                      >
                                        <ArrowDown className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                    </div>
                                    <div className="flex flex-col items-center gap-1">
                                      <button
                                        onClick={() => requestExtruderJog(-bedJogStep)}
                                        disabled={extruderJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.retractFilament')}
                                      >
                                        <ArrowUp className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                      <div className="flex h-8 w-8 items-center justify-center text-bambu-gray/80">
                                        <span className="text-sm font-semibold leading-none">E</span>
                                      </div>
                                      <button
                                        onClick={() => requestExtruderJog(bedJogStep)}
                                        disabled={extruderJogMutation.isPending}
                                        className={jogButtonClass}
                                        aria-label={t('printers.bedJog.extrudeFilament')}
                                      >
                                        <ArrowDown className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                                      </button>
                                    </div>
                                    </div>
                                  </div>
                                  <div className="h-px bg-bambu-dark-tertiary" />
                                  <div className="px-3 pt-2.5 pb-3">
                                    <div className="mb-1 text-[length:var(--pc-t9,9px)] uppercase tracking-wider text-bambu-gray/70">
                                      {t('printers.bedJog.step')}
                                    </div>
                                    <div className="flex gap-1">
                                    {[1, 10, 50].map((step) => (
                                      <button
                                        key={step}
                                        onClick={() => setBedJogStep(step)}
                                        className={`flex-1 px-1 py-1 rounded text-[length:var(--pc-t10,10px)] transition-colors ${
                                          bedJogStep === step
                                            ? 'bg-bambu-green/20 text-bambu-green'
                                            : 'bg-bambu-dark text-bambu-gray hover:bg-bambu-dark-tertiary'
                                        }`}
                                      >
                                        {step}
                                      </button>
                                    ))}
                                    </div>
                                  </div>
                                </div>
                              </>
                            )}
                          </div>
                        );
                      })()}

                      <div className={`inline-flex rounded-lg ${printer.plate_detection_enabled ? 'ring-1 ring-green-500' : ''}`}>
                        <button
                          onClick={handleTogglePlateDetection}
                          disabled={!status.connected || plateDetectionMutation.isPending || !hasPermission('printers:update')}
                          className={`${iconControlClass} rounded-r-none ${
                            printer.plate_detection_enabled
                              ? 'bg-green-50 dark:bg-green-500/10 text-green-700 dark:text-green-400 hover:bg-green-500/20'
                              : 'bg-bambu-dark text-bambu-gray/50 hover:bg-bambu-dark-tertiary hover:text-white'
                          }`}
                          title={!hasPermission('printers:update') ? t('printers.plateDetection.noPermission') : (printer.plate_detection_enabled ? t('printers.plateDetection.enabledClick') : t('printers.plateDetection.disabledClick'))}
                        >
                          {plateDetectionMutation.isPending ? (
                            <Loader2 className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] animate-spin" />
                          ) : (
                            <ScanSearch className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                          )}
                        </button>
                        <button
                          onClick={handleOpenPlateManagement}
                          disabled={!status.connected || isCheckingPlate || !hasPermission('printers:update')}
                          className={`flex h-8 w-8 items-center justify-center rounded-r-lg border-l border-bambu-dark-tertiary transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                            printer.plate_detection_enabled
                              ? 'bg-green-50 dark:bg-green-500/10 text-green-700 dark:text-green-400 hover:bg-green-500/20'
                              : 'bg-bambu-dark text-bambu-gray/50 hover:bg-bambu-dark-tertiary hover:text-white'
                          }`}
                          title={!hasPermission('printers:update') ? t('printers.plateDetection.noPermission') : t('printers.plateDetection.manageCalibration')}
                        >
                          {isCheckingPlate ? (
                            <Loader2 className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] animate-spin" />
                          ) : (
                            <ChevronDown className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                          )}
                        </button>
                      </div>

                      {/* Print Speed */}
                      {(() => (
                        <div className="relative">
                          <button
                            data-testid="speed-control"
                            onClick={() => setShowSpeedMenu(showSpeedMenu === printer.id ? null : printer.id)}
                            disabled={!isPrinting || !hasPermission('printers:control')}
                            className={`${iconControlClass} ${
                              isPrinting
                                ? 'bg-amber-50 dark:bg-amber-500/10 text-amber-700 dark:text-amber-400 hover:bg-amber-500/20'
                                : 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed'
                            }`}
                            title={isPrinting ? t('printers.speed.title') : undefined}
                          >
                            <Gauge className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                          </button>
                          {showSpeedMenu === printer.id && (
                            <>
                              <div className="fixed inset-0 z-40" onClick={() => setShowSpeedMenu(null)} />
                              <div className="absolute bottom-full left-0 mb-1 z-50 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-lg py-1 min-w-[130px]">
                                {([
                                  { mode: 1, label: t('printers.speed.silent') },
                                  { mode: 2, label: t('printers.speed.standard') },
                                  { mode: 3, label: t('printers.speed.sport') },
                                  { mode: 4, label: t('printers.speed.ludicrous') },
                                ] as const).map(({ mode, label }) => (
                                  <button
                                    key={mode}
                                    onClick={() => {
                                      printSpeedMutation.mutate(mode);
                                      setShowSpeedMenu(null);
                                    }}
                                    className={`w-full text-left px-3 py-1.5 text-xs transition-colors ${
                                      status.speed_level === mode
                                        ? 'text-bambu-green bg-bambu-green/10'
                                        : 'text-white hover:bg-bambu-dark-tertiary'
                                    }`}
                                  >
                                    {label}
                                  </button>
                                ))}
                              </div>
                            </>
                          )}
                        </div>
                      ))()}

                    </div>

                    {/* Right: Print Control Buttons */}
                    <div className="flex items-center gap-1.5 flex-shrink-0">
                      {/* Pause/Resume button */}
                      {(() => {
                        const pauseUnavailable = !isPrinting || isControlBusy || !hasPermission('printers:control');
                        return (
                      <button
                        onClick={() => isPaused ? setShowResumeConfirm(true) : setShowPauseConfirm(true)}
                        disabled={pauseUnavailable}
                        className={`
                          ${printControlClass}
                          ${pauseUnavailable
                            ? unavailablePrintActionClass
                            : isPaused
                              ? 'bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30'
                              : 'bg-yellow-100 dark:bg-yellow-500/20 text-yellow-700 dark:text-yellow-400 hover:bg-yellow-500/30'
                          }
                        `}
                        title={!hasPermission('printers:control') ? t('printers.permission.noControl') : (isPaused ? t('printers.resume') : t('printers.pause'))}
                      >
                        {isPaused ? <Play className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" /> : <Pause className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />}
                        {isPaused ? t('printers.resume') : t('printers.pause')}
                      </button>
                        );
                      })()}

                      {/* Stop button */}
                      {(() => {
                        const stopUnavailable = preheatJob
                          ? !canCancelPreheat || cancelPreheatMutation.isPending
                          : !isPrinting || isControlBusy || !hasPermission('printers:control');
                        const stopTitle = preheatJob
                          ? (canCancelPreheat ? t('printers.queuePreheat.stopTitle') : t('printers.queuePreheat.stopNoPermission'))
                          : (!hasPermission('printers:control') ? t('printers.permission.noControl') : t('printers.stop'));
                        return (
                      <button
                        onClick={() => (preheatJob ? setShowPreheatStopConfirm(true) : setShowStopConfirm(true))}
                        disabled={stopUnavailable}
                        className={`
                          ${printControlClass}
                          ${stopUnavailable
                            ? unavailablePrintActionClass
                            : 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400 hover:bg-red-500/30'
                          }
                        `}
                        title={stopTitle}
                      >
                        <Square className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                        {t('printers.stop')}
                      </button>
                        );
                      })()}
                    </div>
                  </div>
                </div>
              );
            })()}

            {/* AMS Units - 2-Column Grid Layout */}
            {(amsData?.length > 0 || status.vt_tray.length > 0) && viewMode === 'expanded' && (() => {
              // Separate regular AMS (4-tray) from HT AMS (1-tray), by unit id
              const regularAms = amsData.filter(ams => !isAmsHtUnit(ams.id));
              const htAms = amsData.filter(ams => isAmsHtUnit(ams.id));
              // The external spool can only be hidden while some AMS remains to
              // fill the row (#1782). On an A1 Mini or a bare P1P it is the whole
              // filament section, so the toggle is not offered there and a stored
              // preference from a printer that later lost its AMS cannot blank the
              // row either — both read through canHideExternalSpool.
              const canHideExternalSpool = amsData.length > 0 && status.vt_tray.length > 0;
              const showExternalSpool = !(canHideExternalSpool && externalSpoolHidden);
              const isDualNozzle = printer.nozzle_count === 2 || status?.temperatures?.nozzle_2 !== undefined;
              const bodyScale = CARD_BODY_SCALE[cardSize] ?? 1;
              // Rounded because 11 * 1.2 is 13.200000000000001 in binary
              // floating point, and that lands verbatim in the DOM.
              const scaledRem = (base: number) => `${Math.round(base * bodyScale * 1000) / 1000}rem`;
              // Deliberately NOT scaled with the body (#1848). These AMS cards
              // already grow to fill the row, so the 3.5rem is a floor they sit
              // well above in practice -- raising it just costs a unit its place
              // on the row. Losing one matters: a wrapped AMS-HT is then alone on
              // its line, and flex-grow stretches its single slot across the whole
              // card. The AMS-HT's own width does scale, below, because its
              // readings sit beside the slot rather than under it.
              const slotMinWidth = '3.5rem';
              const filamentSlotStyle: React.CSSProperties = { minWidth: slotMinWidth };
              // The AMS-HT holds a single spool, and its slot is the only thing
              // on that row able to grow -- so it swallowed every spare pixel and
              // shoved the temperature and humidity hard against the card's edge.
              // Capping it at roughly two ordinary slots keeps the readings clear
              // of the edge; the cap scales because the text inside the slot does.
              const htSlotStyle: React.CSSProperties = {
                minWidth: slotMinWidth,
                maxWidth: scaledRem(7.25),
              };
              const slotGridStyle = (columns: number): React.CSSProperties => ({
                gridTemplateColumns: `repeat(${columns}, minmax(${slotMinWidth}, 1fr))`,
              });
              // A rack AMS (AMS 3H, AMS 3P) staggers its slots on half-slot columns.
              const rackSlotGridStyle = (columns: number): React.CSSProperties => ({
                gridTemplateColumns: `repeat(${columns}, minmax(calc(${slotMinWidth} / 2), 1fr))`,
              });
              // #1762 (comment 2): while a print is running/paused, overlay a small
              // "P1 / P2 / P3" pill on each slot referenced by the active print's
              // mapping. Catches the reporter's scenario — "any X1C" queue job
              // staged to a printer with mismatched filament: the wrong-slot pill
              // is visible the instant printing starts.
              const isPrintingForMapping = status.state === 'RUNNING' || status.state === 'PAUSE';
              const activeMapping: number[] = isPrintingForMapping && Array.isArray(status.ams_mapping)
                ? status.ams_mapping
                : [];
              const getAmsCardStyle = (slotCount: number, gaps?: number): React.CSSProperties => {
                const boundedSlotCount = Math.max(1, slotCount);
                const gapCount = gaps ?? Math.max(0, boundedSlotCount - 1);
                const minWidth = `calc(${boundedSlotCount} * ${slotMinWidth} + ${gapCount} * 0.25rem + 1rem)`;
                return {
                  flex: `1 1 ${minWidth}`,
                  minWidth,
                };
              };
              // One external input's tile: in the External card, and on a rack AMS slot
              // that is empty while its hotend's external input has a spool (#3927), which
              // is how Bambu Studio shows it. Either way every action is on the input.
              const renderExternalTile = (extTray: AMSTray, onRackSlot?: { slotNumber: number }) => {
                              const extTrayId = extTray.id ?? 254;
                              // On dual-nozzle (H2C/H2D), tray_now=254 means "external spool"
                              // generically — use active_extruder to determine L vs R:
                              // extruder 1=left → Ext-L (id=254), extruder 0=right → Ext-R (id=255)
                              const isExtActive = isDualNozzle && effectiveTrayNow === 254
                                ? (extTrayId === 254 && status.active_extruder === 1) ||
                                  (extTrayId === 255 && status.active_extruder === 0)
                                : effectiveTrayNow === extTrayId;
                              const slotTrayId = externalSlotIndex(extTrayId); // 0 or 1
                              const extName = externalSlotName(externalSlots, extTrayId);
                              const extLabel = extName ?? (trayLayout.rack
                                ? rackExternalLabel(extTrayId)
                                : isDualNozzle
                                  ? (extTrayId === 254 ? t('printers.extL') : t('printers.extR'))
                                  : '');
                              const extLink = externalSlotLink(externalSlots, extTrayId);
                              // No load / unload for a rack printer's inputs (untested on the H3C).
                              const extLoadActions = trayLayout.rack ? undefined : renderAmsSlotActions({
                                amsId: 255,
                                slotId: slotTrayId,
                                loadTrayId: extTrayId,
                                includeRfid: false,
                              });
                              // "Open <name>": the input's own page (a feeder, a dryer) in a new
                              // tab (#3874). An item in the popover; the slot itself stays a slot.
                              const extOpenLink = extLink ? (
                                <a
                                  href={extLink}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  onClick={(e) => e.stopPropagation()}
                                  className="w-full px-2 py-1.5 text-left text-xs flex items-center gap-2 rounded transition-colors text-white hover:bg-bambu-dark-tertiary"
                                  data-testid="external-slot-open-link"
                                >
                                  <ExternalLink className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                  <span className="truncate">{t('printers.externalSlotSettings.open', { name: extLabel || t('printers.external') })}</span>
                                </a>
                              ) : null;
                              const extActions = extOpenLink || extLoadActions ? <>{extOpenLink}{extLoadActions}</> : undefined;
                              const extCloudInfo = extTray.tray_info_idx ? filamentInfo?.[extTray.tray_info_idx] : null;
                              const extSlotPreset = slotPresets?.[255 * 4 + slotTrayId];
                              // Only trusted while it still describes what the printer reports in the
                              // slot: the row survives a spool swap, and the display chain below puts
                              // it ahead of the live filament id (see slotPresetDescribesTray).
                              const extSlotPresetName = slotPresetDescribesTray(extSlotPreset?.preset_id, extTray.tray_info_idx, extSlotPreset?.tray_info_idx)
                                ? extSlotPreset?.preset_name
                                : undefined;

                              const extTrayTag = (extTray.tray_uuid || extTray.tag_uid || getFallbackSpoolTag(printer.serial_number, 255, slotTrayId))?.toUpperCase();
                              const extLinkedSpool = extTrayTag ? linkedSpools?.[extTrayTag] : undefined;
                              const extSpoolmanFill = getSpoolmanFillLevel(extLinkedSpool);
                              const extInventoryAssignment = onGetAssignment?.(printer.id, 255, slotTrayId);
                              const extInventoryFill = (() => {
                                const sp = extInventoryAssignment?.spool;
                                if (sp && sp.label_weight > 0 && sp.weight_used != null) {
                                  return Math.round(Math.max(0, sp.label_weight - sp.weight_used) / sp.label_weight * 100);
                                }
                                return null;
                              })();
                              const extHasFillLevel = extTray.tray_type && extTray.remain >= 0;
                              // An RFID spool the AMS still reads filament on wins over an inventory at 0% (#676, #3738)
                              const extResolvedInventoryFill = inventoryFillOverAms(extInventoryFill, extTray);
                              // Slot-assigned-only fill (when spool has no NFC tag but is slot-assigned)
                              const extSlotAssignmentForFill = spoolmanEnabled && !spoolmanLoading
                                ? spoolmanSlotAssignments?.find(a => a.printer_id === printer.id && a.ams_id === 255 && a.tray_id === slotTrayId)
                                : undefined;
                              const extSlotSpoolForFill = extSlotAssignmentForFill
                                ? spoolmanSpools?.find(s => s.id === extSlotAssignmentForFill.spoolman_spool_id)
                                : undefined;
                              const extSlotSpoolFill = (extSlotSpoolForFill && (extSlotSpoolForFill.label_weight ?? 0) > 0)
                                ? Math.round(Math.max(0, (extSlotSpoolForFill.label_weight ?? 0) - extSlotSpoolForFill.weight_used) / (extSlotSpoolForFill.label_weight ?? 1) * 100)
                                : null;
                              const extEffectiveFill = extSpoolmanFill ?? extSlotSpoolFill ?? extResolvedInventoryFill ?? (extHasFillLevel ? extTray.remain : null);
                              const extFillSource = (extSpoolmanFill !== null || extSlotSpoolFill !== null) ? 'spoolman' as const
                                : extResolvedInventoryFill !== null ? 'inventory' as const
                                : extHasFillLevel ? 'ams' as const
                                : undefined;

                              const extFilamentData = {
                                vendor: (isBambuLabSpool(extTray) ? 'Bambu Lab' : 'Generic') as 'Bambu Lab' | 'Generic',
                                profile: extSlotPresetName || (extSlotSpoolForFill ? [extSlotSpoolForFill.brand, extSlotSpoolForFill.slicer_filament_name?.split('@')[0].trim() || extSlotSpoolForFill.material].filter(Boolean).join(' ').trim() : null) || extInventoryAssignment?.spool?.slicer_filament_name || extCloudInfo?.name || extTray.tray_sub_brands || extTray.tray_type || 'Unknown',
                                colorName: getColorName(extTray.tray_color || '', extTray.tray_sub_brands, extTray.tray_info_idx),
                                colorHex: extTray.tray_color || null,
                                kFactor: formatKValue(extTray.k),
                                fillLevel: extEffectiveFill,
                                trayUuid: extTray.tray_uuid || null,
                                tagUid: extTray.tag_uid || null,
                                fillSource: extFillSource,
                              };

                              const isEmpty = !extTray.tray_type;
                              const emptyKind = getEmptySlotKind(extTray);
                              const pending = isEmpty
                                ? pendingSlotSpool(
                                    emptyKind,
                                    spoolmanEnabled ? extSlotSpoolForFill : extInventoryAssignment?.spool,
                                    spoolmanEnabled
                                      ? (extSlotSpoolForFill ? () => onUnassignSpoolmanSpool?.(extSlotSpoolForFill.id) : undefined)
                                      : (extInventoryAssignment ? () => onUnassignSpool?.(printer.id, 255, slotTrayId) : undefined),
                                  )
                                : null;
                              const extSlotContent = (
                                <div title={extName} className={`relative w-full bg-bambu-dark-secondary rounded-lg p-1 text-center ${isEmpty && !pending ? 'opacity-50' : ''} ${isExtActive ? 'ring-2 ring-bambu-green ring-offset-1 ring-offset-bambu-dark' : ''}`}>
                                  {onRackSlot && (
                                    // On the AMS slot: the spool feeds the hotend from its external input.
                                    <span
                                      data-testid="rack-slot-external-marker"
                                      title={t('printers.rackSlotExternal', { label: extLabel })}
                                      className="absolute top-0.5 left-0.5 px-1 py-px text-[length:var(--pc-t8,8px)] font-bold text-bambu-gray bg-bambu-dark-tertiary rounded pointer-events-none leading-none"
                                    >
                                      {t('printers.ext')}
                                    </span>
                                  )}
                                  {/* Color circle: L/R inside on dual-nozzle external (replaces
                                      the separate Ext-L/Ext-R caption that made the row taller than
                                      regular AMS slots), 1-based slot number on single-nozzle. */}
                                  <FilamentSlotCircle
                                    trayColor={extTray.tray_color}
                                    trayType={extTray.tray_type}
                                    isEmpty={isEmpty}
                                    emptyKind={emptyKind}
                                    pendingColor={pending?.colorHex}
                                    slotNumber={trayLayout.rack ? externalHotend(extTrayId) + 1 : isDualNozzle ? (extTrayId === 254 ? 'L' : 'R') : slotTrayId + 1}
                                  />
                                  <div className={`text-[length:var(--pc-t9,9px)] font-bold truncate ${isEmpty && !pending ? 'text-white/40' : 'text-white'}`}>
                                    {extTray.tray_type || pending?.material || t('ams.slotEmpty')}
                                  </div>
                                  <KValueLine k={isEmpty ? null : extTray.k} reserve={anySlotHasKValue} />
                                  <div className="mt-1 h-1.5 bg-black/30 rounded-full overflow-hidden">
                                    {extEffectiveFill !== null && extEffectiveFill >= 0 && !isEmpty && (
                                      <div
                                        className="h-full rounded-full transition-all"
                                        style={{
                                          width: `${extEffectiveFill}%`,
                                          backgroundColor: getFillBarColor(extEffectiveFill),
                                        }}
                                      />
                                    )}
                                  </div>
                                </div>
                              );

                              return (
                                <div
                                  key={extTrayId}
                                  className="relative group w-full"
                                  style={onRackSlot ? { ...filamentSlotStyle, ...rackSlotGridPlacement(onRackSlot.slotNumber) } : filamentSlotStyle}
                                  data-testid={onRackSlot ? 'rack-slot-external' : undefined}
                                >
                                  {!isEmpty ? (
                                    <FilamentHoverCard
                                      data={extFilamentData}
                                      actions={extActions}
                                      spoolman={{
                                        enabled: spoolmanEnabled,
                                        // #1457: slot assignment outranks tag-link (see top-level slot block).
                                        linkedSpoolId: extSlotAssignmentForFill?.spoolman_spool_id
                                          ?? (extTrayTag ? linkedSpools?.[extTrayTag]?.id : undefined),
                                        spoolmanUrl,
                                      }}
                                      inventory={(() => {
                                        if (spoolmanEnabled) {
                                          if (spoolmanLoading) return undefined;
                                          const slotAssignment = extSlotAssignmentForFill;
                                          const spoolmanSpool = extSlotSpoolForFill;
                                          return {
                                            assignedSpool: spoolmanSpool ? {
                                              id: spoolmanSpool.id,
                                              material: spoolmanSpool.material,
                                              subtype: spoolmanSpool.subtype,
                                              brand: spoolmanSpool.brand ?? null,
                                              color_name: spoolmanSpool.color_name ?? null,
                                              color_name_is_synthesized: spoolmanSpool.color_name_is_synthesized,
                                              // The spool's own swatch (#2967). Spoolman carries the
                                              // extra stops but has no effect field at all, so those
                                              // rolls gradient and never shimmer.
                                              rgba: spoolmanSpool.rgba ?? null,
                                              extra_colors: spoolmanSpool.extra_colors ?? null,
                                              effect_type: spoolmanSpool.effect_type ?? null,
                                              remainingWeightGrams: spoolmanSpool.label_weight
                                                ? Math.max(0, Math.round(spoolmanSpool.label_weight - spoolmanSpool.weight_used))
                                                : undefined,
                                            } : null,
                                            onAssignSpool: () => setAssignSpoolModal({
                                              printerId: printer.id,
                                              amsId: 255,
                                              trayId: slotTrayId,
                                              trayInfo: {
                                                type: extTray.tray_type || extFilamentData.profile,
                                                material: extTray.tray_type ?? undefined,
                                                profile: extFilamentData.profile,
                                                color: extFilamentData.colorHex || '',
                                                location: extLabel || t('printers.external'),
                                              },
                                            }),
                                            onUnassignSpool: (spoolmanSpool && !isBambuLabSpool(extTray)) ? () => onUnassignSpoolmanSpool?.(spoolmanSpool.id) : undefined,
                                            isAssigned: !!slotAssignment || isBambuLabSpool(extTray),
                                          };
                                        }
                                        // Spoolman mode with Spoolman down: neither table may be offered
                                        // here, and an assign would write a built-in row (#3430).
                                        if (spoolmanModeOn) return undefined;
                                        const assignment = onGetAssignment?.(printer.id, 255, slotTrayId);
                                        return {
                                          assignedSpool: assignment?.spool ? {
                                            id: assignment.spool.id,
                                            material: assignment.spool.material,
                                            subtype: assignment.spool.subtype,
                                            brand: assignment.spool.brand,
                                            color_name: assignment.spool.color_name,
                                            // The spool's own swatch (#2967).
                                            rgba: assignment.spool.rgba ?? null,
                                            extra_colors: assignment.spool.extra_colors ?? null,
                                            effect_type: assignment.spool.effect_type ?? null,
                                            remainingWeightGrams: Math.max(0, Math.round(assignment.spool.label_weight - assignment.spool.weight_used)),
                                          } : null,
                                          onAssignSpool: () => setAssignSpoolModal({
                                            printerId: printer.id,
                                            amsId: 255,
                                            trayId: slotTrayId,
                                            trayInfo: {
                                              type: extTray.tray_type || extFilamentData.profile,
                                              material: extTray.tray_type ?? undefined,
                                              profile: extFilamentData.profile,
                                              color: extFilamentData.colorHex || '',
                                              location: extLabel || t('printers.external'),
                                            },
                                          }),
                                          onUnassignSpool: (assignment && !isBambuLabSpool(extTray)) ? () => onUnassignSpool?.(printer.id, 255, slotTrayId) : undefined,
                                          ...rfidTagActions(assignment, extTray, 255, slotTrayId, extLabel || t('printers.external')),
                                          isAssigned: !!assignment || isBambuLabSpool(extTray),
                                        };
                                      })()}
                                      configureSlot={{
                                        enabled: hasPermission('printers:control'),
                                        onConfigure: () => setConfigureSlotModal({
                                          amsId: 255,
                                          trayId: slotTrayId,
                                          trayType: extTray.tray_type || undefined,
                                          trayColor: extTray.tray_color || undefined,
                                          traySubBrands: extTray.tray_sub_brands || undefined,
                                          trayInfoIdx: extTray.tray_info_idx || undefined,
                                          extruderId: isDualNozzle ? (extTrayId === 254 ? 1 : 0) : undefined,
                                          caliIdx: extTray.cali_idx,
                                          savedPresetId: slotPresetDescribesTray(extSlotPreset?.preset_id, extTray.tray_info_idx, extSlotPreset?.tray_info_idx) ? extSlotPreset?.preset_id : undefined,
                                          label: trayLayout.rack || extName ? extLabel : undefined,
                                        }),
                                      }}
                                    >
                                      {extSlotContent}
                                    </FilamentHoverCard>
                                  ) : (
                                    <EmptySlotHoverCard
                                      kind={emptyKind ?? undefined}
                                      assigned={pending ?? undefined}
                                      actions={extActions}
                                      configureSlot={{
                                        enabled: hasPermission('printers:control'),
                                        onConfigure: () => setConfigureSlotModal({
                                          amsId: 255,
                                          trayId: slotTrayId,
                                          extruderId: isDualNozzle ? (extTrayId === 254 ? 1 : 0) : undefined,
                                          label: trayLayout.rack || extName ? extLabel : undefined,
                                        }),
                                      }}
                                      onAssignSpool={() => setAssignSpoolModal({
                                        printerId: printer.id,
                                        amsId: 255,
                                        trayId: slotTrayId,
                                        trayInfo: {
                                          type: '',
                                          material: undefined,
                                          profile: '',
                                          color: '',
                                          location: trayLayout.rack || extName ? extLabel : t('printers.externalSlotLocation', { slot: slotTrayId + 1 }),
                                          emptyKind,
                                        },
                                      })}
                                    >
                                      {extSlotContent}
                                    </EmptySlotHoverCard>
                                  )}
                                </div>
                              );
              };

              return (
                <div className="mt-3">
                  {/* Section Header */}
                  <div className="flex items-center gap-2 mb-2">
                    <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">
                      {t('printers.filaments')}
                    </span>
                    <AmsBackupBadge
                      state={status.ams_filament_backup}
                      onClick={() => setAmsBackupModalOpen(true)}
                    />
                    <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                    {/* Offered only when an AMS is present: on a printer that
                        feeds from the external spool alone, hiding it would
                        empty the row entirely (#1782). */}
                    {canHideExternalSpool && (
                      <>
                        <ExternalSpoolToggle
                          hidden={externalSpoolHidden}
                          onClick={toggleExternalSpool}
                        />
                        <div className="w-3 h-[2px] bg-bambu-dark-tertiary" />
                      </>
                    )}
                  </div>

                  {/* AMS Content */}
                  <div className="flex flex-wrap gap-2">
                    {/* Regular AMS units */}
                    {regularAms.map((ams) => {
                      const sideBadge = amsSideBadge(ams.id, amsExtruderMap, amsSwitchInlet, ftsInstalled);
                      const cardAms3h = isAms3hUnit(ams);
                      const cardLabel = getAmsLabel(ams.id, ams.ams_type);
                      const slotIndexes = Array.from({ length: amsUnitSlotCount(ams) }, (_, slotIdx) => slotIdx);
                      // Slots in one row: four.
                      const cardColumns = Math.max(4, slotIndexes.length);
                      // A rack AMS staggers its slots in two rows, as on the unit:
                      // the AMS 3H nine (five slots wide), the AMS 3P seven (four
                      // slots wide, so it fits a phone and an M card, #3899).
                      const cardRack = cardAms3h || isAms3pUnit(ams);
                      const rackColumns = rackSlotGridColumns(slotIndexes.length);
                      // The AMS 3H dryer box around its two back-row slots, with the
                      // dryer's own humidity and temperature.
                      const ams3hDrySlots = cardAms3h ? (ams.dryer_slots ?? []) : [];
                      const ams3hDryer = cardAms3h ? ams3hDryerGridColumns(ams3hDrySlots) : null;
                      const ams3hDryerActive = ams.dry_time > 0 || (ams.dry_status >= 1 && ams.dry_status <= 4);
                      const ams3hDryerTitle = ams3hDrySlots.length === 2
                        ? t('printers.drying.ams3hDryerSlots', { a: ams3hDrySlots[0] + 1, b: ams3hDrySlots[1] + 1 })
                        : undefined;
                      const ams3hDryerTrays = ams3hDrySlots
                        .map((slotIdx) => trayForSlot(ams.tray, slotIdx))
                        .filter((tray): tray is AMSTray => tray !== undefined);

                      return (
                        // A rack AMS card is its half-slot columns wide: the AMS 3H's ten are five slots and nine gaps.
                        <div key={ams.id} style={cardRack ? getAmsCardStyle(rackColumns / 2, rackColumns - 1) : getAmsCardStyle(cardColumns)} className="min-w-0 p-2 bg-bambu-dark rounded-[10px] space-y-1">
                            {/* Header: Label + Stats (no icon) */}
                            <div className="flex w-full min-h-7 items-center justify-between gap-2 rounded-lg bg-bambu-dark-secondary px-2 py-1">
                              <div className="flex min-w-0 flex-1 items-center gap-1.5">
                                {/* AMS name — hover to see serial, firmware, and edit friendly name */}
                                <AmsNameHoverCard
                                  ams={ams}
                                  printerId={printer.id}
                                  label={cardLabel}
                                  amsLabels={amsLabels}
                                  canEdit={hasPermission('printers:update')}
                                  onSaved={refetchAmsLabels}
                                >
                                  <span className="block truncate text-[length:var(--pc-t10,10px)] text-white font-medium cursor-default select-none">
                                    {amsLabels?.[ams.id] || cardLabel}
                                  </span>
                                </AmsNameHoverCard>
                                {sideBadge?.kind === 'inlet' ? (
                                  <InletBadge
                                    inlet={sideBadge.inlet}
                                    title={t('printers.amsSwitchInletTooltip', {
                                      inlet: sideBadge.inlet,
                                      side: FTS_INLET_SIDE[sideBadge.inlet],
                                    })}
                                  />
                                ) : isDualNozzle && sideBadge?.kind === 'nozzle' ? (
                                  <NozzleBadge side={sideBadge.side} />
                                ) : null}
                              </div>
                              {(ams.humidity != null || ams.temp != null) && (
                                <div className="flex shrink-0 items-center gap-1.5">
                                  {ams.humidity != null && (
                                    <HumidityIndicator
                                      humidity={ams.humidity}
                                      goodThreshold={amsThresholds?.humidityGood}
                                      fairThreshold={amsThresholds?.humidityFair}
                                      onClick={() => setAmsHistoryModal({
                                        amsId: ams.id,
                                        amsLabel: cardLabel,
                                        mode: 'humidity',
                                      })}
                                      compact
                                    />
                                  )}
                                  {ams.temp != null && (
                                    <div className="mr-1">
                                      <TemperatureIndicator
                                        temp={ams.temp}
                                        goodThreshold={amsThresholds?.tempGood}
                                        fairThreshold={amsThresholds?.tempFair}
                                        onClick={() => setAmsHistoryModal({
                                          amsId: ams.id,
                                          amsLabel: cardLabel,
                                          mode: 'temperature',
                                        })}
                                        compact
                                      />
                                    </div>
                                  )}
                                  {/* Drying button — only for AMS 2 Pro (n3f) and AMS-HT (n3s).
                                      Screen-only models (P1 series) keep the control but can't
                                      be commanded: it stays disabled and says why (#2533). */}
                                  {(status.supports_drying || status.drying_screen_only) && (ams.module_type === 'n3f' || ams.module_type === 'n3s' || isAms3hUnit(ams)) && hasPermission('printers:control') && (
                                    <button
                                      disabled={status.drying_screen_only || !!(ams.dry_sf_reason?.length && ams.dry_time === 0)}
                                      onClick={(e) => {
                                        // While drying the button opens the running cycle
                                        // with Stop, rather than stopping it on the click (#3892).
                                        if (dryingPopoverAmsId === ams.id) {
                                          setDryingPopoverAmsId(null);
                                        } else {
                                          openDryingPopover(
                                            ams,
                                            e.currentTarget as HTMLElement,
                                            ams3hDrySlots.length > 0 ? { slots: ams3hDrySlots, trays: ams3hDryerTrays } : undefined,
                                            ams.dry_time > 0 ? 'status' : 'start',
                                            // A click from Enter or Space has no pointer press.
                                            e.detail === 0,
                                          );
                                        }
                                      }}
                                      className={`ml-1 flex items-center gap-0.5 px-1 py-0.5 rounded text-[length:var(--pc-t9,9px)] transition-colors ${
                                        ams.dry_time > 0
                                          ? 'bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400'
                                          : status.drying_screen_only || ams.dry_sf_reason?.length
                                            ? 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed'
                                            : 'bg-bambu-dark text-bambu-gray hover:text-white hover:bg-bambu-dark/80'
                                      }`}
                                      title={status.drying_screen_only ? t('printers.drying.screenOnly') : ams.dry_time > 0 ? t('printers.drying.statusTitle') : ams.dry_sf_reason?.length ? t(dryingBlockedKey(ams.dry_sf_reason)) : t('printers.drying.start')}
                                    >
                                      <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                    </button>
                                  )}
                                  {/* Rack AMS Unload all (H3C #3531, P3C #3737): only while a slot's filament is in its hotend. */}
                                  {cardRack && rackHasLoadedSlot(ams) && hasPermission('printers:control') && (
                                    <button
                                      disabled={status.state === 'RUNNING' || unloadAllAmsMutation.isPending}
                                      onClick={() => setUnloadAllUnit(getAmsLabel(ams.id, ams.ams_type))}
                                      className={`ml-1 flex items-center gap-0.5 px-1 py-0.5 rounded text-[length:var(--pc-t9,9px)] transition-colors ${
                                        status.state === 'RUNNING'
                                          ? 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed'
                                          : 'bg-bambu-dark text-bambu-gray hover:text-white hover:bg-bambu-dark/80'
                                      }`}
                                      title={status.state === 'RUNNING' ? t('printers.bedJog.disabledWhilePrinting') : t('printers.ams.unloadAll')}
                                      aria-label={t('printers.ams.unloadAll')}
                                    >
                                      <LogOut className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                    </button>
                                  )}
                                </div>
                              )}
                            </div>
                            {/* Drying status bar. A dry_time whose countdown is not
                                ticking, with no active drying phase (a parked command —
                                e.g. an H2D mid-print already powering other drying — or
                                a paused cycle), is shown as "not running", not as an
                                active cycle: the amber badge claiming a running dry
                                that the AMS never began is how this was found. */}
                            {ams.dry_time > 0 && ams.dry_countdown_stalled && (
                              <div className="flex items-center gap-2 rounded-lg bg-slate-100 dark:bg-slate-500/10 px-2 py-1 text-[length:var(--pc-t9,9px)]" title={t('printers.drying.notRunningHint')}>
                                <Hourglass className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-slate-500 dark:text-slate-400 shrink-0" />
                                <span className="text-slate-600 dark:text-slate-300 font-medium">{t('printers.drying.notRunning')}</span>
                                {ams.dry_filament && (
                                  <span className="text-slate-500/90 dark:text-slate-400/80">
                                    {ams.dry_target_temp != null
                                      ? t('printers.drying.targetSummary', { filament: ams.dry_filament, temp: ams.dry_target_temp })
                                      : ams.dry_filament}
                                  </span>
                                )}
                                {!status.drying_screen_only && (
                                  <button
                                    onClick={() => stopDryingMutation.mutate(ams.id)}
                                    disabled={stopDryingMutation.isPending}
                                    className="ml-auto text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors disabled:opacity-50"
                                    title={t('printers.drying.stop')}
                                  >
                                    <X className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                  </button>
                                )}
                              </div>
                            )}
                            {ams.dry_time > 0 && !ams.dry_countdown_stalled && (
                              <div className="flex items-center gap-2 rounded-lg bg-amber-50 dark:bg-amber-500/10 px-2 py-1 text-[length:var(--pc-t9,9px)]">
                                <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-amber-600 dark:text-amber-400 shrink-0" />
                                <span className="text-amber-700 dark:text-amber-400 font-medium">{t('printers.drying.active')}</span>
                                {/* The temperature is only ever known from the target we
                                    cached when sending the command — the filament can also
                                    be read off a uniformly loaded unit, so it can outlive
                                    the temperature (#2759). */}
                                {ams.dry_filament && (
                                  <span className="text-amber-700/80 dark:text-amber-300/70">
                                    {ams.dry_target_temp != null
                                      ? t('printers.drying.targetSummary', { filament: ams.dry_filament, temp: ams.dry_target_temp })
                                      : ams.dry_filament}
                                  </span>
                                )}
                                <span className="text-amber-700/80 dark:text-amber-300/70">
                                  {t('printers.drying.timeRemaining', {
                                    time: ams.dry_time >= 60
                                      ? `${Math.floor(ams.dry_time / 60)}h ${ams.dry_time % 60}m`
                                      : `${ams.dry_time}m`
                                  })}
                                </span>
                                {/* A cycle on a screen-only model was started at the printer
                                    and can only be stopped there (#2533). */}
                                {!status.drying_screen_only && (
                                  <button
                                    onClick={() => stopDryingMutation.mutate(ams.id)}
                                    disabled={stopDryingMutation.isPending}
                                    className="ml-auto text-amber-700 dark:text-amber-400 hover:text-amber-900 dark:hover:text-amber-300 transition-colors disabled:opacity-50"
                                    title={t('printers.drying.stop')}
                                  >
                                    <X className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                  </button>
                                )}
                              </div>
                            )}
                            {/* Slots grid: 4 columns - always render 4 slots (a rack AMS staggers its own) */}
                            <div className="grid w-full gap-1" style={cardRack ? rackSlotGridStyle(rackColumns) : slotGridStyle(cardColumns)}>
                              {ams3hDryer && (
                                <div
                                  aria-hidden="true"
                                  data-testid="ams3h-dryer"
                                  className={`rounded-lg pointer-events-none transition-colors ${ams3hDryerActive ? 'bg-amber-500/15 ring-1 ring-amber-500/40' : 'bg-bambu-dark-tertiary/60'}`}
                                  style={{ gridRow: 1, gridColumn: `${ams3hDryer.start} / ${ams3hDryer.end}`, margin: '-0.125rem' }}
                                />
                              )}
                              {ams3hDryer?.info != null && (
                                <div
                                  title={ams3hDryerTitle}
                                  data-testid="ams3h-dryer-info"
                                  className="flex flex-col items-center justify-center gap-0.5 text-[length:var(--pc-t9,9px)] leading-none text-bambu-gray"
                                  style={{ gridRow: 1, gridColumn: `${ams3hDryer.info} / span 1` }}
                                >
                                  <Flame className={`w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] ${ams3hDryerActive ? 'text-amber-500 dark:text-amber-400' : 'text-bambu-gray'}`} />
                                  {ams.dryer_humidity != null && <span>{ams.dryer_humidity}%</span>}
                                  {ams.dryer_temp != null && <span>{Math.round(ams.dryer_temp)}°</span>}
                                </div>
                              )}
                              {slotIndexes.map((slotIdx) => {
                                // Find tray data for this slot (may be undefined if data incomplete)
                                const tray = trayForSlot(ams.tray, slotIdx);
                                const hasFillLevel = tray?.tray_type && tray.remain >= 0;
                                const isEmpty = !tray?.tray_type;
                                const emptyKind = getEmptySlotKind(tray);
                                // Check if this is the currently loaded tray
                                // Global tray ID = ams.id * 4 + slot index (for standard AMS, utils/trayIds)
                                const globalTrayId = getGlobalTrayId(ams.id, slotIdx, false, ams.ams_type);
                                const isActive = effectiveTrayNow === globalTrayId;
                                // Runout guidance (#2587): the slot the paused print now
                                // expects filament in, and the slot that ran out.
                                const isExpectedSlot = expectedTray !== null && expectedTray === globalTrayId;
                                const isRanOutSlot = previousTray !== null && previousTray === globalTrayId;
                                // Get cloud preset info if available
                                const cloudInfo = tray?.tray_info_idx ? filamentInfo?.[tray.tray_info_idx] : null;
                                // Get saved slot preset mapping (for user-configured slots)
                                const slotPreset = slotPresets?.[globalTrayId];
                                // Only trusted while it still describes what the printer reports in the
                                // slot: the row survives a spool swap, and the display chain below puts
                                // it ahead of the live filament id (see slotPresetDescribesTray).
                                const slotPresetName = slotPresetDescribesTray(slotPreset?.preset_id, tray?.tray_info_idx, slotPreset?.tray_info_idx)
                                  ? slotPreset?.preset_name
                                  : undefined;

                                // Fill level fallback chain: Spoolman → Inventory → AMS remain
                                const trayTag = (tray?.tray_uuid || tray?.tag_uid || getFallbackSpoolTag(printer.serial_number, ams.id, slotIdx))?.toUpperCase();
                                const linkedSpool = trayTag ? linkedSpools?.[trayTag] : undefined;
                                const spoolmanFill = getSpoolmanFillLevel(linkedSpool);
                                // Slot-assigned-only spool fill (no tag link required)
                                const slotAssignmentForFill = spoolmanEnabled && !spoolmanLoading
                                  ? spoolmanSlotAssignments?.find(a => a.printer_id === printer.id && a.ams_id === ams.id && a.tray_id === slotIdx)
                                  : undefined;
                                const slotSpoolForFill = slotAssignmentForFill
                                  ? spoolmanSpools?.find(s => s.id === slotAssignmentForFill.spoolman_spool_id)
                                  : undefined;
                                const slotSpoolFill = (slotSpoolForFill && (slotSpoolForFill.label_weight ?? 0) > 0)
                                  ? Math.round(Math.max(0, (slotSpoolForFill.label_weight ?? 0) - slotSpoolForFill.weight_used) / (slotSpoolForFill.label_weight ?? 1) * 100)
                                  : null;
                                const inventoryAssignment = onGetAssignment?.(printer.id, ams.id, slotIdx);
                                const inventoryFill = (() => {
                                  const sp = inventoryAssignment?.spool;
                                  if (sp && sp.label_weight > 0 && sp.weight_used != null) {
                                    return Math.round(Math.max(0, sp.label_weight - sp.weight_used) / sp.label_weight * 100);
                                  }
                                  return null;
                                })();
                                // An RFID spool the AMS still reads filament on wins over an inventory at 0% (#676, #3738)
                                const resolvedInventoryFill = inventoryFillOverAms(inventoryFill, tray);
                                const effectiveFill = spoolmanFill ?? slotSpoolFill ?? resolvedInventoryFill ?? (hasFillLevel ? tray.remain : null);
                                const fillSource = (spoolmanFill !== null || slotSpoolFill !== null) ? 'spoolman' as const
                                  : resolvedInventoryFill !== null ? 'inventory' as const
                                  : hasFillLevel ? 'ams' as const
                                  : undefined;

                                // Build filament data for hover card
                                const filamentData = tray?.tray_type ? {
                                  vendor: (isBambuLabSpool(tray) ? 'Bambu Lab' : 'Generic') as 'Bambu Lab' | 'Generic',
                                  // Spoolman spool name wins over cloud lookup so a slot bound to
                                  // a Spoolman spool shows that spool's preset name (e.g. "Devil
                                  // Design PLA") instead of whatever the printer's filament_id
                                  // resolves to in the cloud catalog (often "Generic PLA" for
                                  // P-prefix local presets). Spoolman's filament.name is just the
                                  // material+subtype ("PLA Basic"); prepend the spool's brand so
                                  // the hover card shows "Devil Design PLA Basic" rather than the
                                  // vendor-less form. Strip the "@<printer>..." suffix that
                                  // BambuStudio appends to user-preset names.
                                  profile: slotPresetName || (slotSpoolForFill ? [slotSpoolForFill.brand, slotSpoolForFill.slicer_filament_name?.split('@')[0].trim() || slotSpoolForFill.material].filter(Boolean).join(' ').trim() : null) || inventoryAssignment?.spool?.slicer_filament_name || cloudInfo?.name || tray.tray_sub_brands || tray.tray_type,
                                  colorName: getColorName(tray.tray_color || '', tray.tray_sub_brands, tray.tray_info_idx),
                                  colorHex: tray.tray_color || null,
                                  kFactor: formatKValue(tray.k),
                                  fillLevel: effectiveFill,
                                  trayUuid: tray.tray_uuid || null,
                                  tagUid: tray.tag_uid || null,
                                  fillSource,
                                } : null;

                                // Check if this specific slot is being refreshed
                                const isRefreshing = refreshingSlot?.amsId === ams.id &&
                                  refreshingSlot?.slotId === slotIdx;

                                // #1762 (comment 2): which print-slot is mapped to THIS AMS slot.
                                const activePrintSlotIdx = activeMapping.indexOf(globalTrayId);
                                const activePrintSlotLabel = activePrintSlotIdx >= 0
                                  ? `P${activePrintSlotIdx + 1}`
                                  : null;
                                const pending = isEmpty
                                  ? pendingSlotSpool(
                                      emptyKind,
                                      spoolmanEnabled ? slotSpoolForFill : inventoryAssignment?.spool,
                                      spoolmanEnabled
                                        ? (slotSpoolForFill ? () => onUnassignSpoolmanSpool?.(slotSpoolForFill.id) : undefined)
                                        : (inventoryAssignment ? () => onUnassignSpool?.(printer.id, ams.id, slotIdx) : undefined),
                                      // As the drying plan counts it, from either inventory (#3892).
                                      isDryerSlot(ams, slotIdx),
                                    )
                                  : null;
                                // An empty rack slot whose hotend is fed from its external input
                                // shows that spool, marked "Ext", as Bambu Studio does (#3927): a
                                // spool drying in the slot without being fed in sits there. Only a
                                // physically empty slot: one holding a spool the printer can't
                                // identify stays "?". Only the display: the tile acts on the input,
                                // which still counts as an external spool for prints and usage (#3558).
                                const rackExternal = cardRack && emptyKind === 'physical'
                                  ? rackExternalForSlot(status.vt_tray, slotIdx)
                                  : undefined;
                                if (rackExternal) return renderExternalTile(rackExternal, { slotNumber: slotIdx + 1 });
                                // Slot visual content (goes inside hover card)
                                const slotVisual = (
                                  <div
                                    className={`relative w-full bg-bambu-dark-secondary rounded-lg p-1 text-center ${isEmpty && !pending ? 'opacity-50' : ''} ${
                                      isExpectedSlot
                                        ? 'ring-2 ring-amber-400 ring-offset-1 ring-offset-bambu-dark animate-pulse'
                                        : isRanOutSlot
                                          ? 'ring-2 ring-red-500/60 ring-offset-1 ring-offset-bambu-dark'
                                          : isActive
                                            ? 'ring-2 ring-bambu-green ring-offset-1 ring-offset-bambu-dark'
                                            : ''
                                    }`}
                                  >
                                    {isExpectedSlot && (
                                      <span
                                        aria-label={t('printers.expectedSlot.ariaLabel', { n: slotIdx + 1 })}
                                        title={t('printers.expectedSlot.title')}
                                        className="absolute top-0.5 left-0.5 px-1 py-px text-[length:var(--pc-t8,8px)] font-bold text-bambu-dark bg-amber-400 rounded pointer-events-none leading-none"
                                      >
                                        ↓
                                      </span>
                                    )}
                                    {activePrintSlotLabel && (
                                      <span
                                        aria-label={t('printers.activeJobSlot.ariaLabel', { n: activePrintSlotIdx + 1 })}
                                        title={t('printers.activeJobSlot.title', { n: activePrintSlotIdx + 1 })}
                                        className="absolute top-0.5 right-0.5 px-1 py-px text-[length:var(--pc-t8,8px)] font-bold text-bambu-dark bg-bambu-green rounded pointer-events-none leading-none"
                                      >
                                        {activePrintSlotLabel}
                                      </span>
                                    )}
                                    {/* Filament color circle with 1-based slot number centered inside */}
                                    <FilamentSlotCircle
                                      trayColor={tray?.tray_color}
                                      trayType={tray?.tray_type}
                                      isEmpty={isEmpty}
                                      emptyKind={emptyKind}
                                      pendingColor={pending?.colorHex}
                                      slotNumber={slotIdx + 1}
                                    />
                                    <div className="text-[length:var(--pc-t9,9px)] text-white font-bold truncate">
                                      {tray?.tray_type || pending?.material || t(emptyKind === 'reset' ? 'ams.slotUnconfigured' : 'ams.slotEmpty')}
                                    </div>
                                    <KValueLine k={filamentData ? tray?.k : null} reserve={anySlotHasKValue} />
                                    {/* Fill bar */}
                                    <div className="mt-1 h-1.5 bg-black/30 rounded-full overflow-hidden">
                                      {effectiveFill !== null && effectiveFill >= 0 && !isEmpty && tray && (
                                        <div
                                          className="h-full rounded-full transition-all"
                                          style={{
                                            width: `${effectiveFill}%`,
                                            backgroundColor: getFillBarColor(effectiveFill),
                                          }}
                                        />
                                      )}
                                    </div>
                                  </div>
                                );

                                // Wrapper with menu button, dropdown, and loading overlay (outside hover card)
                                return (
                                  <div key={slotIdx} className="relative group w-full" style={cardRack ? { ...filamentSlotStyle, ...rackSlotGridPlacement(slotIdx + 1) } : filamentSlotStyle}>
                                    {/* Loading overlay during RFID re-read */}
                                    {isRefreshing && (
                                      <div className="absolute inset-0 bg-bambu-dark-tertiary/80 rounded flex items-center justify-center z-20">
                                        <RefreshCw className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] text-bambu-green animate-spin" />
                                      </div>
                                    )}
                                    {/* Hover card wraps only the visual content */}
                                    {filamentData ? (
                                      <FilamentHoverCard
                                        data={filamentData}
                                        actions={renderAmsSlotActions({
                                          amsId: ams.id,
                                          slotId: slotIdx,
                                          loadTrayId: globalTrayId,
                                          isRefreshing,
                                        })}
                                        spoolman={{
                                          enabled: spoolmanEnabled,
                                          // #1457: slot assignment is the user's most explicit action — it must
                                          // outrank the tag-link, which can be stale when a non-RFID slot's
                                          // fallback tag is still attached to a previous spool in Spoolman.
                                          linkedSpoolId: slotAssignmentForFill?.spoolman_spool_id
                                            ?? (trayTag ? linkedSpools?.[trayTag]?.id : undefined),
                                          spoolmanUrl,
                                        }}
                                        inventory={(() => {
                                          if (spoolmanEnabled) {
                                            if (spoolmanLoading) return undefined;
                                            const slotAssignment = slotAssignmentForFill;
                                            const spoolmanSpool = slotSpoolForFill;
                                            return {
                                              assignedSpool: spoolmanSpool ? {
                                                id: spoolmanSpool.id,
                                                material: spoolmanSpool.material,
                                                subtype: spoolmanSpool.subtype,
                                                brand: spoolmanSpool.brand ?? null,
                                                color_name: spoolmanSpool.color_name ?? null,
                                                color_name_is_synthesized: spoolmanSpool.color_name_is_synthesized,
                                                // The spool's own swatch (#2967). Spoolman carries the
                                                // extra stops but has no effect field at all, so those
                                                // rolls gradient and never shimmer.
                                                rgba: spoolmanSpool.rgba ?? null,
                                                extra_colors: spoolmanSpool.extra_colors ?? null,
                                                effect_type: spoolmanSpool.effect_type ?? null,
                                                remainingWeightGrams: spoolmanSpool.label_weight
                                                  ? Math.max(0, Math.round(spoolmanSpool.label_weight - spoolmanSpool.weight_used))
                                                  : undefined,
                                              } : null,
                                              onAssignSpool: () => setAssignSpoolModal({
                                                printerId: printer.id,
                                                amsId: ams.id,
                                                trayId: slotIdx,
                                                trayInfo: {
                                                  type: tray?.tray_type || filamentData.profile,
                                                  material: tray?.tray_type ?? undefined,
                                                  profile: filamentData.profile,
                                                  color: filamentData.colorHex || '',
                                                  location: t('configureAmsSlot.slotLabel', { ams: cardLabel, slot: slotIdx + 1 }),
                                                },
                                              }),
                                              onUnassignSpool: (spoolmanSpool && !isBambuLabSpool(tray)) ? () => onUnassignSpoolmanSpool?.(spoolmanSpool.id) : undefined,
                                              isAssigned: !!slotAssignment || isBambuLabSpool(tray),
                                            };
                                          }
                                          // Spoolman mode with Spoolman down: neither table may be offered
                                          // here, and an assign would write a built-in row (#3430).
                                          if (spoolmanModeOn) return undefined;
                                          const assignment = onGetAssignment?.(printer.id, ams.id, slotIdx);
                                          return {
                                            assignedSpool: assignment?.spool ? {
                                              id: assignment.spool.id,
                                              material: assignment.spool.material,
                                              subtype: assignment.spool.subtype,
                                              brand: assignment.spool.brand,
                                              color_name: assignment.spool.color_name,
                                              // The spool's own swatch (#2967).
                                              rgba: assignment.spool.rgba ?? null,
                                              extra_colors: assignment.spool.extra_colors ?? null,
                                              effect_type: assignment.spool.effect_type ?? null,
                                              remainingWeightGrams: Math.max(0, Math.round(assignment.spool.label_weight - assignment.spool.weight_used)),
                                            } : null,
                                            onAssignSpool: () => setAssignSpoolModal({
                                              printerId: printer.id,
                                              amsId: ams.id,
                                              trayId: slotIdx,
                                              trayInfo: {
                                                type: tray?.tray_type || filamentData.profile,
                                                material: tray?.tray_type ?? undefined,
                                                profile: filamentData.profile,
                                                color: filamentData.colorHex || '',
                                                location: t('configureAmsSlot.slotLabel', { ams: cardLabel, slot: slotIdx + 1 }),
                                              },
                                            }),
                                            onUnassignSpool: (assignment && !isBambuLabSpool(tray)) ? () => onUnassignSpool?.(printer.id, ams.id, slotIdx) : undefined,
                                            ...rfidTagActions(assignment, tray, ams.id, slotIdx, t('configureAmsSlot.slotLabel', { ams: cardLabel, slot: slotIdx + 1 })),
                                            isAssigned: !!assignment || isBambuLabSpool(tray),
                                          };
                                        })()}
                                        configureSlot={{
                                          enabled: hasPermission('printers:control'),
                                          onConfigure: () => setConfigureSlotModal({
                                            amsId: ams.id,
                                            trayId: slotIdx,
                                            trayType: tray?.tray_type || undefined,
                                            trayColor: tray?.tray_color || undefined,
                                            traySubBrands: tray?.tray_sub_brands || undefined,
                                            trayInfoIdx: tray?.tray_info_idx || undefined,
                                            extruderId: resolveSlotExtruder(ams.id, tray?.id ?? 0, amsExtruderMap, amsSwitchInlet),
                                            caliIdx: tray?.cali_idx,
                                            savedPresetId: slotPresetDescribesTray(slotPreset?.preset_id, tray?.tray_info_idx, slotPreset?.tray_info_idx) ? slotPreset?.preset_id : undefined,
                                          }),
                                        }}
                                      >
                                        {slotVisual}
                                      </FilamentHoverCard>
                                    ) : (
                                      <EmptySlotHoverCard
                                        kind={emptyKind ?? undefined}
                                        assigned={pending ?? undefined}
                                        actions={renderAmsSlotActions({
                                          amsId: ams.id,
                                          slotId: slotIdx,
                                          loadTrayId: globalTrayId,
                                          isRefreshing,
                                        })}
                                        configureSlot={{
                                          enabled: hasPermission('printers:control'),
                                          onConfigure: () => setConfigureSlotModal({
                                            amsId: ams.id,
                                            trayId: slotIdx,
                                            extruderId: resolveSlotExtruder(ams.id, tray?.id ?? 0, amsExtruderMap, amsSwitchInlet),
                                          }),
                                        }}
                                        onAssignSpool={() => setAssignSpoolModal({
                                          printerId: printer.id,
                                          amsId: ams.id,
                                          trayId: slotIdx,
                                          trayInfo: {
                                            type: '',
                                            material: undefined,
                                            profile: '',
                                            color: '',
                                            location: t('configureAmsSlot.slotLabel', { ams: cardLabel, slot: slotIdx + 1 }),
                                            emptyKind,
                                          },
                                        })}
                                      >
                                        {slotVisual}
                                      </EmptySlotHoverCard>
                                    )}
                                  </div>
                                );
                              })}
                            </div>
                        </div>
                      );
                    })}
                    {/* HT AMS units */}
                    {htAms.map((ams) => {
                      const sideBadge = amsSideBadge(ams.id, amsExtruderMap, amsSwitchInlet, ftsInstalled);
                      const tray = ams.tray[0];
                      const hasFillLevel = tray?.tray_type && tray.remain >= 0;
                      const isEmpty = !tray?.tray_type;
                      const emptyKind = getEmptySlotKind(tray);
                      // Check if this is the currently loaded tray
                      const globalTrayId = getGlobalTrayId(ams.id, tray?.id ?? 0, false);
                      const isActive = effectiveTrayNow === globalTrayId;
                      // Runout guidance (#2587): expected / ran-out slot on this HT unit.
                      const isExpectedSlot = expectedTray !== null && expectedTray === globalTrayId;
                      const isRanOutSlot = previousTray !== null && previousTray === globalTrayId;
                      // Get cloud preset info if available
                      const cloudInfo = tray?.tray_info_idx ? filamentInfo?.[tray.tray_info_idx] : null;
                      // Get saved slot preset mapping (for user-configured slots)
                      const slotPreset = slotPresets?.[globalTrayId];
                      // Only trusted while it still describes what the printer reports in the
                      // slot: the row survives a spool swap, and the display chain below puts
                      // it ahead of the live filament id (see slotPresetDescribesTray).
                      const slotPresetName = slotPresetDescribesTray(slotPreset?.preset_id, tray?.tray_info_idx, slotPreset?.tray_info_idx)
                        ? slotPreset?.preset_name
                        : undefined;
                      const htSlotId = tray?.id ?? 0;

                        // Fill level fallback chain: Spoolman → Inventory → AMS remain
                        const htTrayTag = (tray?.tray_uuid || tray?.tag_uid || getFallbackSpoolTag(printer.serial_number, ams.id, htSlotId))?.toUpperCase();
                        const htLinkedSpool = htTrayTag ? linkedSpools?.[htTrayTag] : undefined;
                        const htSpoolmanFill = getSpoolmanFillLevel(htLinkedSpool);
                        const htInventoryAssignment = onGetAssignment?.(printer.id, ams.id, htSlotId);
                        const htInventoryFill = (() => {
                          const sp = htInventoryAssignment?.spool;
                          if (sp && sp.label_weight > 0 && sp.weight_used != null) {
                            return Math.round(Math.max(0, sp.label_weight - sp.weight_used) / sp.label_weight * 100);
                          }
                          return null;
                        })();
                        // An RFID spool the AMS still reads filament on wins over an inventory at 0% (#676, #3738)
                        const htResolvedInventoryFill = inventoryFillOverAms(htInventoryFill, tray);
                        // Slot-assigned-only fill (when spool has no NFC tag but is slot-assigned)
                        const htSlotAssignmentForFill = spoolmanEnabled && !spoolmanLoading
                          ? spoolmanSlotAssignments?.find(a => a.printer_id === printer.id && a.ams_id === ams.id && a.tray_id === htSlotId)
                          : undefined;
                        const htSlotSpoolForFill = htSlotAssignmentForFill
                          ? spoolmanSpools?.find(s => s.id === htSlotAssignmentForFill.spoolman_spool_id)
                          : undefined;
                        const htSlotSpoolFill = (htSlotSpoolForFill && (htSlotSpoolForFill.label_weight ?? 0) > 0)
                          ? Math.round(Math.max(0, (htSlotSpoolForFill.label_weight ?? 0) - htSlotSpoolForFill.weight_used) / (htSlotSpoolForFill.label_weight ?? 1) * 100)
                          : null;
                        const htEffectiveFill = htSpoolmanFill ?? htSlotSpoolFill ?? htResolvedInventoryFill ?? (hasFillLevel ? tray.remain : null);
                        const htFillSource = (htSpoolmanFill !== null || htSlotSpoolFill !== null) ? 'spoolman' as const
                          : htResolvedInventoryFill !== null ? 'inventory' as const
                          : hasFillLevel ? 'ams' as const
                          : undefined;

                        // Build filament data for hover card
                        const filamentData = tray?.tray_type ? {
                          vendor: (isBambuLabSpool(tray) ? 'Bambu Lab' : 'Generic') as 'Bambu Lab' | 'Generic',
                          profile: slotPresetName || (htSlotSpoolForFill ? [htSlotSpoolForFill.brand, htSlotSpoolForFill.slicer_filament_name?.split('@')[0].trim() || htSlotSpoolForFill.material].filter(Boolean).join(' ').trim() : null) || htInventoryAssignment?.spool?.slicer_filament_name || cloudInfo?.name || tray.tray_sub_brands || tray.tray_type,
                          colorName: getColorName(tray.tray_color || '', tray.tray_sub_brands, tray.tray_info_idx),
                          colorHex: tray.tray_color || null,
                          kFactor: formatKValue(tray.k),
                          fillLevel: htEffectiveFill,
                          trayUuid: tray.tray_uuid || null,
                          tagUid: tray.tag_uid || null,
                          fillSource: htFillSource,
                        } : null;

                        // Check if this specific slot is being refreshed
                        const isHtRefreshing = refreshingSlot?.amsId === ams.id &&
                          refreshingSlot?.slotId === htSlotId;

                        // #1762 (comment 2): active print-slot index for this HT slot.
                        const htActivePrintSlotIdx = activeMapping.indexOf(globalTrayId);
                        const htActivePrintSlotLabel = htActivePrintSlotIdx >= 0
                          ? `P${htActivePrintSlotIdx + 1}`
                          : null;
                        const pending = isEmpty
                          ? pendingSlotSpool(
                              emptyKind,
                              spoolmanEnabled ? htSlotSpoolForFill : htInventoryAssignment?.spool,
                              spoolmanEnabled
                                ? (htSlotSpoolForFill ? () => onUnassignSpoolmanSpool?.(htSlotSpoolForFill.id) : undefined)
                                : (htInventoryAssignment ? () => onUnassignSpool?.(printer.id, ams.id, htSlotId) : undefined),
                              // As the drying plan counts it, from either inventory (#3892).
                              isDryerSlot(ams, htSlotId),
                            )
                          : null;
                        // Slot visual content (goes inside hover card)
                        const slotVisual = (
                          <div
                            className={`relative w-full bg-bambu-dark-secondary rounded-lg p-1 text-center ${isEmpty && !pending ? 'opacity-50' : ''} ${
                              isExpectedSlot
                                ? 'ring-2 ring-amber-400 ring-offset-1 ring-offset-bambu-dark animate-pulse'
                                : isRanOutSlot
                                  ? 'ring-2 ring-red-500/60 ring-offset-1 ring-offset-bambu-dark'
                                  : isActive
                                    ? 'ring-2 ring-bambu-green ring-offset-1 ring-offset-bambu-dark'
                                    : ''
                            }`}
                          >
                            {isExpectedSlot && (
                              <span
                                aria-label={t('printers.expectedSlot.ariaLabel', { n: 1 })}
                                title={t('printers.expectedSlot.title')}
                                className="absolute top-0.5 left-0.5 px-1 py-px text-[length:var(--pc-t8,8px)] font-bold text-bambu-dark bg-amber-400 rounded pointer-events-none leading-none"
                              >
                                ↓
                              </span>
                            )}
                            {htActivePrintSlotLabel && (
                              <span
                                aria-label={t('printers.activeJobSlot.ariaLabel', { n: htActivePrintSlotIdx + 1 })}
                                title={t('printers.activeJobSlot.title', { n: htActivePrintSlotIdx + 1 })}
                                className="absolute top-0.5 right-0.5 px-1 py-px text-[length:var(--pc-t8,8px)] font-bold text-bambu-dark bg-bambu-green rounded pointer-events-none leading-none"
                              >
                                {htActivePrintSlotLabel}
                              </span>
                            )}
                            {/* Filament color circle with 1-based slot number centered inside */}
                            <FilamentSlotCircle
                              trayColor={tray?.tray_color}
                              trayType={tray?.tray_type}
                              isEmpty={isEmpty}
                              emptyKind={emptyKind}
                              pendingColor={pending?.colorHex}
                              slotNumber={1}
                            />
                            <div className="text-[length:var(--pc-t9,9px)] text-white font-bold truncate">
                              {tray?.tray_type || pending?.material || t(emptyKind === 'reset' ? 'ams.slotUnconfigured' : 'ams.slotEmpty')}
                            </div>
                            <KValueLine k={filamentData ? tray?.k : null} reserve={anySlotHasKValue} />
                            {/* Fill bar */}
                            <div className="mt-1 h-1.5 bg-black/30 rounded-full overflow-hidden">
                              {htEffectiveFill !== null && htEffectiveFill >= 0 && !isEmpty && (
                                <div
                                  className="h-full rounded-full transition-all"
                                  style={{
                                    width: `${htEffectiveFill}%`,
                                    backgroundColor: getFillBarColor(htEffectiveFill),
                                  }}
                                />
                              )}
                            </div>
                          </div>
                        );

                        // HT cards lay out slot + stats side-by-side in Row 2 (not stats-in-header
                        // like regular AMS), so they need more horizontal room than a 1-slot basis.
                        // Without this override, the L view squishes HT into a sliver next to the
                        // 4-slot AMS neighbors.
                        // 11rem holds one slot plus the temperature/humidity
                        // column beside it; both grow with the body scale.
                        const htCardWidth = scaledRem(11);
                        const htCardStyle: React.CSSProperties = {
                          flex: `1 1 ${htCardWidth}`,
                          minWidth: htCardWidth,
                          // An AMS-HT is never wider than a full AMS. Without a
                          // ceiling, a unit that wraps onto a line of its own is
                          // the only flex item there and grow stretches its single
                          // slot across the entire card, leaving the readings
                          // stranded at the far edge.
                          maxWidth: `calc(4 * ${slotMinWidth} + 3 * 0.25rem + 1rem)`,
                        };
                        return (
                          <div key={ams.id} style={htCardStyle} className="min-w-0 p-2 bg-bambu-dark rounded-[10px] space-y-1">
                            {/* Row 1: Label + Nozzle + Drying */}
                            <div className="flex w-full min-h-7 items-center gap-1.5 rounded-lg bg-bambu-dark-secondary px-2 py-1">
                              {/* AMS name — hover to see serial, firmware, and edit friendly name */}
                              <div className="flex min-w-0 flex-1 items-center gap-1.5">
                                <AmsNameHoverCard
                                  ams={ams}
                                  printerId={printer.id}
                                  label={getAmsLabel(ams.id)}
                                  amsLabels={amsLabels}
                                  canEdit={hasPermission('printers:update')}
                                  onSaved={refetchAmsLabels}
                                >
                                  <span className="block truncate text-[length:var(--pc-t10,10px)] text-white font-medium cursor-default select-none">
                                    {amsLabels?.[ams.id] || getAmsLabel(ams.id)}
                                  </span>
                                </AmsNameHoverCard>
                                {sideBadge?.kind === 'inlet' ? (
                                  <InletBadge
                                    inlet={sideBadge.inlet}
                                    title={t('printers.amsSwitchInletTooltip', {
                                      inlet: sideBadge.inlet,
                                      side: FTS_INLET_SIDE[sideBadge.inlet],
                                    })}
                                  />
                                ) : isDualNozzle && sideBadge?.kind === 'nozzle' ? (
                                  <NozzleBadge side={sideBadge.side} />
                                ) : null}
                              </div>
                              {/* Drying button for HT AMS */}
                              {(status.supports_drying || status.drying_screen_only) && (ams.module_type === 'n3f' || ams.module_type === 'n3s') && hasPermission('printers:control') && (
                                <div className="relative ml-auto">
                                  <button
                                    disabled={status.drying_screen_only}
                                    onClick={(e) => {
                                      if (dryingPopoverAmsId === ams.id) {
                                        setDryingPopoverAmsId(null);
                                      } else {
                                        openDryingPopover(ams, e.currentTarget as HTMLElement, undefined, ams.dry_time > 0 ? 'status' : 'start', e.detail === 0);
                                      }
                                    }}
                                    className={`flex items-center gap-0.5 px-1 py-0.5 rounded text-[length:var(--pc-t9,9px)] transition-colors ${
                                      ams.dry_time > 0
                                        ? 'bg-amber-100 dark:bg-amber-500/20 text-amber-700 dark:text-amber-400'
                                        : status.drying_screen_only
                                          ? 'bg-bambu-dark text-bambu-gray/50 cursor-not-allowed'
                                          : 'bg-bambu-dark text-bambu-gray hover:text-white hover:bg-bambu-dark/80'
                                    }`}
                                    title={status.drying_screen_only ? t('printers.drying.screenOnly') : ams.dry_time > 0 ? t('printers.drying.statusTitle') : t('printers.drying.start')}
                                  >
                                    <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                  </button>
                                </div>
                              )}
                            </div>
                            {/* HT AMS drying status bar. Same not-running split as the
                                standard-AMS bar above: a frozen countdown is not a
                                running cycle. */}
                            {ams.dry_time > 0 && (
                              <div className={`flex items-center gap-1.5 overflow-hidden whitespace-nowrap rounded-lg px-2 py-1 text-[length:var(--pc-t9,9px)] ${ams.dry_countdown_stalled ? 'bg-slate-100 dark:bg-slate-500/10' : 'bg-amber-50 dark:bg-amber-500/10'}`} title={ams.dry_countdown_stalled ? t('printers.drying.notRunningHint') : undefined}>
                                {ams.dry_countdown_stalled
                                  ? <Hourglass className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-slate-500 dark:text-slate-400 shrink-0" />
                                  : <Flame className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-amber-600 dark:text-amber-400 shrink-0" />}
                                {ams.dry_countdown_stalled && (
                                  <span className="text-slate-600 dark:text-slate-300 text-[length:var(--pc-t8,8px)] font-medium truncate">{t('printers.drying.notRunning')}</span>
                                )}
                                {ams.dry_filament && (
                                  <span className={`${ams.dry_countdown_stalled ? 'text-slate-500/90 dark:text-slate-400/80' : 'text-amber-700/80 dark:text-amber-300/70'} text-[length:var(--pc-t8,8px)] truncate`}>
                                    {ams.dry_target_temp != null
                                      ? t('printers.drying.targetSummary', { filament: ams.dry_filament, temp: ams.dry_target_temp })
                                      : ams.dry_filament}
                                  </span>
                                )}
                                {!ams.dry_countdown_stalled && (
                                  <span className="text-amber-700/80 dark:text-amber-300/70 text-[length:var(--pc-t8,8px)] truncate">
                                    {ams.dry_time >= 60
                                      ? `${Math.floor(ams.dry_time / 60)}h ${ams.dry_time % 60}m`
                                      : `${ams.dry_time}m`}
                                  </span>
                                )}
                                {!status.drying_screen_only && (
                                  <button
                                    onClick={() => stopDryingMutation.mutate(ams.id)}
                                    disabled={stopDryingMutation.isPending}
                                    className="ml-auto text-amber-700 dark:text-amber-400 hover:text-amber-900 dark:hover:text-amber-300 transition-colors disabled:opacity-50 shrink-0"
                                    title={t('printers.drying.stop')}
                                  >
                                    <X className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                                  </button>
                                )}
                              </div>
                            )}
                            {/* Row 2: Slot (left) + Stats (right stacked) */}
                            <div className="flex gap-1.5 max-[550px]:flex-col max-[550px]:items-start">
                              {/* Slot wrapper with loading overlay */}
                              <div className="relative group flex-1" style={htSlotStyle}>
                                {/* Loading overlay during RFID re-read */}
                                {isHtRefreshing && (
                                  <div className="absolute inset-0 bg-bambu-dark-tertiary/80 rounded flex items-center justify-center z-20">
                                    <RefreshCw className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] text-bambu-green animate-spin" />
                                  </div>
                                )}
                                {/* Hover card wraps only the visual content */}
                                {filamentData ? (
                                  <FilamentHoverCard
                                    data={filamentData}
                                    actions={renderAmsSlotActions({
                                      amsId: ams.id,
                                      slotId: htSlotId,
                                      // An AMS-HT holds one tray, numbered by its unit id (as tray_now).
                                      loadTrayId: ams.id,
                                      isRefreshing: isHtRefreshing,
                                    })}
                                    spoolman={{
                                      enabled: spoolmanEnabled,
                                      // #1457: slot assignment outranks tag-link (see top-level slot block).
                                      linkedSpoolId: htSlotAssignmentForFill?.spoolman_spool_id
                                        ?? (htTrayTag ? linkedSpools?.[htTrayTag]?.id : undefined),
                                      spoolmanUrl,
                                    }}
                                    inventory={(() => {
                                      if (spoolmanEnabled) {
                                        if (spoolmanLoading) return undefined;
                                        const slotAssignment = htSlotAssignmentForFill;
                                        const spoolmanSpool = htSlotSpoolForFill;
                                        return {
                                          assignedSpool: spoolmanSpool ? {
                                            id: spoolmanSpool.id,
                                            material: spoolmanSpool.material,
                                            subtype: spoolmanSpool.subtype,
                                            brand: spoolmanSpool.brand ?? null,
                                            color_name: spoolmanSpool.color_name ?? null,
                                            color_name_is_synthesized: spoolmanSpool.color_name_is_synthesized,
                                            // The spool's own swatch (#2967). Spoolman carries the
                                            // extra stops but has no effect field at all, so those
                                            // rolls gradient and never shimmer.
                                            rgba: spoolmanSpool.rgba ?? null,
                                            extra_colors: spoolmanSpool.extra_colors ?? null,
                                            effect_type: spoolmanSpool.effect_type ?? null,
                                            remainingWeightGrams: spoolmanSpool.label_weight
                                              ? Math.max(0, Math.round(spoolmanSpool.label_weight - spoolmanSpool.weight_used))
                                              : undefined,
                                          } : null,
                                          onAssignSpool: () => setAssignSpoolModal({
                                            printerId: printer.id,
                                            amsId: ams.id,
                                            trayId: htSlotId,
                                            trayInfo: {
                                              type: tray?.tray_type || filamentData.profile,
                                              material: tray?.tray_type ?? undefined,
                                              profile: filamentData.profile,
                                              color: filamentData.colorHex || '',
                                              location: getAmsLabel(ams.id),
                                            },
                                          }),
                                          onUnassignSpool: (spoolmanSpool && !isBambuLabSpool(tray)) ? () => onUnassignSpoolmanSpool?.(spoolmanSpool.id) : undefined,
                                          isAssigned: !!slotAssignment || isBambuLabSpool(tray),
                                        };
                                      }
                                      // Spoolman mode with Spoolman down: neither table may be offered
                                      // here, and an assign would write a built-in row (#3430).
                                      if (spoolmanModeOn) return undefined;
                                      const assignment = onGetAssignment?.(printer.id, ams.id, htSlotId);
                                      return {
                                        assignedSpool: assignment?.spool ? {
                                          id: assignment.spool.id,
                                          material: assignment.spool.material,
                                          subtype: assignment.spool.subtype,
                                          brand: assignment.spool.brand,
                                          color_name: assignment.spool.color_name,
                                          // The spool's own swatch (#2967).
                                          rgba: assignment.spool.rgba ?? null,
                                          extra_colors: assignment.spool.extra_colors ?? null,
                                          effect_type: assignment.spool.effect_type ?? null,
                                          remainingWeightGrams: Math.max(0, Math.round(assignment.spool.label_weight - assignment.spool.weight_used)),
                                        } : null,
                                        onAssignSpool: () => setAssignSpoolModal({
                                          printerId: printer.id,
                                          amsId: ams.id,
                                          trayId: htSlotId,
                                          trayInfo: {
                                            type: tray?.tray_type || filamentData.profile,
                                            material: tray?.tray_type ?? undefined,
                                            profile: filamentData.profile,
                                            color: filamentData.colorHex || '',
                                            location: getAmsLabel(ams.id),
                                          },
                                        }),
                                        onUnassignSpool: (assignment && !isBambuLabSpool(tray)) ? () => onUnassignSpool?.(printer.id, ams.id, htSlotId) : undefined,
                                        ...rfidTagActions(assignment, tray, ams.id, htSlotId, getAmsLabel(ams.id)),
                                        isAssigned: !!assignment || isBambuLabSpool(tray),
                                      };
                                    })()}
                                    configureSlot={{
                                      enabled: hasPermission('printers:control'),
                                      onConfigure: () => setConfigureSlotModal({
                                        amsId: ams.id,
                                        trayId: htSlotId,
                                        trayType: tray?.tray_type || undefined,
                                        trayColor: tray?.tray_color || undefined,
                                        traySubBrands: tray?.tray_sub_brands || undefined,
                                        trayInfoIdx: tray?.tray_info_idx || undefined,
                                        extruderId: resolveSlotExtruder(ams.id, tray?.id ?? 0, amsExtruderMap, amsSwitchInlet),
                                        caliIdx: tray?.cali_idx,
                                        savedPresetId: slotPresetDescribesTray(slotPreset?.preset_id, tray?.tray_info_idx, slotPreset?.tray_info_idx) ? slotPreset?.preset_id : undefined,
                                      }),
                                    }}
                                  >
                                    {slotVisual}
                                  </FilamentHoverCard>
                                ) : (
                                  <EmptySlotHoverCard
                                    kind={emptyKind ?? undefined}
                                    assigned={pending ?? undefined}
                                    actions={renderAmsSlotActions({
                                      amsId: ams.id,
                                      slotId: htSlotId,
                                      // An AMS-HT holds one tray, numbered by its unit id (as tray_now).
                                      loadTrayId: ams.id,
                                      isRefreshing: isHtRefreshing,
                                    })}
                                    configureSlot={{
                                      enabled: hasPermission('printers:control'),
                                      onConfigure: () => setConfigureSlotModal({
                                        amsId: ams.id,
                                        trayId: htSlotId,
                                        extruderId: resolveSlotExtruder(ams.id, tray?.id ?? 0, amsExtruderMap, amsSwitchInlet),
                                      }),
                                    }}
                                    onAssignSpool={() => setAssignSpoolModal({
                                      printerId: printer.id,
                                      amsId: ams.id,
                                      trayId: htSlotId,
                                      trayInfo: {
                                        type: '',
                                        material: undefined,
                                        profile: '',
                                        color: '',
                                        location: getAmsLabel(ams.id),
                                        emptyKind,
                                      },
                                    })}
                                  >
                                    {slotVisual}
                                  </EmptySlotHoverCard>
                                )}
                              </div>
                              {/* Stats stacked vertically: Temp on top, Humidity below */}
                              {(ams.humidity != null || ams.temp != null) && (
                                <div className="flex flex-col justify-center gap-1 shrink-0 max-[550px]:w-full">
                                  {ams.temp != null && (
                                    <TemperatureIndicator
                                      temp={ams.temp}
                                      goodThreshold={amsThresholds?.tempGood}
                                      fairThreshold={amsThresholds?.tempFair}
                                      onClick={() => setAmsHistoryModal({
                                        amsId: ams.id,
                                        amsLabel: getAmsLabel(ams.id),
                                        mode: 'temperature',
                                      })}
                                      compact
                                    />
                                  )}
                                  {ams.humidity != null && (
                                    <HumidityIndicator
                                      humidity={ams.humidity}
                                      goodThreshold={amsThresholds?.humidityGood}
                                      fairThreshold={amsThresholds?.humidityFair}
                                      onClick={() => setAmsHistoryModal({
                                        amsId: ams.id,
                                        amsLabel: getAmsLabel(ams.id),
                                        mode: 'humidity',
                                      })}
                                      compact
                                    />
                                  )}
                                </div>
                              )}
                            </div>
                          </div>
                        );
                      })}
                      {/* External spool(s) - grouped in one card like regular AMS. A
                          rack printer's nine per-hotend inputs: only loaded ones get a
                          tile, the empty ones one line. An empty input with a spool
                          assigned keeps its tile, so the assignment stays visible and
                          can be undone. */}
                      {status.vt_tray.length > 0 && showExternalSpool && (() => {
                        const rackExternalAssigned = (vt: AMSTray) => {
                          const slot = externalSlotIndex(vt.id ?? 254);
                          return spoolmanEnabled
                            ? !!spoolmanSlotAssignments?.some(a => a.printer_id === printer.id && a.ams_id === 255 && a.tray_id === slot)
                            : !!onGetAssignment?.(printer.id, 255, slot);
                        };
                        const shownExternals = trayLayout.rack
                          ? [...status.vt_tray].filter((vt) => vt.tray_type || rackExternalAssigned(vt)).sort((a, b) => (b.id ?? 254) - (a.id ?? 254))
                          : [...status.vt_tray].sort((a, b) => (a.id ?? 254) - (b.id ?? 254));
                        // The label an input has without a user-given name (#3874).
                        const defaultExternalLabel = (trayId: number) => trayLayout.rack
                          ? rackExternalLabel(trayId)
                          : isDualNozzle
                            ? (trayId === 254 ? t('printers.extL') : t('printers.extR'))
                            : t('printers.external');
                        // Header (#3874). Several tiles: "External · Ext-R: Dryer" naming the
                        // named inputs by label; the tiles keep their height and carry the
                        // name as their tooltip. One tile (a single-input printer, or a rack
                        // printer with one loaded input): the column is one tile wide, so the
                        // header is just that tile's name, with the full text as its title.
                        const singleInputPrinter = !trayLayout.rack && status.vt_tray.length === 1;
                        const namedExternals = shownExternals.flatMap((vt) => {
                          const name = externalSlotName(externalSlots, vt.id ?? 254);
                          if (!name) return [];
                          return [singleInputPrinter ? name : t('printers.externalSlotSettings.namedSlot', { label: defaultExternalLabel(vt.id ?? 254), name })];
                        });
                        const externalHeaderFull = namedExternals.length > 0
                          ? t('printers.externalSlotSettings.namedHeader', { external: t('printers.external'), names: namedExternals.join(' · ') })
                          : t('printers.external');
                        const onlyTileName = shownExternals.length === 1 ? externalSlotName(externalSlots, shownExternals[0].id ?? 254) : undefined;
                        const externalHeader = onlyTileName ?? externalHeaderFull;
                        const canEditExternalSlots = hasPermission('printers:update');
                        return (
                        <div style={getAmsCardStyle(Math.max(1, shownExternals.length))} className="min-w-0 p-2 bg-bambu-dark rounded-[10px] space-y-1">
                          <div className="flex w-full min-h-7 items-center gap-1.5 rounded-lg bg-bambu-dark-secondary px-2 py-1">
                            <span className="block min-w-0 flex-1 truncate text-[length:var(--pc-t10,10px)] text-white font-medium" title={externalHeaderFull} data-testid="external-header">{externalHeader}</span>
                            {canEditExternalSlots && (
                              <button
                                type="button"
                                onClick={() => setExternalSlotEditorOpen(true)}
                                className="shrink-0 p-0.5 text-bambu-gray hover:text-white rounded"
                                title={t('printers.externalSlotSettings.edit')}
                                aria-label={t('printers.externalSlotSettings.edit')}
                                data-testid="external-slot-settings-edit"
                              >
                                <Pencil className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
                              </button>
                            )}
                          </div>
                          {externalSlotEditorOpen && canEditExternalSlots && (
                            <ExternalSlotSettingsModal
                              printerId={printer.id}
                              slots={[...status.vt_tray]
                                .sort((a, b) => trayLayout.rack ? (b.id ?? 254) - (a.id ?? 254) : (a.id ?? 254) - (b.id ?? 254))
                                .map((vt) => ({ trayId: vt.id ?? 254, defaultLabel: defaultExternalLabel(vt.id ?? 254) }))}
                              settings={externalSlots}
                              onClose={() => setExternalSlotEditorOpen(false)}
                            />
                          )}
                          {trayLayout.rack && shownExternals.length === 0 && (
                            <p className="px-1 text-[length:var(--pc-t9,9px)] text-bambu-gray" data-testid="rack-externals-empty">
                              {t('printers.externalInputsEmpty', { count: status.vt_tray.length })}
                            </p>
                          )}
                          <div className="grid w-full gap-1" style={slotGridStyle(shownExternals.length > 1 ? 2 : 1)}>
                            {shownExternals.map((extTray) => renderExternalTile(extTray))}
                          </div>
                        </div>
                        );
                      })()}
                  </div>
                </div>
              );
            })()}
          </>
        )}

        {/* Powered-down printer with a dirty plate: the status block above renders
            nothing without a live connection, so the plate-clear control gets its own
            slot here. Auto Power Off makes this the ordinary end-of-print state, and
            the gate is Bambuddy-side — releasing it never touches the printer (#2864). */}
        {printer.is_active !== false && !status?.connected && viewMode === 'expanded' && showClearPlateButton && (
          expandedClearPlateButton
        )}

        {/* Plate changer count and refill control without live status (powered down or
            maintenance): the count is Bambuddy-side state, so it stays reachable (#3575). */}
        {(printer.is_active === false || !status?.connected) && viewMode === 'expanded' && expandedRefillPlatesButton}

        {/* The Panda Breath keeps running with the printer off, so its tile
            stays reachable on an offline card (#1466). */}
        {!status?.connected && viewMode === 'expanded' && status?.panda_breath && (
          <div className="flex items-stretch gap-1.5 mt-3">
            <PandaBreathTile
              panda={status.panda_breath}
              canControl={hasPermission('printers:control')}
              open={statusControlMenu === 'panda-breath'}
              onOpenChange={(open) => setStatusControlMenu(open ? 'panda-breath' : null)}
              isPending={pandaBreathMutation.isPending}
              onCommand={(command) => pandaBreathMutation.mutate(command)}
            />
          </div>
        )}

        {/* Bottom block (power row + action bar). Wrapped together so the
            power row hugs the action bar at the card bottom instead of
            floating up when there's less filament content above. */}
        {viewMode === 'expanded' && (
          <div className="mt-auto">
        {smartPlug && (
          <div className="pt-3">
            <div className="flex items-center gap-2 mb-2">
              <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">
                {t('printers.power', 'Power')}
              </span>
              <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
            </div>
            <div className="flex items-center gap-2 rounded-[10px] bg-bambu-dark p-2">
              {/* Plug name + current power */}
              <div className="flex items-center gap-2 min-w-0 pl-1">
                <Zap className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] text-bambu-gray flex-shrink-0" />
                <span className="text-sm text-white truncate">{smartPlug.name}</span>
                <span
                  className="px-1.5 py-0.5 rounded-full bg-bambu-dark-tertiary text-bambu-gray text-[length:var(--pc-t10,10px)] font-medium flex-shrink-0"
                  title={t('smartPlugs.power')}
                >
                  {plugStatus?.energy?.power !== null && plugStatus?.energy?.power !== undefined ? `${Math.round(plugStatus.energy.power)}W` : '--'}
                </span>
              </div>

              {/* Spacer */}
              <div className="flex-1" />

              <div className="flex items-center gap-2">
                {/* Auto-off */}
                {/* Saved as a plug setting, so it needs smart_plugs:update like
                    any other edit, not smart_plugs:control (#3855). */}
                <button
                  onClick={() => toggleAutoOffMutation.mutate(!smartPlug.auto_off)}
                  disabled={toggleAutoOffMutation.isPending || smartPlug.auto_off_executed || !hasPermission('smart_plugs:update')}
                  title={!hasPermission('smart_plugs:update') ? t('smartPlugs.permission.noUpdate') : (smartPlug.auto_off_executed ? t('printers.autoOffExecuted') : t('printers.autoOffAfterPrint'))}
                  className={`flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-lg text-xs font-bold transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                    !hasPermission('smart_plugs:update')
                      ? 'bg-bambu-dark-tertiary/50 text-bambu-gray/50'
                      : smartPlug.auto_off || smartPlug.auto_off_executed
                        ? 'bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30'
                        : 'bg-bambu-dark-tertiary text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary/80'
                  }`}
                >
                  <Clock className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                </button>
                <button
                  onClick={() => {
                    if (plugStatus?.state === 'ON') {
                      setShowPowerOffConfirm(true);
                    } else {
                      setShowPowerOnConfirm(true);
                    }
                  }}
                  disabled={powerControlMutation.isPending || !hasPermission('smart_plugs:control')}
                  className={`flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-lg text-xs transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                    !hasPermission('smart_plugs:control')
                      ? 'bg-bambu-dark-tertiary/50 text-bambu-gray/50'
                      : plugStatus?.state === 'ON'
                        ? 'bg-bambu-green/20 text-bambu-green hover:bg-bambu-green/30'
                        : 'bg-bambu-dark-tertiary text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary/80'
                  }`}
                  title={!hasPermission('smart_plugs:control') ? t('printers.permission.noSmartPlugControl') : (plugStatus?.state === 'ON' ? t('printers.plugTurnOff') : t('printers.plugTurnOn'))}
                >
                  <Zap className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                </button>
              </div>
            </div>

            {/* HA entity buttons row */}
            {scriptPlugs && scriptPlugs.length > 0 && (
              <div className="flex items-center gap-2 mt-2">
                <Home className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] text-blue-600 dark:text-blue-400 flex-shrink-0" />
                <span className="text-xs text-bambu-gray">HA:</span>
                <div className="h-[2px] w-5 bg-bambu-dark-tertiary/50" />
                <div className="flex flex-wrap gap-1">
                  {scriptPlugs.map(script => {
                    const isScript = script.ha_entity_id?.startsWith('script.');
                    return (
                      <button
                        key={script.id}
                        onClick={() => {
                          if (isScript) {
                            runScriptMutation.mutate({ id: script.id, action: 'on' });
                          } else {
                            setHaToggleConfirm(script);
                          }
                        }}
                        // Runs through the plug's /control, which needs smart_plugs:control (#3855).
                        disabled={runScriptMutation.isPending || !hasPermission('smart_plugs:control')}
                        title={
                          !hasPermission('smart_plugs:control')
                            ? t('printers.permission.noSmartPlugControl')
                            : isScript ? t('printers.haRunEntity', { entity: script.ha_entity_id }) : t('printers.haToggleEntity', { entity: script.ha_entity_id })
                        }
                        className="px-2 py-0.5 text-xs bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400 hover:bg-blue-500/30 rounded transition-colors flex items-center gap-1 disabled:opacity-50 disabled:cursor-not-allowed"
                      >
                        <Play className="w-[var(--pc-i25,0.625rem)] h-[var(--pc-i25,0.625rem)]" />
                        {script.name}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Home Assistant sensors (#1148). Outside the smartPlug block above:
            a printer can have an enclosure door contact without having a plug,
            and nesting it there would hide the row on exactly those setups. */}
        <PrinterHASensorRow printerId={printer.id} />

        {/* Connection Info & Actions */}
        <div className="pt-4">
            <div className="mb-3 h-[2px] bg-bambu-dark-tertiary" />
            <div className="flex items-center justify-between gap-2">
              {printerActionsMenu}
              <div className="flex items-center justify-end gap-2 flex-wrap">
                {/* Camera split button: the icon opens whichever view was used
                    last, the caret picks between the two and remembers it.
                    Replaces the old Settings > General > Camera switch, which
                    made choosing between an overlay and a window a trip to
                    another page for something you decide per camera. */}
                <div className="flex items-center flex-shrink-0">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => openCameraIn(cameraViewMode)}
                    disabled={!status?.connected || !canOpenCamera}
                    title={!canOpenCamera ? noCameraTitle : (cameraViewMode === 'embedded' ? t('printers.openCameraOverlay') : t('printers.openCameraWindow'))}
                    className={webApp ? footerIconButtonClass : `${footerIconButtonClass} !rounded-r-none`}
                  >
                    <Video className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                  </Button>
                  {/* A home-screen web app has only the overlay (#3419). */}
                  {!webApp && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={(e) => {
                      // No open/close toggle: the menu's own outside-mousedown
                      // handler has already dismissed it by the time this lands.
                      const rect = e.currentTarget.getBoundingClientRect();
                      setCameraMenuAnchor({ x: rect.left, y: rect.bottom + 4 });
                    }}
                    disabled={!status?.connected || !canOpenCamera}
                    title={!canOpenCamera ? noCameraTitle : t('settings.cameraViewMode')}
                    aria-label={t('settings.cameraViewMode')}
                    // Not footerIconButtonClass plus an override: both widths
                    // would carry !important and the stylesheet's own order,
                    // not this one, would decide which won.
                    className="!h-8 !min-h-8 !w-6 !px-0 !py-0 !rounded-l-none border-l border-bambu-dark"
                  >
                    <ChevronDown className="w-3 h-3" />
                  </Button>
                  )}
                </div>
                {cameraMenuAnchor && !webApp && (
                  <ContextMenu
                    x={cameraMenuAnchor.x}
                    y={cameraMenuAnchor.y}
                    items={cameraViewModeMenuItems}
                    onClose={() => setCameraMenuAnchor(null)}
                  />
                )}
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => setShowFileManager(true)}
                  disabled={!hasPermission('printers:files')}
                  title={!hasPermission('printers:files') ? t('printers.permission.noFiles') : t('printers.browseFiles')}
                  className={footerIconButtonClass}
                >
                  <HardDrive className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                </Button>
                {/* Shown whatever the printer is doing (#2849): this uploads a
                    file and queues it, which a busy or offline printer is no
                    reason to refuse -- it only means the item waits. Hiding it
                    while the drop zone accepted the same file would have left
                    the two routes into this flow disagreeing. */}
                <Button
                  size="sm"
                  onClick={() => setShowUploadForPrint(true)}
                  disabled={!hasPermission('library:upload') || !hasPermission('queue:create')}
                  title={
                    !hasPermission('library:upload')
                      ? t('fileManager.noPermissionUpload')
                      : !hasPermission('queue:create')
                        ? t('fileManager.noPermissionAddToQueue')
                        : t('common.print')
                  }
                  className={`${footerActionButtonClass} !bg-bambu-green hover:!bg-bambu-green/80 !text-white`}
                >
                  <PrinterIcon className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]" />
                  {t('common.print')}
                </Button>
              </div>
            </div>
        </div>
          </div>
        )}

        {/* Scheduled Drying Banner -- inside CardContent so it picks up the
            card's horizontal padding instead of running full-bleed into the
            rounded bottom edge. */}
        <ScheduledDryingBanner
          printerId={printer.id}
          dryingActive={amsData.some(a => (a.dry_time ?? 0) > 0)}
          timeFormat={timeFormat}
        />
      </CardContent>

      {/* File Manager Modal */}
      {showFileManager && (
        <FileManagerModal
          printerId={printer.id}
          printerName={printer.name}
          onClose={() => setShowFileManager(false)}
        />
      )}

      {/* Upload for Print Modal */}
      {showUploadForPrint && (
        <FileUploadModal
          folderId={null}
          onClose={() => setShowUploadForPrint(false)}
          onUploadComplete={() => {}}
          autoUpload
          accept=".gcode,.3mf"
          validateFile={(file) => {
            if (!mayBeSlicedFileName(file.name)) {
              return t('printers.dropNotPrintable');
            }
          }}
          onFileUploaded={(uploadedFile) => {
            if (!isSlicedLibraryFile(uploadedFile)) {
              api.deleteLibraryFile(uploadedFile.id).catch(() => {});
              return t('printers.dropNotSliced');
            }
            // Check printer compatibility if sliced_for_model is available in metadata
            const slicedFor = (uploadedFile.metadata as Record<string, unknown>)?.sliced_for_model as string | undefined;
            const printerModel = mapModelCode(printer.model);
            if (slicedFor && printerModel && slicedFor.toLowerCase() !== printerModel.toLowerCase()) {
              api.deleteLibraryFile(uploadedFile.id).catch(() => {});
              return t('printers.incompatibleFile', 'This file was sliced for {{slicedFor}}, but this printer is a {{printerModel}}', { slicedFor, printerModel });
            }
            setPrintAfterUpload({ id: uploadedFile.id, filename: uploadedFile.filename });
          }}
        />
      )}

      {/* Print Modal (after upload) */}
      {printAfterUpload && (
        <PrintModal
          mode="create"
          libraryFileId={printAfterUpload.id}
          archiveName={printAfterUpload.filename}
          initialSelectedPrinterIds={[printer.id]}
          onClose={() => setPrintAfterUpload(null)}
          onSuccess={() => setPrintAfterUpload(null)}
          cleanupLibraryAfterDispatch={canCleanupDirectPrint}
        />
      )}

      {/* MQTT Debug Modal */}
      {showMQTTDebug && (
        <MQTTDebugModal
          printerId={printer.id}
          printerName={printer.name}
          onClose={() => setShowMQTTDebug(false)}
        />
      )}

      {showDiagnostic && (
        <ConnectionDiagnosticModal
          printerId={printer.id}
          printerName={printer.name}
          onClose={() => setShowDiagnostic(false)}
        />
      )}

      {showPrinterInfo && (
        <PrinterInfoModal
          printer={printer}
          status={status}
          totalPrintHours={maintenanceInfo?.total_print_hours}
          onClose={closePrinterInfo}
        />
      )}

      {/* Plate Check Result Modal */}
      {plateCheckResult && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" onClick={() => closePlateCheckModal()}>
          <div className="bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl shadow-2xl max-w-lg w-full" onClick={e => e.stopPropagation()}>
            <div className="flex items-center justify-between p-4 border-b border-bambu-dark-tertiary">
              <div className="flex items-center gap-2">
                {plateCheckResult.needs_calibration ? (
                  <ScanSearch className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-blue-500" />
                ) : plateCheckResult.failure_reason ? (
                  <XCircle className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-bambu-gray" />
                ) : plateCheckResult.is_empty ? (
                  <CheckCircle className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-green-500" />
                ) : (
                  <XCircle className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)] text-yellow-500" />
                )}
                <h2 className="text-lg font-semibold text-white">
                  {t('printers.plateDetection.checkTitle')}
                </h2>
                {plateCheckResult.reference_count !== undefined && plateCheckResult.max_references && (
                  // The modal's one camera scope line (#3870): the camera the check read and its count.
                  <span className="text-xs text-bambu-gray-light bg-bambu-dark-tertiary px-2 py-1 rounded">
                    {plateCheckCamera
                      ? t('printers.plateDetection.refsCountCamera', { camera: t(`camera.switch.names.${plateCheckCamera}`), count: plateCheckResult.reference_count })
                      : t('printers.plateDetection.refsCount', { count: plateCheckResult.reference_count, max: plateCheckResult.max_references })}
                  </span>
                )}
              </div>
              <button
                onClick={() => closePlateCheckModal()}
                className="p-1 text-bambu-gray hover:text-white rounded transition-colors"
              >
                <X className="w-[var(--pc-i5,1.25rem)] h-[var(--pc-i5,1.25rem)]" />
              </button>
            </div>
            <div className="p-4 space-y-4">
              {plateCheckResult.needs_calibration ? (
                <>
                  <div className="p-3 rounded-lg bg-blue-100 dark:bg-blue-500/20 border border-blue-300 dark:border-blue-500/50">
                    <p className="font-medium text-blue-700 dark:text-blue-400">
                      {t('printers.plateDetection.calibrationRequired')}
                    </p>
                    <p className="text-sm text-bambu-gray mt-1" dangerouslySetInnerHTML={{ __html: t('printers.plateDetection.calibrationInstructions') }} />
                    {plateCheckResult.failure_reason === 'no_reference_for_camera' && plateRefCamera && (
                      <p className="text-sm text-bambu-gray mt-1">
                        {t('printers.plateDetection.noReferenceForCamera', { camera: t(`camera.switch.names.${plateRefCamera}`) })}
                      </p>
                    )}
                  </div>
                  <div className="text-sm text-bambu-gray space-y-2">
                    <p>{t('printers.plateDetection.calibrationDescription')}</p>
                    <p dangerouslySetInnerHTML={{ __html: t('printers.plateDetection.calibrationTip') }} />
                  </div>
                </>
              ) : plateCheckResult.failure_reason ? (
                <div className="p-3 rounded-lg bg-bambu-dark-tertiary border border-bambu-dark-tertiary">
                  <p className="font-medium text-white">{t('printers.plateDetection.couldNotRunTitle')}</p>
                  <p className="text-sm text-bambu-gray mt-1">{plateCheckFailureText(t, plateCheckResult.failure_reason)}</p>
                </div>
              ) : (
                <>
                  <div className={`p-3 rounded-lg ${plateCheckResult.is_empty ? 'bg-green-100 dark:bg-green-500/20 border border-green-300 dark:border-green-500/50' : 'bg-yellow-100 dark:bg-yellow-500/20 border border-yellow-300 dark:border-yellow-500/50'}`}>
                    <p className={`font-medium ${plateCheckResult.is_empty ? 'text-green-700 dark:text-green-400' : 'text-yellow-700 dark:text-yellow-400'}`}>
                      {plateCheckResult.is_empty ? t('printers.plateDetection.plateEmpty') : t('printers.plateDetection.objectsDetected')}
                    </p>
                    <p className="text-sm text-bambu-gray mt-1">
                      {t('printers.plateDetection.confidence')}: {Math.round(plateCheckResult.confidence * 100)}% | {t('printers.plateDetection.difference')}: {plateCheckResult.difference_percent.toFixed(1)}%
                    </p>
                  </div>
                  {plateCheckResult.debug_image_url && (
                    <div>
                      <p className="text-sm text-bambu-gray mb-2">{t('printers.plateDetection.analysisPreview')}</p>
                      <img
                        src={plateCheckResult.debug_image_url}
                        alt={t('printers.plateDetection.analysisPreview')}
                        className="w-full rounded-lg border border-bambu-dark-tertiary"
                      />
                      <p className="text-xs text-bambu-gray mt-2">
                        {t('printers.plateDetection.analysisLegend')}
                      </p>
                    </div>
                  )}
                  <p className="text-xs text-bambu-gray">
                    {plateCheckResult.message}
                  </p>
                </>
              )}

              {/* Saved References Grid */}
              {plateReferences && plateReferences.references.length > 0 && (
                <div className="mt-4">
                  <div className="flex items-center gap-2 mb-2">
                    <p className="text-sm font-medium text-white shrink-0">
                      {t('printers.plateDetection.savedReferences', { count: plateReferences.references.length, max: plateReferences.max_references })}
                    </p>
                    <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                  </div>
                  <div className="grid grid-cols-5 gap-2">
                    {/* The references of the camera the shown check read first, at full
                        strength: it compared only against those (#3870). The header names
                        that camera too, even if the live view switched since. */}
                    {(plateCheckCamera
                      ? [...plateReferences.references].sort(
                          (a, b) =>
                            Number((b.camera ?? 'chamber') === plateCheckCamera) - Number((a.camera ?? 'chamber') === plateCheckCamera),
                        )
                      : plateReferences.references
                    ).map((ref) => {
                      const refCamera: LiveviewCamera = ref.camera ?? 'chamber';
                      const otherCamera = !!plateCheckCamera && refCamera !== plateCheckCamera;
                      return (
                      <div
                        key={ref.index}
                        className="relative group"
                        data-ref-camera={plateCheckCamera ? refCamera : undefined}
                        title={otherCamera ? t('printers.plateDetection.usedWhenLive', { camera: t(`camera.switch.names.${refCamera}`) }) : undefined}
                      >
                        <img
                          src={api.getPlateReferenceThumbnailUrl(printer.id, ref.index)}
                          alt={ref.label || t('printers.plateDetection.referenceAlt', { n: ref.index + 1 })}
                          className={`w-full aspect-video object-cover rounded border border-bambu-dark-tertiary ${otherCamera ? 'opacity-50' : ''}`}
                        />
                        {/* Delete button */}
                        <button
                          onClick={() => handleDeleteRef(ref.index)}
                          className="absolute top-1 right-1 p-0.5 bg-red-500/80 rounded can-hover:opacity-0 group-hover:opacity-100 focus-visible:opacity-100 transition-opacity"
                          title={t('printers.plateDetection.deleteReference')}
                        >
                          <X className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] text-white" />
                        </button>
                        {/* Captions a step less dimmed than the picture: still readable. */}
                        <div className={otherCamera ? 'opacity-70' : undefined}>
                        {/* The camera, in full on a line of its own: on the thumbnail it was
                            cut to "Cham…" on a phone, and beside the label it cut the label (#3870). */}
                        {plateCheckCamera && (
                          <p className="text-xs text-bambu-gray-light mt-1 whitespace-nowrap">
                            {t(`camera.switch.names.${refCamera}`)}
                          </p>
                        )}
                        {/* Label */}
                        {editingRefLabel?.index === ref.index ? (
                          <input
                            type="text"
                            value={editingRefLabel.label}
                            onChange={(e) => setEditingRefLabel({ ...editingRefLabel, label: e.target.value })}
                            onBlur={() => handleUpdateRefLabel(ref.index, editingRefLabel.label)}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter') handleUpdateRefLabel(ref.index, editingRefLabel.label);
                              if (e.key === 'Escape') setEditingRefLabel(null);
                            }}
                            className={`w-full ${plateCheckCamera ? 'mt-0.5' : 'mt-1'} px-1 py-0.5 text-xs bg-bambu-dark-tertiary border border-bambu-green rounded text-white`}
                            autoFocus
                            placeholder={t('printers.plateDetection.labelPlaceholder')}
                          />
                        ) : (
                          <p
                            className={`text-xs text-bambu-gray ${plateCheckCamera ? '' : 'mt-1'} truncate cursor-pointer hover:text-white`}
                            onClick={() => setEditingRefLabel({ index: ref.index, label: ref.label })}
                            title={ref.label ? t('printers.plateDetection.clickToEdit', { label: ref.label }) : t('printers.plateDetection.clickToAddLabel')}
                          >
                            {ref.label || <span className="italic opacity-50">{t('printers.noLabel')}</span>}
                          </p>
                        )}
                        {/* Timestamp */}
                        <p className="text-[length:var(--pc-t10,10px)] text-bambu-gray/60">
                          {ref.timestamp ? parseUTCDate(ref.timestamp)?.toLocaleDateString() ?? '' : ''}
                        </p>
                        </div>
                      </div>
                      );
                    })}
                  </div>
                  {plateRefHint}
                </div>
              )}
              {!(plateReferences && plateReferences.references.length > 0) && plateRefHint}

              {/* ROI Editor */}
              {!plateCheckResult.needs_calibration && (
                <div className="mt-4">
                  <div className="flex items-center justify-between mb-2">
                    <div className="flex min-w-0 flex-1 items-center gap-2">
                      <p className="text-sm font-medium text-white shrink-0">{t('printers.roi.title')}</p>
                      {/* Only when it is not the live camera's: then the name says something (#3870). */}
                      {roiCamera && roiCamera !== plateRefCamera && (
                        <span className="shrink-0 px-1.5 leading-tight rounded bg-bambu-dark-tertiary text-[length:var(--pc-t10,10px)] text-white/90">
                          {t(`camera.switch.names.${roiCamera}`)}
                        </span>
                      )}
                      <div className="flex-1 h-[2px] bg-bambu-dark-tertiary" />
                    </div>
                    {!editingRoi ? (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          setEditingRoiCamera(roiCamera);
                          setEditingRoi(plateCheckResult.roi || { x: 0.15, y: 0.35, w: 0.70, h: 0.55 });
                        }}
                      >
                        <Pencil className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] mr-1" />
                        {t('common.edit')}
                      </Button>
                    ) : (
                      <div className="flex gap-1">
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => setEditingRoi(null)}
                          disabled={isSavingRoi}
                        >
                          {t('common.cancel')}
                        </Button>
                        <Button
                          size="sm"
                          onClick={handleSaveRoi}
                          disabled={isSavingRoi}
                        >
                          {isSavingRoi ? <Loader2 className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] animate-spin" /> : t('common.save')}
                        </Button>
                      </div>
                    )}
                  </div>
                  {editingRoi ? (
                    <div className="space-y-3 bg-bambu-dark-tertiary/50 p-3 rounded-lg">
                      <div className="grid grid-cols-2 gap-3">
                        <div>
                          <label className="text-xs text-bambu-gray">{t('printers.roi.xStart')}</label>
                          <input
                            type="range"
                            min="0"
                            max="0.9"
                            step="0.01"
                            value={editingRoi.x}
                            onChange={(e) => setEditingRoi({ ...editingRoi, x: parseFloat(e.target.value) })}
                            className="w-full h-1.5 bg-bambu-dark-tertiary rounded-lg cursor-pointer accent-green-500"
                          />
                          <span className="text-xs text-bambu-gray">{Math.round(editingRoi.x * 100)}%</span>
                        </div>
                        <div>
                          <label className="text-xs text-bambu-gray">{t('printers.roi.yStart')}</label>
                          <input
                            type="range"
                            min="0"
                            max="0.9"
                            step="0.01"
                            value={editingRoi.y}
                            onChange={(e) => setEditingRoi({ ...editingRoi, y: parseFloat(e.target.value) })}
                            className="w-full h-1.5 bg-bambu-dark-tertiary rounded-lg cursor-pointer accent-green-500"
                          />
                          <span className="text-xs text-bambu-gray">{Math.round(editingRoi.y * 100)}%</span>
                        </div>
                        <div>
                          <label className="text-xs text-bambu-gray">{t('printers.width')}</label>
                          <input
                            type="range"
                            min="0.1"
                            max="1"
                            step="0.01"
                            value={editingRoi.w}
                            onChange={(e) => setEditingRoi({ ...editingRoi, w: parseFloat(e.target.value) })}
                            className="w-full h-1.5 bg-bambu-dark-tertiary rounded-lg cursor-pointer accent-green-500"
                          />
                          <span className="text-xs text-bambu-gray">{Math.round(editingRoi.w * 100)}%</span>
                        </div>
                        <div>
                          <label className="text-xs text-bambu-gray">{t('printers.height')}</label>
                          <input
                            type="range"
                            min="0.1"
                            max="1"
                            step="0.01"
                            value={editingRoi.h}
                            onChange={(e) => setEditingRoi({ ...editingRoi, h: parseFloat(e.target.value) })}
                            className="w-full h-1.5 bg-bambu-dark-tertiary rounded-lg cursor-pointer accent-green-500"
                          />
                          <span className="text-xs text-bambu-gray">{Math.round(editingRoi.h * 100)}%</span>
                        </div>
                      </div>
                      <p className="text-xs text-bambu-gray">
                        {t('printers.roi.instruction')}
                      </p>
                    </div>
                  ) : roiCamera === 'birdseye' && !printer.plate_detection_roi_birdseye ? (
                    // Never saved for BirdsEye: the backend's default, not a value someone set (#3870).
                    <p className="text-xs text-bambu-gray">
                      {t('printers.roi.defaultNotSet', { camera: t('camera.switch.names.birdseye') })}
                    </p>
                  ) : (
                    <p className="text-xs text-bambu-gray">
                      {t('printers.roi.current', {
                        x: Math.round((plateCheckResult.roi?.x || 0.15) * 100),
                        y: Math.round((plateCheckResult.roi?.y || 0.35) * 100),
                        w: Math.round((plateCheckResult.roi?.w || 0.70) * 100),
                        h: Math.round((plateCheckResult.roi?.h || 0.55) * 100),
                      })}
                    </p>
                  )}
                </div>
              )}
            </div>
            <div className="flex justify-end gap-2 p-4">
              {plateCheckResult.needs_calibration ? (
                <>
                  <Button variant="ghost" onClick={() => closePlateCheckModal()}>
                    {t('common.cancel')}
                  </Button>
                  <Button
                    onClick={() => handleCalibratePlate()}
                    disabled={isCalibrating}
                  >
                    {isCalibrating ? (
                      <>
                        <Loader2 className="w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)] mr-2 animate-spin" />
                        {t('printers.plateDetection.calibrating')}
                      </>
                    ) : (
                      t('printers.plateDetection.calibrateEmptyPlate')
                    )}
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="ghost" onClick={() => handleCalibratePlate()} disabled={isCalibrating}>
                    {isCalibrating ? t('printers.plateDetection.adding') : t('printers.plateDetection.addReference', { count: plateReferences?.references.length || 0, max: plateReferences?.max_references || 5 })}
                  </Button>
                  <Button onClick={() => closePlateCheckModal()}>
                    {t('common.close')}
                  </Button>
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Plate changer refill confirmation (#3575): at 0 the queue holds all jobs for this
          printer, so resetting the count releases them and must not happen on a stray tap. */}
      {showRefillConfirm && plateCapacity != null && (
        // React events bubble through the portal to the card's onClick, which would
        // switch the compact card size on a backdrop click.
        <div onClick={(e) => e.stopPropagation()}>
        <ConfirmModal
          title={t('printers.plateChanger.refillConfirmTitle')}
          message={t('printers.plateChanger.refillConfirmMessage', { capacity: plateCapacity })}
          confirmText={t('printers.plateChanger.refill')}
          variant="warning"
          onConfirm={() => {
            refillPlatesMutation.mutate();
            setShowRefillConfirm(false);
          }}
          onCancel={() => setShowRefillConfirm(false)}
        />
        </div>
      )}

      {unloadAllUnit && (
        <ConfirmModal
          title={t('printers.ams.unloadAllTitle')}
          message={t('printers.ams.unloadAllMessage', { unit: unloadAllUnit })}
          confirmText={t('printers.ams.unloadAll')}
          variant="default"
          onConfirm={() => {
            unloadAllAmsMutation.mutate(unloadAllUnit);
            setUnloadAllUnit(null);
          }}
          onCancel={() => setUnloadAllUnit(null)}
        />
      )}

      {/* Power On Confirmation */}
      {showPowerOnConfirm && smartPlug && (
        <ConfirmModal
          title={t('printers.confirm.powerOnTitle')}
          message={t('printers.confirm.powerOnMessage', { name: printer.name })}
          confirmText={t('printers.confirm.powerOnButton')}
          variant="default"
          onConfirm={() => {
            powerControlMutation.mutate('on');
            setShowPowerOnConfirm(false);
          }}
          onCancel={() => setShowPowerOnConfirm(false)}
        />
      )}

      {/* Entering Maintenance Mode (#1476): takes the optional reason (#3800).
          On a printing printer it also warns, because entering disconnects
          MQTT, which stops progress tracking + completion notifications for
          the in-flight job. */}
      {confirmMaintenanceEnter && (
        <ConfirmModal
          title={t(isMidPrint ? 'printers.maintenance.confirmMidPrintTitle' : 'printers.maintenance.menuEnter')}
          message={t(isMidPrint ? 'printers.maintenance.confirmMidPrintMessage' : 'printers.maintenance.confirmMessage', { name: printer.name })}
          confirmText={t('printers.maintenance.menuEnter')}
          variant={isMidPrint ? 'danger' : 'default'}
          dismissible={maintenanceReason.trim() === ''}
          onConfirm={() => {
            maintenanceMutation.mutate({ isActive: false, reason: maintenanceReason });
            setConfirmMaintenanceEnter(false);
          }}
          onCancel={() => {
            setMaintenanceReason('');
            setConfirmMaintenanceEnter(false);
          }}
        >
          <MaintenanceReasonField id={`maintenance_reason_${printer.id}`} value={maintenanceReason} onChange={setMaintenanceReason} autoFocus />
        </ConfirmModal>
      )}

      {/* Power Off Confirmation */}
      {showPowerOffConfirm && smartPlug && (
        <ConfirmModal
          title={t('printers.confirm.powerOffTitle')}
          message={
            status?.state === 'RUNNING'
              ? t('printers.confirm.powerOffWarning', { name: printer.name })
              : t('printers.confirm.powerOffMessage', { name: printer.name })
          }
          confirmText={t('printers.confirm.powerOffButton')}
          variant="danger"
          onConfirm={() => {
            powerControlMutation.mutate('off');
            setShowPowerOffConfirm(false);
          }}
          onCancel={() => setShowPowerOffConfirm(false)}
        />
      )}

      {/* HA entity toggle confirmation (Show on Printer Card switches) */}
      {haToggleConfirm && (
        <ConfirmModal
          title={t('printers.confirm.haToggleTitle', { name: haToggleConfirm.name })}
          message={
            status?.state === 'RUNNING'
              ? t('printers.confirm.haToggleWarning', { name: printer.name, entity: haToggleConfirm.ha_entity_id || haToggleConfirm.name })
              : t('printers.confirm.haToggleMessage', { entity: haToggleConfirm.ha_entity_id || haToggleConfirm.name })
          }
          confirmText={t('printers.confirm.haToggleButton')}
          variant={status?.state === 'RUNNING' ? 'danger' : 'default'}
          onConfirm={() => {
            runScriptMutation.mutate({ id: haToggleConfirm.id, action: 'toggle' });
            setHaToggleConfirm(null);
          }}
          onCancel={() => setHaToggleConfirm(null)}
        />
      )}

      {/* Stop Print Confirmation */}
      {showStopConfirm && (
        <ConfirmModal
          title={t('printers.confirm.stopTitle')}
          message={t('printers.confirm.stopMessage', { name: printer.name })}
          confirmText={t('printers.confirm.stopButton')}
          variant="danger"
          onConfirm={() => {
            stopPrintMutation.mutate();
            setShowStopConfirm(false);
          }}
          onCancel={() => setShowStopConfirm(false)}
        />
      )}

      {/* Stop during a queue preheat: cancel the queued job (#3839) */}
      {showPreheatStopConfirm && queuePreheat && (
        <ConfirmModal
          title={t('printers.queuePreheat.stopConfirmTitle')}
          message={t('printers.queuePreheat.stopConfirmMessage', {
            job: queuePreheat.job_name ?? `#${queuePreheat.queue_item_id}`,
            printer: printer.name,
          })}
          confirmText={t('printers.queuePreheat.stopConfirmButton')}
          variant="danger"
          onConfirm={() => {
            cancelPreheatMutation.mutate(queuePreheat.queue_item_id);
            setShowPreheatStopConfirm(false);
          }}
          onCancel={() => setShowPreheatStopConfirm(false)}
        />
      )}

      {/* Pause Print Confirmation */}
      {showPauseConfirm && (
        <ConfirmModal
          title={t('printers.confirm.pauseTitle')}
          message={t('printers.confirm.pauseMessage', { name: printer.name })}
          confirmText={t('printers.confirm.pauseButton')}
          variant="default"
          onConfirm={() => {
            pausePrintMutation.mutate();
            setShowPauseConfirm(false);
          }}
          onCancel={() => setShowPauseConfirm(false)}
        />
      )}

      {/* Resume Print Confirmation */}
      {showResumeConfirm && (
        <ConfirmModal
          title={t('printers.confirm.resumeTitle')}
          message={t('printers.confirm.resumeMessage', { name: printer.name })}
          confirmText={t('printers.confirm.resumeButton')}
          variant="default"
          onConfirm={() => {
            resumePrintMutation.mutate();
            setShowResumeConfirm(false);
          }}
          onCancel={() => setShowResumeConfirm(false)}
        />
      )}

      {/* Skip Objects Modal */}
      <SkipObjectsModal
        printerId={printer.id}
        isOpen={showSkipObjectsModal}
        onClose={() => setShowSkipObjectsModal(false)}
      />

      {/* HMS Error Modal */}
      {showHMSModal && (
        <HMSErrorModal
          printerName={printer.name}
          errors={status?.hms_errors || []}
          onClose={() => setShowHMSModal(false)}
          printerId={printer.id}
          hasPermission={hasPermission}
          runoutGuidance={runoutGuidance}
        />
      )}

      {/* AI failure detection modal (#1546) */}
      {showAiModal && (
        <AiDetectionModal
          printerName={printer.name}
          detection={aiDetection}
          lastError={aiLastError}
          lastErrorCode={aiLastErrorCode}
          printerId={printer.id}
          status={status}
          detectionCamera={printer.detection_camera}
          externalCamera={hasExternalCamera(printer)}
          onClose={() => setShowAiModal(false)}
        />
      )}

      {/* AMS Filament Backup status / control modal (#1762) */}
      {amsBackupModalOpen && status && (
        <AmsBackupModal
          isOpen={amsBackupModalOpen}
          state={status.ams_filament_backup}
          amsUnits={status.ams ?? undefined}
          amsExtruderMap={status.ams_extruder_map}
          isDualNozzle={printer.nozzle_count === 2 || status?.temperatures?.nozzle_2 !== undefined}
          canToggle={hasPermission('printers:control')}
          pending={setAmsBackupMutation.isPending}
          onToggle={(next) => setAmsBackupMutation.mutate(next)}
          onClose={() => setAmsBackupModalOpen(false)}
        />
      )}

      {/* AMS History Modal */}
      {amsHistoryModal && (
        <AMSHistoryModal
          isOpen={!!amsHistoryModal}
          onClose={() => setAmsHistoryModal(null)}
          printerId={printer.id}
          printerName={printer.name}
          amsId={amsHistoryModal.amsId}
          amsLabel={amsHistoryModal.amsLabel}
          initialMode={amsHistoryModal.mode}
          thresholds={amsThresholds}
        />
      )}

      {/* Heater History Modal (nozzle / bed / chamber) */}
      {heaterHistoryModal && (
        <HeaterHistoryModal
          isOpen={!!heaterHistoryModal}
          onClose={() => setHeaterHistoryModal(null)}
          printerId={printer.id}
          printerName={printer.name}
          initialKind={heaterHistoryModal.initialKind}
          availableKinds={heaterHistoryModal.availableKinds}
        />
      )}

      {/* Assign Spool Modal */}
      {assignSpoolModal && (
        <AssignSpoolModal
          isOpen={!!assignSpoolModal}
          onClose={() => {
            setAssignSpoolModal(null);
            // Opened from the drying popover, which shows again with the new spool.
            queryClient.invalidateQueries({ queryKey: ['drying-plan', printer.id] });
          }}
          printerId={assignSpoolModal.printerId}
          amsId={assignSpoolModal.amsId}
          trayId={assignSpoolModal.trayId}
          trayInfo={assignSpoolModal.trayInfo}
          spoolmanEnabled={!!spoolmanEnabled}
        />
      )}

      {linkTagTarget && <LinkTagModal target={linkTagTarget} onClose={() => setLinkTagTarget(null)} />}

      {/* Configure AMS Slot Modal */}
      {configureSlotModal && (
        <ConfigureAmsSlotModal
          isOpen={!!configureSlotModal}
          onClose={() => setConfigureSlotModal(null)}
          printerId={printer.id}
          slotInfo={configureSlotModal}
          printerModel={mapModelCode(printer.model) || undefined}
          nozzleDiameter={resolveSlotNozzleDiameter(status, configureSlotModal.amsId, configureSlotModal.trayId)}
          printerState={status?.state}
          onSuccess={() => {
            // Refresh slot presets to show updated profile name
            queryClient.invalidateQueries({ queryKey: ['slotPresets', printer.id] });
            // Printer status will update automatically via WebSocket when AMS data changes
            queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
          }}
        />
      )}

      {/* Which hotend to feed — only asked on a printer with a Filament Track Switch */}
      {feedDirectionRequest && (
        <FeedDirectionModal
          slotLabel={feedDirectionRequest.slotLabel}
          amsId={feedDirectionRequest.amsId}
          slotId={feedDirectionRequest.slotId}
          extruderSlots={status?.extruder_slots ?? {}}
          isLoading={loadAmsTrayMutation.isPending}
          onConfirm={(extruderId) =>
            loadAmsTrayMutation.mutate({ trayId: feedDirectionRequest.trayId, extruderId })
          }
          onCancel={() => setFeedDirectionRequest(null)}
        />
      )}

      {/* Edit Printer Modal */}
      {showEditModal && (
        <EditPrinterModal
          printer={printer}
          onClose={() => setShowEditModal(false)}
        />
      )}

      {/* Firmware Update Modal */}
      {showFirmwareModal && firmwareInfo && (
        <FirmwareUpdateModal
          printer={printer}
          firmwareInfo={firmwareInfo}
          printerState={status?.state ?? null}
          onClose={() => setShowFirmwareModal(false)}
        />
      )}

      {/* AMS Drying Popover — fixed position to avoid overflow/z-index issues */}
      {/* Hidden, not closed, while the assign dialog opened from one of its
          slot tiles is up; it shows again with the new spool afterwards. */}
      {dryingPopoverAmsId !== null && dryingPopoverPos && !assignSpoolModal && (() => {
        const maxTemp = dryingMaxTemp(dryingPopoverModuleType);
        const popoverAms = amsData.find(a => a.id === dryingPopoverAmsId);
        const showStatus = dryingPopoverView === 'status' && !!popoverAms;
        const dryerTiles = popoverAms ? buildDryerTiles(popoverAms, dryingPlan, !showStatus) : [];
        const popoverAmsLabel = popoverAms ? (amsLabels?.[popoverAms.id] || getAmsLabel(popoverAms.id, popoverAms.ams_type)) : '';
        // Start waits for the plan's answer for this open, never an earlier one.
        const planLoading = dryingPlanQuery.isFetching;
        const planFailed = !dryingPlan && dryingPlanQuery.isError;
        // The AMS 3H's dryer is in the unit's own humidity/temperature zone of two slots.
        const popoverAms3h = isAms3hUnit(popoverAms);
        const cycleRunning = !!popoverAms && popoverAms.dry_time > 0;
        // The settings of a running cycle ("Change"): starting now restarts it.
        // It has no start time row, so it always restarts now.
        const restarting = !showStatus && dryingInChangeView;
        const startPending = startDryingMutation.isPending || restartDryingMutation.isPending;
        const closePopover = () => setDryingPopoverAmsId(null);
        // One value cell per settings row, all the same width and flush right:
        // the value right-aligned, then a fixed slot for its unit (or the
        // select's chevron), so every value ends at the same x.
        const fieldId = (name: string) => `drying-${printer.id}-${name}`;
        const fieldLabel = 'min-w-0 text-[length:var(--pc-t11,11px)] text-bambu-gray-light font-medium';
        const valueCell = `w-24 ${DRYING_CONTROL_HEIGHT} shrink-0 flex items-center rounded border bg-bambu-dark border-bambu-dark-tertiary focus-within:border-bambu-green has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-bambu-green/60`;
        const numberField = 'min-w-0 flex-1 h-full pl-1.5 bg-transparent text-right text-white text-[length:var(--pc-t11,11px)] font-medium tabular-nums focus:outline-none [appearance:textfield] [&::-webkit-outer-spin-button]:appearance-none [&::-webkit-inner-spin-button]:appearance-none';
        const unitSlot = 'w-6 shrink-0 text-center text-[length:var(--pc-t10,10px)] text-bambu-gray-light';
        // Close under its field, so label, field and slider read as one group.
        const slider = `w-full h-1 mt-1 accent-bambu-green cursor-pointer rounded-full ${DRYING_FOCUS_RING}`;
        // Segments and chips: the chosen one a quieter fill with a green
        // border; solid green is the Start button's alone.
        const segment = (selected: boolean) =>
          `${DRYING_CONTROL_HEIGHT} rounded-lg border text-[length:var(--pc-t11,11px)] font-medium truncate transition-colors ${DRYING_TOUCH_HEIGHT} ${DRYING_FOCUS_RING} ${
            selected
              ? 'bg-bambu-dark-tertiary border-bambu-green text-white'
              : 'bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary'
          }`;
        const tempRange = `${DRYING_MIN_TEMP}–${maxTemp}°C`;
        const hoursRange = '1–24h';
        // The secondary buttons beside a wide one (Change | Stop, Back | Restart).
        const sideButton = `shrink-0 px-4 ${DRYING_CONTROL_HEIGHT} bg-bambu-dark border border-bambu-dark-tertiary hover:bg-bambu-dark-tertiary text-white text-[length:var(--pc-t11,11px)] font-medium rounded-lg transition-colors disabled:opacity-50 ${DRYING_TOUCH_HEIGHT} ${DRYING_FOCUS_RING}`;
        return (
          <>
            {/* Backdrop */}
            <div
              className="fixed inset-0 z-[100] cursor-default"
              data-testid="drying-popover-backdrop"
              onMouseDown={() => {
                // The click that dismisses the native datetime picker lands
                // here; it must not close the popover. The input is still
                // focused at mousedown, so remember that and swallow the
                // matching click.
                dryingBackdropSkipCloseRef.current =
                  dryingAtTimeInputRef.current !== null &&
                  document.activeElement === dryingAtTimeInputRef.current;
              }}
              onClick={() => {
                if (dryingBackdropSkipCloseRef.current) {
                  dryingBackdropSkipCloseRef.current = false;
                  return;
                }
                closePopover();
              }}
            />
            {/* An 'above' popover is anchored by its bottom edge (CSS
                bottom) so late-appearing content grows it upward, staying on
                screen and glued to the trigger. maxHeight caps to the space
                on the anchored side; when the viewport is too short the body
                scrolls and the footer stays pinned. dvh so iOS Safari's
                bottom toolbar doesn't clip the footer. */}
            <div
              ref={dryingPopoverRef}
              tabIndex={-1}
              role="dialog"
              aria-label={`${cycleRunning ? t('printers.drying.active') : t('printers.drying.start')}${popoverAmsLabel ? ` · ${popoverAmsLabel}` : ''}`}
              className="fixed z-[101] flex flex-col w-[280px] cursor-default outline-none bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl shadow-2xl overflow-hidden"
              style={{
                left: dryingPopoverPos.left,
                ...(dryingPopoverPos.placement === 'above'
                  ? {
                      bottom: `calc(100dvh - ${dryingPopoverPos.anchorY}px)`,
                      maxHeight: `${dryingPopoverPos.anchorY - 8}px`,
                    }
                  : {
                      top: dryingPopoverPos.top,
                      maxHeight: `calc(100dvh - ${dryingPopoverPos.top}px - 8px)`,
                    }),
              }}
              onClick={e => e.stopPropagation()}
            >
              {/* Header: the flame over the slot circles (inset as the rows'
                  boxes inset them) and as wide, so the title lines up with the
                  spool names; the close button ends on the right content edge. */}
              <div className="shrink-0 flex items-center gap-2 px-3 py-1.5">
                <span className="shrink-0 ml-[calc(0.5rem+1px)] w-[var(--pc-i4,1rem)] flex justify-center">
                  <Flame className={`w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] ${cycleRunning ? 'text-amber-400' : 'text-bambu-green'}`} aria-hidden />
                </span>
                <span className="min-w-0 truncate text-[length:var(--pc-t11,11px)] text-white font-semibold">
                  {cycleRunning ? t('printers.drying.active') : t('printers.drying.start')}
                </span>
                {popoverAmsLabel && (
                  <span className="shrink-0 text-[length:var(--pc-t11,11px)] text-bambu-gray-light">{popoverAmsLabel}</span>
                )}
                <button
                  type="button"
                  onClick={closePopover}
                  aria-label={t('common.close')}
                  title={t('common.close')}
                  data-drying-close
                  data-testid="drying-popover-close"
                  className={`ml-auto shrink-0 p-1.5 rounded-md text-bambu-gray-light hover:text-white hover:bg-bambu-dark-tertiary transition-colors ${DRYING_FOCUS_RING}`}
                >
                  <X className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)]" aria-hidden />
                </button>
              </div>
              <div className="shrink-0 h-px bg-bambu-dark-tertiary" />
              {showStatus && popoverAms ? (
                <>
                  <div className="px-3 py-2.5 overflow-y-auto min-h-0">
                    <DryingStatusView
                      minutesLeft={popoverAms.dry_time}
                      stalled={!!popoverAms.dry_countdown_stalled}
                      targetTemp={popoverAms.dry_target_temp}
                      totalHours={popoverAms.dry_duration_hours ?? null}
                      filament={popoverAms.dry_filament}
                      currentTemp={popoverAms3h ? popoverAms.dryer_temp ?? null : popoverAms.temp}
                      humidity={popoverAms3h ? popoverAms.dryer_humidity ?? null : popoverAms.humidity}
                      tiles={dryerTiles}
                    />
                  </div>
                  <div className="shrink-0 h-px bg-bambu-dark-tertiary" />
                  {!status?.drying_screen_only && (
                    // Stop takes the room its longer label needs ("Trocknung stoppen").
                    <div className="shrink-0 flex gap-2 px-3 pt-2.5 pb-3">
                      <button
                        type="button"
                        onClick={e => changeDryingCycle(e.detail === 0)}
                        disabled={stopDryingMutation.isPending}
                        data-testid="drying-status-change"
                        data-drying-initial
                        className={sideButton}
                      >
                        {t('printers.drying.change')}
                      </button>
                      {/* Two clicks: the first turns it into "Confirm stop" for a
                          few seconds (the line under it runs out with them),
                          the second stops the cycle. */}
                      <button
                        type="button"
                        onClick={() => {
                          if (!dryingStopArmed) {
                            setDryingStopArmed(true);
                            return;
                          }
                          setDryingStopArmed(false);
                          const amsId = popoverAms.id;
                          stopDryingMutation.mutate(amsId, {
                            onSuccess: () => setDryingPopoverAmsId(current => (current === amsId ? null : current)),
                          });
                        }}
                        disabled={stopDryingMutation.isPending}
                        data-testid="drying-status-stop"
                        data-armed={dryingStopArmed || undefined}
                        className={`relative overflow-hidden flex-1 min-w-0 px-2 ${DRYING_CONTROL_HEIGHT} border text-[length:var(--pc-t11,11px)] font-medium rounded-lg truncate transition-colors disabled:opacity-50 ${DRYING_TOUCH_HEIGHT} ${DRYING_FOCUS_RING} ${
                          dryingStopArmed
                            ? 'bg-red-500 border-red-500 hover:bg-red-600 text-white'
                            : 'bg-red-500/15 border-red-500/50 hover:bg-red-500/25 text-red-300'
                        }`}
                      >
                        {stopDryingMutation.isPending
                          ? t('printers.drying.stoppingDrying')
                          : dryingStopArmed ? t('printers.drying.confirmStop') : t('printers.drying.stop')}
                        {dryingStopArmed && (
                          <span
                            aria-hidden
                            className="absolute left-0 bottom-0 h-0.5 w-full bg-white/70 origin-left animate-drying-stop-countdown motion-reduce:hidden"
                            style={{ animationDuration: `${DRYING_STOP_CONFIRM_MS}ms` }}
                          />
                        )}
                      </button>
                      {/* The label change, said aloud. */}
                      <span className="sr-only" aria-live="polite" data-testid="drying-status-stop-live">
                        {dryingStopArmed ? t('printers.drying.confirmStop') : ''}
                      </span>
                    </div>
                  )}
                </>
              ) : (<>
              {/* Body */}
              <div className="px-3 py-2.5 space-y-2.5 overflow-y-auto min-h-0">
                {/* The dryer's slots with their spools and last drying (#3892);
                    each row's tooltip says it opens the assign dialog. The
                    header's value is what Start will run. */}
                <div>
                  <DryerSlotsHeader settings={{ temp: dryingTemp, hours: dryingDuration }} />
                  <DryerSlotTiles tiles={dryerTiles} runTemp={dryingTemp} flagOver />
                  {/* The caption and warnings belong to the rows above. */}
                  {dryingPlan && (
                    <div className="mt-1 empty:hidden">
                      <DryingPlanSummary
                        plan={dryingPlan}
                        tiles={dryerTiles}
                        currentTemp={dryingTemp}
                        onUseTemp={temp => editDryingTemp(clampDryingTemp(temp, dryingPopoverModuleType))}
                      />
                    </div>
                  )}
                </div>
                {planLoading && (
                  <p className="flex items-center gap-1.5 text-[length:var(--pc-t10,10px)] text-bambu-gray-light" data-testid="drying-plan-loading">
                    <Loader2 className="w-3 h-3 animate-spin" aria-hidden />
                    {t('printers.drying.planLoading')}
                  </p>
                )}
                {planFailed && (
                  <p className="text-[length:var(--pc-t10,10px)] text-amber-300" data-testid="drying-plan-failed">
                    {t('printers.drying.planFailed')}
                  </p>
                )}
                {dryingRestartError && (
                  <p role="alert" className="text-[length:var(--pc-t10,10px)] text-red-300" data-testid="drying-restart-error">
                    {dryingRestartError}
                  </p>
                )}
                {/* Filament type select */}
                <div className="flex items-center justify-between gap-2">
                  <label htmlFor={fieldId('filament')} className={fieldLabel}>{t('printers.drying.filament')}</label>
                  <div className="w-24 shrink-0">
                    <ToolbarDropdown
                      id={fieldId('filament')}
                      value={dryingFilament}
                      options={[
                        ...Object.keys(dryingPresets),
                        // The plan's filament when the presets table has no row for it.
                        ...(dryingPresets[dryingFilament] ? [] : [dryingFilament]),
                      ].map(fil => ({ value: fil, label: fil }))}
                      onChange={fil => {
                        // Picking a filament also sets its preset's temperature and time.
                        ['temp', 'hours', 'filament'].forEach(field => dryingUserEditedRef.current.add(field as 'temp' | 'hours' | 'filament'));
                        setDryingFilament(fil);
                        const preset = dryingPresets[fil];
                        if (preset) {
                          const key = dryingPopoverModuleType === 'n3s' ? 'n3s' : 'n3f';
                          setDryingTemp(preset[key]);
                          setDryingDuration(dryingPopoverModuleType === 'n3s' ? preset.n3s_hours : preset.n3f_hours);
                        }
                      }}
                      fullWidth
                      compact
                    />
                  </div>
                </div>
                {/* Temperature: the slider spans exactly the dryer's range. */}
                <div>
                  <div className="flex items-center justify-between gap-2">
                    {/* The unit is in the name too: the field's own "°C" is not read out. */}
                    <label htmlFor={fieldId('temp')} className={fieldLabel}>
                      {t('printers.drying.temperature')}<span className="sr-only">{' (°C)'}</span>
                    </label>
                    <div className={valueCell}>
                      <NumberInput
                        id={fieldId('temp')}
                        min={DRYING_MIN_TEMP}
                        max={maxTemp}
                        value={dryingTemp}
                        onChange={editDryingTemp}
                        fallback={DRYING_MIN_TEMP}
                        title={tempRange}
                        className={numberField}
                        data-drying-initial
                      />
                      <span className={unitSlot} aria-hidden>°C</span>
                    </div>
                  </div>
                  <input
                    type="range"
                    min={DRYING_MIN_TEMP}
                    max={maxTemp}
                    value={dryingTemp}
                    onChange={e => editDryingTemp(Number(e.target.value))}
                    aria-label={t('printers.drying.temperature')}
                    aria-valuetext={`${dryingTemp}°C`}
                    title={tempRange}
                    className={slider}
                  />
                </div>
                {/* Duration */}
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <label htmlFor={fieldId('hours')} className={fieldLabel}>
                      {t('printers.drying.duration')}<span className="sr-only">{' (h)'}</span>
                    </label>
                    <div className={valueCell}>
                      <NumberInput
                        id={fieldId('hours')}
                        min={1}
                        max={24}
                        value={dryingDuration}
                        onChange={editDryingDuration}
                        fallback={1}
                        title={hoursRange}
                        className={numberField}
                      />
                      <span className={unitSlot} aria-hidden>h</span>
                    </div>
                  </div>
                  <input
                    type="range"
                    min={1}
                    max={24}
                    value={dryingDuration}
                    onChange={e => editDryingDuration(Number(e.target.value))}
                    aria-label={t('printers.drying.duration')}
                    aria-valuetext={`${dryingDuration}h`}
                    title={hoursRange}
                    className={slider}
                  />
                </div>
                {/* Rotate tray — disabled when any tray in THIS AMS has its
                    filament threaded out into the feed tube. The whole AMS
                    rotates as one mechanism (all 4 spools turn together), so a
                    single loaded slot locks the entire unit. Bambu per-tray
                    `state`: 9 = empty, 10 = spool present but not loaded
                    (rotation possible), 11 = loaded into tube (rotation impossible).
                    Catches both mid-print (active feed) AND idle-with-threaded-
                    filament — the H2D's post-print state leaves filament in the
                    tube but tray_now resets to 255, which a tray_now-only check
                    would silently miss. The state code differs by firmware, so
                    the loaded slot (tray_now, extruder_slots) counts too. */}
                {(() => {
                  // The AMS 3H can't turn its spools (the backend always sends rotate_tray false).
                  if (isAms3hUnit(popoverAms)) return null;
                  const trayLoadedInThisAms = amsHasLoadedTray(popoverAms, status?.tray_now, status?.extruder_slots);
                  const rotateChecked = dryingRotateTray && !trayLoadedInThisAms;
                  // Why it is off, under the row where it can be read (and is
                  // read out with the switch), not in a tooltip.
                  return (
                    <div>
                      <div className={`flex items-center justify-between gap-2 ${DRYING_TOUCH_HEIGHT}`}>
                        <label htmlFor={fieldId('rotate')} className={`${fieldLabel} ${trayLoadedInThisAms ? 'opacity-50' : 'cursor-pointer'}`}>
                          {t('printers.drying.rotateTray')}
                        </label>
                        <Toggle
                          id={fieldId('rotate')}
                          checked={rotateChecked}
                          onChange={setDryingRotateTray}
                          disabled={trayLoadedInThisAms}
                          describedBy={trayLoadedInThisAms ? fieldId('rotate-reason') : undefined}
                        />
                      </div>
                      {trayLoadedInThisAms && (
                        <p id={fieldId('rotate-reason')} className="mt-1 text-[length:var(--pc-t10,10px)] text-bambu-gray-light" data-testid="drying-rotate-reason">
                          {t('printers.drying.rotateUnavailableReason')}
                        </p>
                      )}
                    </div>
                  );
                })()}
                {/* Start mode: now / after delay / at time (#2638). Not for a
                    running cycle's settings: Restart is always now. */}
                {!restarting && (
                <div>
                  <span id={fieldId('start')} className={`${fieldLabel} mb-1 block`}>{t('printers.drying.startMode')}</span>
                  <div role="group" aria-labelledby={fieldId('start')} className="grid grid-cols-3 gap-1">
                    {(['now', 'delay', 'at_time'] as const).map(mode => {
                      const label = t(mode === 'now' ? 'printers.drying.modeNow' : mode === 'delay' ? 'printers.drying.modeDelay' : 'printers.drying.modeAtTime');
                      return (
                        <button
                          key={mode}
                          type="button"
                          aria-pressed={dryingStartMode === mode}
                          title={label}
                          onClick={() => setDryingStartMode(mode)}
                          className={`px-1 ${segment(dryingStartMode === mode)}`}
                        >
                          {label}
                        </button>
                      );
                    })}
                  </div>
                  {dryingStartMode === 'delay' && (
                    // Inline chips: a dropdown menu would be clipped by
                    // the popover's scrollable body.
                    <div className="mt-1.5 grid grid-cols-4 gap-1">
                      {DRYING_DELAY_OPTIONS.map(min => (
                        <button
                          key={min}
                          type="button"
                          aria-pressed={dryingDelayMinutes === min}
                          onClick={() => setDryingDelayMinutes(min)}
                          className={segment(dryingDelayMinutes === min)}
                        >
                          {formatDurationFromHours(min / 60)}
                        </button>
                      ))}
                    </div>
                  )}
                  {dryingStartMode === 'at_time' && (
                    <input
                      ref={dryingAtTimeInputRef}
                      type="datetime-local"
                      data-testid="drying-start-at"
                      aria-labelledby={fieldId('start')}
                      value={dryingStartAt}
                      onChange={e => setDryingStartAt(e.target.value)}
                      className={`mt-1.5 w-full ${DRYING_CONTROL_HEIGHT} px-2 bg-bambu-dark border border-bambu-dark-tertiary rounded text-white text-[length:var(--pc-t11,11px)] focus:border-bambu-green [color-scheme:dark] ${DRYING_FOCUS_RING}`}
                    />
                  )}
                </div>
                )}
              </div>
              <div className="shrink-0 h-px bg-bambu-dark-tertiary" />
              {/* Footer; a running cycle's settings get Back to its status,
                  laid out as its Change | Stop. */}
              <div className="shrink-0 flex gap-2 px-3 pt-2.5 pb-3">
                {restarting && (
                  <button
                    type="button"
                    onClick={e => backToDryingStatus(e.detail === 0)}
                    disabled={dryingRestartRunning}
                    data-testid="drying-change-back"
                    className={sideButton}
                  >
                    {t('common.back')}
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => {
                    if (dryingPopoverAmsId !== null) {
                      // Clamp rotateTray off when any tray in this AMS is loaded into
                      // the tube — the rotate UI is disabled there, but the state may
                      // linger as `true` from a previous AMS, or a print may have
                      // started while the popover was open. Without this clamp the
                      // Start payload would carry rotate_tray=true and firmware would
                      // reject with dry_sf_reason=[3] (ConsumableAtAmsOutlet).
                      const trayLoadedInThisAms = amsHasLoadedTray(popoverAms, status?.tray_now, status?.extruder_slots);
                      const rotate = dryingRotateTray && !trayLoadedInThisAms;
                      const params = {
                        amsId: dryingPopoverAmsId,
                        temp: dryingTemp,
                        duration: dryingDuration,
                        filament: dryingFilament,
                        rotateTray: rotate,
                      };
                      if (restarting) {
                        setDryingRestartError(null);
                        restartDryingMutation.mutate(params);
                      } else if (dryingStartMode === 'now') {
                        startDryingMutation.mutate(params);
                      } else {
                        const startAfter = computeStartAfter(dryingStartMode, dryingDelayMinutes, dryingStartAt);
                        if (startAfter) scheduleDryingMutation.mutate({ ...params, startAfter });
                      }
                    }
                  }}
                  disabled={planLoading || unassigningSpool || startPending || scheduleDryingMutation.isPending || (dryingStartMode === 'at_time' && !dryingStartAt)}
                  data-testid="drying-start-confirm"
                  className={`flex-1 min-w-0 px-2 truncate ${DRYING_CONTROL_HEIGHT} bg-bambu-green hover:bg-bambu-green/80 text-white text-[length:var(--pc-t11,11px)] font-semibold rounded-lg transition-colors disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-white/70 ${DRYING_TOUCH_HEIGHT}`}
                >
                  {dryingStartMode !== 'now'
                    ? t('printers.drying.schedule')
                    : startPending
                      ? t('printers.drying.startingDrying')
                      : restarting ? t('printers.drying.restartWithSettings') : t('printers.drying.start')}
                </button>
              </div>
              </>)}
            </div>
            {/* Anchor arrow pointing at the flame button; a fixed sibling
                since the popover clips its own overflow. */}
            <div
              className="fixed z-[102] w-2.5 h-2.5 rotate-45 bg-bambu-dark-secondary border-bambu-dark-tertiary pointer-events-none"
              style={{
                left: dryingPopoverPos.left + dryingPopoverPos.arrowLeft - 5,
                top: dryingPopoverPos.anchorY - 5,
                ...(dryingPopoverPos.placement === 'above'
                  ? { borderRightWidth: 1, borderBottomWidth: 1 }
                  : { borderLeftWidth: 1, borderTopWidth: 1 }),
              }}
            />
          </>
        );
      })()}
    </Card>
  );
}

/**
 * A printer's access code, hidden unless shown (#3624). It is eight
 * characters read off the printer's screen, some easy to confuse, and a typo
 * was only found by the failed connection check.
 */
function AccessCodeInput({
  value,
  onChange,
  placeholder,
  required,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  required?: boolean;
}) {
  const { t } = useTranslation();
  const [shown, setShown] = useState(false);
  return (
    <div className="relative">
      <input
        {...NO_AUTOFILL_SECRET}
        type={shown ? 'text' : 'password'}
        required={required}
        aria-label={t('printers.accessCode')}
        className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none pr-10"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
      />
      <button
        type="button"
        onClick={() => setShown(!shown)}
        className="absolute right-2 top-1/2 -translate-y-1/2 text-bambu-gray hover:text-white"
        aria-label={shown ? t('printers.hideAccessCode') : t('printers.showAccessCode')}
      >
        {shown ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
      </button>
    </div>
  );
}

export function AddPrinterModal({
  onClose,
  onAdd,
  existingSerials,
}: {
  onClose: () => void;
  onAdd: (data: PrinterCreate) => void;
  existingSerials: string[];
}) {
  const { t } = useTranslation();
  const [form, setForm] = useState<PrinterCreate>({
    name: '',
    serial_number: '',
    ip_address: '',
    access_code: '',
    model: '',
    location: '',
    auto_archive: true,
  });

  // Discovery state
  const [discovering, setDiscovering] = useState(false);
  const [discovered, setDiscovered] = useState<DiscoveredPrinter[]>([]);
  const [discoveryError, setDiscoveryError] = useState('');
  const [hasScanned, setHasScanned] = useState(false);
  const [isDocker, setIsDocker] = useState(false);
  const [detectedSubnets, setDetectedSubnets] = useState<string[]>([]);
  const [subnet, setSubnet] = useState('');
  // Custom subnet — `__custom__` sentinel in the dropdown reveals a CIDR
  // text input so users can scan a subnet Bambuddy isn't directly on
  // (printer behind a router on a different L3 segment — SSDP multicast
  // won't cross that boundary, only an active unicast scan will). #1564
  const [customSubnet, setCustomSubnet] = useState('');
  const [useCustomSubnet, setUseCustomSubnet] = useState(false);
  const [scanProgress, setScanProgress] = useState({ scanned: 0, total: 0 });
  const [showDiagnostic, setShowDiagnostic] = useState(false);

  // Setup-time pre-flight: run the connection diagnostic on save and warn
  // (not block) when checks fail, so the user doesn't add a printer that
  // immediately shows offline. checkingSave = probe in flight; saveWarning =
  // failed result awaiting an explicit "save anyway".
  const [checkingSave, setCheckingSave] = useState(false);
  const [saveWarning, setSaveWarning] = useState<PrinterDiagnosticResult | null>(null);

  // A field the connection check reads was changed: its warning is about
  // values no longer in the form, so it goes, and the next save checks the
  // new ones (#3624).
  const setCheckedFields = (patch: Partial<typeof form>) => {
    setForm((f) => ({ ...f, ...patch }));
    setSaveWarning(null);
  };

  // Fetch discovery info on mount + restore the last custom CIDR the user
  // typed (kept in localStorage so they don't retype `10.1.1.0/24` every
  // time they open this modal).
  useEffect(() => {
    discoveryApi.getInfo().then(info => {
      setIsDocker(info.is_docker);
      if (info.subnets.length > 0) {
        setDetectedSubnets(info.subnets);
        setSubnet(info.subnets[0]);
      }
    }).catch(() => {
      // Ignore errors, assume not Docker
    });
    try {
      const saved = localStorage.getItem('bambuddy.discovery.customSubnet');
      if (saved) setCustomSubnet(saved);
    } catch {
      // localStorage unavailable (private mode, quota); recall is opportunistic
    }
  }, []);

  // Filter out already-added printers
  const newPrinters = discovered.filter(p => !existingSerials.includes(p.serial));

  const handleAddSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setCheckingSave(true);
    try {
      const result = await api.diagnoseConnection({
        ip_address: form.ip_address.trim(),
        serial_number: form.serial_number.trim() || undefined,
        access_code: form.access_code || undefined,
      });
      if (result.checks.some((c) => c.status === 'fail')) {
        setSaveWarning(result);
        return;
      }
    } catch {
      // Diagnostic infrastructure failed — never block the save on it.
    } finally {
      setCheckingSave(false);
    }
    onAdd(form);
  };

  const startDiscovery = async () => {
    setDiscoveryError('');
    setDiscovered([]);
    setDiscovering(true);
    setHasScanned(false);
    setScanProgress({ scanned: 0, total: 0 });

    // Native installs fall back to subnet scanning when the user picks
    // "Custom" — SSDP can't reach a printer on a different L3 segment
    // (#1564). Docker mode always uses subnet scan (multicast unavailable).
    const scanCidr = useCustomSubnet ? customSubnet.trim() : subnet;
    const wantsSubnetScan = isDocker || useCustomSubnet;

    if (wantsSubnetScan && useCustomSubnet) {
      try {
        localStorage.setItem('bambuddy.discovery.customSubnet', scanCidr);
      } catch {
        // localStorage write best-effort; user just retypes next time
      }
    }

    try {
      if (wantsSubnetScan) {
        await discoveryApi.startSubnetScan(scanCidr);

        // Poll for scan status and results
        const pollInterval = setInterval(async () => {
          try {
            const status = await discoveryApi.getScanStatus();
            setScanProgress({ scanned: status.scanned, total: status.total });

            const printers = await discoveryApi.getDiscoveredPrinters();
            setDiscovered(printers);

            if (!status.running) {
              clearInterval(pollInterval);
              setDiscovering(false);
              setHasScanned(true);
            }
          } catch (e) {
            console.error('Failed to get scan status:', e);
          }
        }, 500);
      } else {
        // Use SSDP discovery for native installs
        await discoveryApi.startDiscovery(10);

        // Poll for discovered printers every second
        const pollInterval = setInterval(async () => {
          try {
            const printers = await discoveryApi.getDiscoveredPrinters();
            setDiscovered(printers);
          } catch (e) {
            console.error('Failed to get discovered printers:', e);
          }
        }, 1000);

        // Stop after 10 seconds
        setTimeout(async () => {
          clearInterval(pollInterval);
          try {
            await discoveryApi.stopDiscovery();
          } catch {
            // Ignore stop errors
          }
          setDiscovering(false);
          setHasScanned(true);
          // Final fetch
          try {
            const printers = await discoveryApi.getDiscoveredPrinters();
            setDiscovered(printers);
          } catch (e) {
            console.error('Failed to get final discovered printers:', e);
          }
        }, 10000);
      }
    } catch (e) {
      console.error('Failed to start discovery:', e);
      setDiscoveryError(e instanceof Error ? e.message : t('printers.discovery.failedToStart'));
      setDiscovering(false);
      setHasScanned(true);
    }
  };

  // Reuse module-level mapModelCode

  const selectPrinter = (printer: DiscoveredPrinter) => {
    // Don't pre-fill serial if it's a placeholder (unknown-*) - user needs to enter actual serial
    const serialNumber = printer.serial.startsWith('unknown-') ? '' : printer.serial;
    setCheckedFields({
      name: printer.name || '',
      serial_number: serialNumber,
      ip_address: printer.ip_address,
      model: mapModelCode(printer.model),
    });
    // Clear discovery results after selection
    setDiscovered([]);
  };

  // Cleanup discovery on unmount
  useEffect(() => {
    return () => {
      discoveryApi.stopDiscovery().catch(() => {});
      discoveryApi.stopSubnetScan().catch(() => {});
    };
  }, []);

  // Close on Escape key
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  return (
    <>
    <div
      className="fixed inset-0 bg-black/50 flex items-start sm:items-center justify-center z-50 p-4 overflow-y-auto"
      onClick={onClose}
    >
      <Card className="w-full max-w-md my-auto max-h-[calc(100vh-2rem)] overflow-y-auto" onClick={(e: React.MouseEvent) => e.stopPropagation()}>
        <CardContent>
          <h2 className="text-xl font-semibold mb-4">{t('printers.addPrinter')}</h2>

          {/* Discovery Section */}
          <div className="mb-4 pb-4 border-b border-bambu-dark-tertiary">
            {/* Subnet picker — always visible. The dropdown lists detected
                interface subnets and a "Custom..." sentinel that reveals
                a CIDR text input for printers on a different L3 segment
                (router, VLAN, etc.). #1564 */}
            <div className="mb-3">
              <label className="block text-sm text-bambu-gray mb-1">
                {t('printers.discovery.subnetToScan')}
              </label>
              {detectedSubnets.length > 0 ? (
                <select
                  className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
                  value={useCustomSubnet ? '__custom__' : subnet}
                  onChange={(e) => {
                    if (e.target.value === '__custom__') {
                      setUseCustomSubnet(true);
                    } else {
                      setUseCustomSubnet(false);
                      setSubnet(e.target.value);
                    }
                  }}
                  disabled={discovering}
                >
                  {detectedSubnets.map(s => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                  <option value="__custom__">{t('printers.discovery.customSubnetOption')}</option>
                </select>
              ) : (
                <input
                  type="text"
                  className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
                  value={subnet}
                  onChange={(e) => setSubnet(e.target.value)}
                  placeholder="192.168.1.0/24"
                  disabled={discovering}
                />
              )}
              {useCustomSubnet && (
                <input
                  type="text"
                  aria-label={t('printers.discovery.customSubnetLabel')}
                  className="mt-2 w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
                  value={customSubnet}
                  onChange={(e) => setCustomSubnet(e.target.value)}
                  placeholder="10.1.1.0/24"
                  disabled={discovering}
                />
              )}
              <p className="mt-1 text-xs text-bambu-gray">
                {isDocker
                  ? t('printers.discovery.dockerNote')
                  : t('printers.discovery.customSubnetNote')}
              </p>
            </div>


            <Button
              type="button"
              variant="secondary"
              onClick={startDiscovery}
              disabled={discovering}
              className="w-full"
            >
              {discovering ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin" />
                  {(isDocker || useCustomSubnet) && scanProgress.total > 0
                    ? t('printers.discovery.scanProgress', { scanned: scanProgress.scanned, total: scanProgress.total })
                    : t('printers.discovery.scanning')}
                </>
              ) : (
                <>
                  <Search className="w-4 h-4" />
                  {(isDocker || useCustomSubnet) ? t('printers.discovery.scanSubnet') : t('printers.discovery.discoverNetwork')}
                </>
              )}
            </Button>

            {discoveryError && (
              <div className="mt-2 text-sm text-red-700 dark:text-red-400">{discoveryError}</div>
            )}

            {newPrinters.length > 0 && (
              <div className="mt-3 space-y-2 max-h-40 overflow-y-auto">
                {newPrinters.map((printer) => (
                  <div
                    key={printer.serial}
                    className="flex items-center justify-between p-2 bg-bambu-dark rounded-lg hover:bg-bambu-dark-secondary cursor-pointer transition-colors"
                    onClick={() => selectPrinter(printer)}
                  >
                    <div className="min-w-0 flex-1">
                      <p className="font-medium text-white text-sm truncate">
                        {printer.name || printer.serial}
                      </p>
                      <p className="text-xs text-bambu-gray truncate">
                        {mapModelCode(printer.model) || t('printers.discovery.unknown')} • {printer.ip_address}
                        {printer.serial.startsWith('unknown-') && (
                          <span className="text-yellow-500"> • {t('printers.discovery.serialRequired')}</span>
                        )}
                      </p>
                    </div>
                    <ChevronDown className="w-4 h-4 text-bambu-gray -rotate-90 flex-shrink-0 ml-2" />
                  </div>
                ))}
              </div>
            )}

            {discovering && (
              <p className="mt-2 text-sm text-bambu-gray text-center">
                {(isDocker || useCustomSubnet) ? t('printers.discovery.scanningSubnet') : t('printers.discovery.scanningNetwork')}
              </p>
            )}

            {hasScanned && !discovering && discovered.length === 0 && (
              <p className="mt-2 text-sm text-bambu-gray text-center">
                {(isDocker || useCustomSubnet) ? t('printers.discovery.noPrintersFoundSubnet') : t('printers.discovery.noPrintersFoundNetwork')}
              </p>
            )}

            {hasScanned && !discovering && discovered.length > 0 && newPrinters.length === 0 && (
              <p className="mt-2 text-sm text-bambu-gray text-center">
                {t('printers.discovery.allConfigured')}
              </p>
            )}
          </div>
          <form onSubmit={handleAddSubmit} className="space-y-4">
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.name')}</label>
              <input
                type="text"
                required
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder={t('printers.modal.myPrinter')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.ipAddress')}</label>
              <input
                type="text"
                required
                pattern="(\d{1,3}(\.\d{1,3}){3}|[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*)"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.ip_address}
                onChange={(e) => setCheckedFields({ ip_address: e.target.value })}
                placeholder={t('printers.modal.hostPlaceholder')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.serialNumber')}</label>
              <input
                type="text"
                required
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.serial_number}
                onChange={(e) => setCheckedFields({ serial_number: e.target.value })}
                placeholder="01P00A000000000"
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.accessCode')}</label>
              <AccessCodeInput
                required
                value={form.access_code}
                onChange={(access_code) => setCheckedFields({ access_code })}
                placeholder={t('printers.modal.fromPrinterSettings')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.modal.modelOptional')}</label>
              <select
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.model || ''}
                onChange={(e) => setForm({ ...form, model: e.target.value })}
              >
                <option value="">{t('printers.modal.selectModel')}</option>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'A1' })}>
                  <option value="A1">A1</option>
                  <option value="A1 Mini">A1 Mini</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'A2' })}>
                  <option value="A2L">A2L</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'H2' })}>
                  <option value="H2C">H2C</option>
                  <option value="H2D">H2D</option>
                  <option value="H2D Pro">H2D Pro</option>
                  <option value="H2S">H2S</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'H3' })}>
                  <option value="H3C">H3C</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'P' })}>
                  <option value="P1P">P1P</option>
                  <option value="P1S">P1S</option>
                  <option value="P2S">P2S</option>
                  <option value="P3C">P3C</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'X1' })}>
                  <option value="X1">X1</option>
                  <option value="X1C">X1 Carbon</option>
                  <option value="X1E">X1E</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'X2' })}>
                  <option value="X2D">X2D</option>
                </optgroup>
              </select>
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.modal.locationGroup')}</label>
              <input
                type="text"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.location || ''}
                onChange={(e) => setForm({ ...form, location: e.target.value })}
                placeholder={t('printers.modal.locationPlaceholder')}
                maxLength={100}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.locationHelp')}</p>
            </div>
            <div className="flex items-center gap-2">
              <input
                type="checkbox"
                id="auto_archive"
                checked={form.auto_archive}
                onChange={(e) => setForm({ ...form, auto_archive: e.target.checked })}
                className="rounded border-bambu-dark-tertiary bg-bambu-dark text-bambu-green focus:ring-bambu-green"
              />
              <label htmlFor="auto_archive" className="text-sm text-bambu-gray">
                {t('printers.modal.autoArchiveLabel')}
              </label>
            </div>
            <button
              type="button"
              onClick={() => setShowDiagnostic(true)}
              disabled={!form.ip_address.trim()}
              className="w-full flex items-center justify-center gap-2 px-3 py-2 text-sm text-bambu-gray hover:text-white disabled:opacity-40 disabled:cursor-not-allowed border border-bambu-dark-tertiary rounded-lg transition-colors"
            >
              <Stethoscope className="w-4 h-4" />
              {t('diagnostic.runButton')}
            </button>
            {saveWarning ? (
              <div className="rounded-lg bg-amber-50 dark:bg-amber-500/10 border border-amber-300 dark:border-amber-500/30 p-3 space-y-3">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0 text-amber-600 dark:text-amber-400" />
                  <p className="text-sm text-amber-700 dark:text-amber-300">{t('printers.addPreflight.warning')}</p>
                </div>
                <DiagnosticChecklist result={saveWarning} />
                <div className="flex gap-3">
                  {/* Runs the check again on the form's values: the printer
                      may just have been switched on (#3624). */}
                  <Button type="submit" variant="secondary" disabled={checkingSave} className="flex-1">
                    {checkingSave ? t('printers.addPreflight.checking') : t('printers.addPreflight.checkAgain')}
                  </Button>
                  <Button type="button" onClick={() => onAdd(form)} className="flex-1">
                    {t('printers.addPreflight.saveAnyway')}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex gap-3 pt-2">
                <Button type="button" variant="secondary" onClick={onClose} className="flex-1">
                  {t('common.cancel')}
                </Button>
                <Button type="submit" disabled={checkingSave} className="flex-1">
                  {checkingSave ? t('printers.addPreflight.checking') : t('printers.addPrinter')}
                </Button>
              </div>
            )}
          </form>
        </CardContent>
      </Card>
    </div>
    {showDiagnostic && (
      <ConnectionDiagnosticModal
        connection={{
          ip_address: form.ip_address.trim(),
          serial_number: form.serial_number.trim() || undefined,
          access_code: form.access_code || undefined,
        }}
        printerName={form.name || null}
        onClose={() => setShowDiagnostic(false)}
      />
    )}
    </>
  );
}

function FirmwareUpdateModal({
  printer,
  firmwareInfo,
  printerState,
  onClose,
}: {
  printer: Printer;
  firmwareInfo: FirmwareUpdateInfo;
  printerState: string | null;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  const canUpdate = hasPermission('firmware:update');
  // Firmware goes onto the SD card the printer prints from: only while idle.
  const printerIdle = IDLE_PRINTER_STATES.includes(printerState ?? '');
  const [uploadStatus, setUploadStatus] = useState<FirmwareUploadStatus | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [pollInterval, setPollInterval] = useState<NodeJS.Timeout | null>(null);
  const [selectedVersion, setSelectedVersion] = useState<string | null>(
    firmwareInfo.update_available ? firmwareInfo.latest_version : null,
  );

  // Prepare check query — runs when a version is selected and user can update
  const { data: prepareInfo, isLoading: isPreparing } = useQuery({
    // Asked again once the printer turns idle: a busy printer's answer says no.
    queryKey: ['firmwarePrepare', printer.id, selectedVersion, printerIdle],
    queryFn: () => firmwareApi.prepareUpload(printer.id, selectedVersion ?? undefined),
    staleTime: 30000,
    enabled: !!selectedVersion && canUpdate && !isUploading,
  });

  // Start upload mutation
  const uploadMutation = useMutation({
    mutationFn: () => firmwareApi.startUpload(printer.id, selectedVersion ?? undefined),
    onSuccess: () => {
      setIsUploading(true);
      // Start polling for status
      const interval = setInterval(async () => {
        try {
          const status = await firmwareApi.getUploadStatus(printer.id);
          setUploadStatus(status);
          if (status.status === 'complete' || status.status === 'error') {
            clearInterval(interval);
            setPollInterval(null);
            setIsUploading(false);
            if (status.status === 'complete') {
              showToast(t('printers.firmwareModal.uploadedToast'), 'success');
              queryClient.invalidateQueries({ queryKey: ['firmwareUpdate', printer.id] });
            }
          }
        } catch {
          // Ignore errors during polling
        }
      }, 2000);
      setPollInterval(interval);
    },
    onError: (error: Error) => {
      showToast(t('printers.firmwareModal.uploadFailed', { error: error.message }), 'error');
      setIsUploading(false);
    },
  });

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      if (pollInterval) clearInterval(pollInterval);
    };
  }, [pollInterval]);

  const handleStartUpload = () => {
    setUploadStatus(null);
    uploadMutation.mutate();
  };

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <Card className="w-full max-w-md mx-4">
        <CardContent>
          <div className="flex items-start gap-3 mb-4">
            <div className={`p-2 rounded-full ${firmwareInfo.update_available ? 'bg-orange-100 dark:bg-orange-500/20' : 'bg-status-ok/20'}`}>
              {firmwareInfo.update_available
                ? <Download className="w-5 h-5 text-orange-600 dark:text-orange-400" />
                : <CheckCircle className="w-5 h-5 text-status-ok" />}
            </div>
            <div className="flex-1">
              <h3 className="text-lg font-semibold text-white">
                {firmwareInfo.update_available ? t('printers.firmwareModal.title') : t('printers.firmwareModal.titleUpToDate')}
              </h3>
              <p className="text-sm text-bambu-gray mt-1">
                {printer.name}
              </p>
            </div>
          </div>

          {/* Version Info */}
          {(() => {
            const selectedEntry = selectedVersion
              ? firmwareInfo.available_versions?.find((v) => v.version === selectedVersion)
              : null;
            const displayVersion = selectedVersion ?? firmwareInfo.latest_version;
            const displayNotes = selectedEntry?.release_notes ?? firmwareInfo.release_notes;
            const showSecondLine = !!displayVersion && displayVersion !== firmwareInfo.current_version;
            return (
              <div className="bg-bambu-dark rounded-lg p-3 mb-4">
                <div className="flex justify-between items-center text-sm">
                  <span className="text-bambu-gray">{t('printers.firmwareModal.currentVersion')}</span>
                  <span className={`font-mono ${showSecondLine ? 'text-white' : 'text-status-ok'}`}>
                    {firmwareInfo.current_version || t('common.unknown')}
                  </span>
                </div>
                {showSecondLine && (
                  <div className="flex justify-between items-center text-sm mt-1">
                    <span className="text-bambu-gray">{t('printers.firmwareModal.latestVersion')}</span>
                    <span className="text-orange-700 dark:text-orange-400 font-mono">{displayVersion}</span>
                  </div>
                )}
                {displayNotes && (
                  <details className="mt-3 text-sm" open={!showSecondLine} key={displayVersion ?? 'none'}>
                    <summary className={`cursor-pointer hover:underline ${showSecondLine ? 'text-orange-700 dark:text-orange-400' : 'text-status-ok'}`}>
                      {t('printers.firmwareModal.releaseNotes')}
                    </summary>
                    <div className="mt-2 text-bambu-gray text-xs max-h-40 overflow-y-auto whitespace-pre-wrap">
                      {displayNotes}
                    </div>
                  </details>
                )}
              </div>
            );
          })()}

          {/* Available versions list */}
          {firmwareInfo.available_versions && firmwareInfo.available_versions.length > 0 && !isUploading && uploadStatus?.status !== 'complete' && (
            <div className="mb-4">
              <div className="text-xs text-bambu-gray mb-2">{t('printers.firmwareModal.availableVersions')}</div>
              <div className="max-h-56 overflow-y-auto border border-bambu-dark-tertiary rounded-lg divide-y divide-bambu-dark-tertiary">
                {firmwareInfo.available_versions.map((v) => {
                  const isCurrent = firmwareInfo.current_version === v.version;
                  const isSelected = selectedVersion === v.version;
                  const cmp = firmwareInfo.current_version
                    ? compareFwVersions(v.version, firmwareInfo.current_version)
                    : 0;
                  const relLabel = isCurrent
                    ? t('printers.firmwareModal.currentBadge')
                    : cmp > 0
                      ? t('printers.firmwareModal.newerBadge')
                      : t('printers.firmwareModal.olderBadge');
                  const relClass = isCurrent
                    ? 'text-bambu-gray'
                    : cmp > 0
                      ? 'text-orange-700 dark:text-orange-400'
                      : 'text-blue-700 dark:text-blue-400';
                  return (
                    <button
                      key={v.version}
                      type="button"
                      disabled={!v.file_available || !canUpdate || isCurrent}
                      onClick={() => setSelectedVersion(v.version)}
                      className={`w-full text-left px-3 py-2 text-sm flex items-center justify-between gap-2 transition-colors ${
                        isSelected ? 'bg-orange-50 dark:bg-orange-500/10' : 'hover:bg-bambu-dark'
                      } ${!v.file_available || !canUpdate || isCurrent ? 'opacity-60 cursor-not-allowed' : 'cursor-pointer'}`}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="font-mono text-white">{v.version}</span>
                        <span className={`text-xs ${relClass}`}>{relLabel}</span>
                      </div>
                      <span className={`text-xs px-2 py-0.5 rounded-full ${
                        isCurrent
                          ? 'bg-blue-50 dark:bg-blue-500/15 text-blue-700 dark:text-blue-400 border border-blue-300 dark:border-blue-500/30'
                          : v.file_available
                            ? 'bg-bambu-green/15 text-bambu-green border border-bambu-green/30'
                            : 'bg-bambu-gray/10 text-bambu-gray border border-bambu-gray/30'
                      }`}>
                        {isCurrent
                          ? t('printers.firmwareModal.installed')
                          : v.file_available
                          ? t('printers.firmwareModal.usable')
                          : t('printers.firmwareModal.unavailable')}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {/* Status / Progress (only when a version is selected) */}
          {!selectedVersion ? null : isPreparing ? (
            <div className="flex items-center gap-2 text-bambu-gray text-sm mb-4">
              <Loader2 className="w-4 h-4 animate-spin" />
              {t('printers.firmwareModal.checkingPrereqs')}
            </div>
          ) : prepareInfo && !isUploading && !uploadStatus ? (
            <div className="mb-4">
              {prepareInfo.can_proceed && !printerIdle ? (
                <div className="flex items-center gap-2 text-red-700 dark:text-red-400 text-sm">
                  <AlertCircle className="w-4 h-4 flex-shrink-0" />
                  {t('printers.firmwareModal.printerBusy')}
                </div>
              ) : prepareInfo.can_proceed ? (
                <div className="flex items-center gap-2 text-bambu-green text-sm">
                  <Box className="w-4 h-4" />
                  {t('printers.firmwareModal.sdCardReady')}
                </div>
              ) : (
                <div className="space-y-1">
                  {prepareInfo.errors.map((error, i) => (
                    <div key={i} className="flex items-center gap-2 text-red-700 dark:text-red-400 text-sm">
                      <AlertCircle className="w-4 h-4 flex-shrink-0" />
                      {error}
                    </div>
                  ))}
                </div>
              )}
            </div>
          ) : null}

          {/* Upload Progress */}
          {(isUploading || uploadStatus) && uploadStatus && (
            <div className="mb-4">
              <div className="flex items-center justify-between text-sm mb-1">
                <span className="text-bambu-gray capitalize">{uploadStatus.status}</span>
                <span className="text-white">{uploadStatus.progress}%</span>
              </div>
              <div className="w-full bg-bambu-dark-tertiary rounded-full h-2">
                <div
                  className={`h-2 rounded-full transition-all ${
                    uploadStatus.status === 'error' ? 'bg-status-error' :
                    uploadStatus.status === 'complete' ? 'bg-status-ok' : 'bg-orange-500'
                  } ${uploadStatus.status === 'uploading' ? 'animate-pulse' : ''}`}
                  style={{ width: `${uploadStatus.progress}%` }}
                />
              </div>
              <p className="text-xs text-bambu-gray mt-1">{uploadStatus.message}</p>
              {uploadStatus.error && (
                <p className="text-xs text-red-700 dark:text-red-400 mt-1">{uploadStatus.error}</p>
              )}
            </div>
          )}

          {/* Success Message */}
          {uploadStatus?.status === 'complete' && (
            <div className="bg-bambu-green/10 border border-bambu-green/30 rounded-lg p-3 mb-4">
              <p className="text-sm text-bambu-green font-medium mb-2">
                {t('printers.firmwareModal.uploadedSuccess')}
              </p>
              <p className="text-xs text-bambu-gray">
                {t('printers.firmwareModal.applyInstructions')}
              </p>
              <ol className="text-xs text-bambu-gray mt-1 list-decimal list-inside space-y-1">
                <li dangerouslySetInnerHTML={{ __html: t('printers.firmwareModal.step1') }} />
                <li dangerouslySetInnerHTML={{ __html: t('printers.firmwareModal.step2') }} />
                <li dangerouslySetInnerHTML={{ __html: t('printers.firmwareModal.step3') }} />
                <li>{t('printers.firmwareModal.step4')}</li>
              </ol>
            </div>
          )}

          {/* Buttons */}
          <div className="flex gap-2 justify-end">
            <Button variant="secondary" onClick={onClose}>
              {uploadStatus?.status === 'complete' ? t('printers.firmwareModal.done') : t('common.cancel')}
            </Button>
            {prepareInfo?.can_proceed && printerIdle && !isUploading && uploadStatus?.status !== 'complete' && canUpdate && (
              <Button
                onClick={handleStartUpload}
                disabled={uploadMutation.isPending}
              >
                {uploadMutation.isPending ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin mr-2" />
                    {t('printers.firmwareModal.starting')}
                  </>
                ) : (
                  <>
                    <Download className="w-4 h-4 mr-2" />
                    {t('printers.firmwareModal.uploadFirmware')}
                  </>
                )}
              </Button>
            )}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

/** Why a printer is in maintenance mode, optional (#3800). */
function MaintenanceReasonField({
  id,
  value,
  onChange,
  autoFocus,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  autoFocus?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div>
      <label htmlFor={id} className="block text-sm text-bambu-gray mb-1">
        {t('printers.maintenance.reasonLabel')}
      </label>
      <input
        type="text"
        id={id}
        value={value}
        maxLength={200}
        autoFocus={autoFocus}
        onChange={(e) => onChange(e.target.value)}
        placeholder={t('printers.maintenance.reasonPlaceholder')}
        className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
      />
    </div>
  );
}

function EditPrinterModal({
  printer,
  onClose,
}: {
  printer: Printer;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { authEnabled, isAdmin } = useAuth();
  const [form, setForm] = useState({
    name: printer.name,
    ip_address: printer.ip_address,
    access_code: '',
    model: printer.model || '',
    location: printer.location || '',
    auto_archive: printer.auto_archive,
    is_active: printer.is_active,
    maintenance_reason: printer.maintenance_reason ?? '',
    wear_cost_per_hour: printer.wear_cost_per_hour ? String(printer.wear_cost_per_hour) : '',
    abrasive_wear_cost_per_hour: printer.abrasive_wear_cost_per_hour ? String(printer.abrasive_wear_cost_per_hour) : '',
    dispatch_priority: printer.dispatch_priority != null ? String(printer.dispatch_priority) : '',
    // '' follows the app setting (#2860)
    require_plate_clear: printer.require_plate_clear == null ? '' : printer.require_plate_clear ? 'on' : 'off',
    plate_capacity: printer.plate_capacity != null ? String(printer.plate_capacity) : '',
    plate_changer_show_count: printer.plate_changer_show_count ?? true,
  });
  const { data: settings } = useUiSettings();
  const currency = getCurrencySymbol(settings?.currency || 'USD');

  // Groups can be given a location (#1727), so a move changes who can use the
  // printer. Non-admins can't read groups; the server refuses their move instead.
  const { data: groups } = useQuery({
    queryKey: ['groups'],
    queryFn: () => api.getGroups(),
    enabled: authEnabled && isAdmin,
  });
  const newLocation = form.location.trim();
  const accessChangedFor =
    newLocation !== (printer.location || '')
      ? (groups ?? [])
          .filter(
            (g) =>
              g.restrict_printers &&
              (g.locations ?? []).some((loc) => loc === printer.location || loc === newLocation)
          )
          .map((g) => g.name)
      : [];

  // Setup-time pre-flight — same warn-on-save as the Add-Printer dialog, so an
  // edit that breaks connectivity (e.g. a mistyped IP) is caught before save.
  const [checkingSave, setCheckingSave] = useState(false);
  const [saveWarning, setSaveWarning] = useState<PrinterDiagnosticResult | null>(null);

  // A field the connection check reads was changed: its warning is about
  // values no longer in the form, so it goes, and the next save checks the
  // new ones (#3624).
  const setCheckedFields = (patch: Partial<typeof form>) => {
    setForm((f) => ({ ...f, ...patch }));
    setSaveWarning(null);
  };

  const updateMutation = useMutation({
    mutationFn: (data: Partial<PrinterCreate>) => api.updatePrinter(printer.id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      onClose();
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToUpdate'), 'error'),
  });

  // Close on Escape key
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  const doSave = () => {
    const data: Partial<PrinterCreate> = {
      name: form.name,
      ip_address: form.ip_address,
      model: form.model || undefined,
      // null clears it; leaving it out kept the old location
      location: form.location.trim() || null,
      auto_archive: form.auto_archive,
      is_active: form.is_active,
      // Empty or 0 turns wear cost off for this printer (#694)
      wear_cost_per_hour: Number(form.wear_cost_per_hour) > 0 ? Number(form.wear_cost_per_hour) : null,
      // Empty or 0: abrasive filament wears at the normal rate (#3911)
      abrasive_wear_cost_per_hour: Number(form.abrasive_wear_cost_per_hour) > 0 ? Number(form.abrasive_wear_cost_per_hour) : null,
      // Empty clears it; 0 is a real place (first) (#2915)
      dispatch_priority: form.dispatch_priority.trim() === '' ? null : Math.max(0, Math.round(Number(form.dispatch_priority)) || 0),
      // null follows the app setting (#2860)
      require_plate_clear: form.require_plate_clear === '' ? null : form.require_plate_clear === 'on',
    };
    // Empty, 0 or negative turns plate changer counting off (#3575); only sent when changed,
    // and the count itself is never sent
    const capacityRaw = Math.round(Number(form.plate_capacity));
    const plateCapacityValue = form.plate_capacity.trim() === '' || !(capacityRaw > 0) ? null : Math.min(999, capacityRaw);
    if (plateCapacityValue !== (printer.plate_capacity ?? null)) {
      data.plate_capacity = plateCapacityValue;
    }
    // Only sent when changed, so a stale form can't bring back an old
    // reason; the server clears it when maintenance mode is off (#3800)
    const reasonValue = form.maintenance_reason.trim() || null;
    if (!form.is_active && reasonValue !== (printer.maintenance_reason ?? null)) {
      data.maintenance_reason = reasonValue;
    }
    // Display setting (#3575): only sent when changed
    if (form.plate_changer_show_count !== (printer.plate_changer_show_count ?? true)) {
      data.plate_changer_show_count = form.plate_changer_show_count;
    }
    // Only include access_code if it was changed
    if (form.access_code) {
      data.access_code = form.access_code;
    }
    updateMutation.mutate(data);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setCheckingSave(true);
    try {
      const result = await api.diagnoseConnection({
        ip_address: form.ip_address.trim(),
        serial_number: printer.serial_number,
        access_code: form.access_code || undefined,
      });
      if (result.checks.some((c) => c.status === 'fail')) {
        setSaveWarning(result);
        return;
      }
    } catch {
      // Diagnostic infrastructure failed — never block the save on it.
    } finally {
      setCheckingSave(false);
    }
    doSave();
  };

  return (
    <div
      className="fixed inset-0 bg-black/50 flex items-start sm:items-center justify-center z-50 p-4 overflow-y-auto"
      onClick={onClose}
    >
      <Card className="w-full max-w-md my-auto max-h-[calc(100vh-2rem)] overflow-y-auto" onClick={(e: React.MouseEvent) => e.stopPropagation()}>
        <CardContent>
          <h2 className="text-xl font-semibold mb-4">{t('printers.editPrinter')}</h2>
          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.name')}</label>
              <input
                type="text"
                required
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder={t('printers.modal.myPrinter')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.ipAddress')}</label>
              <input
                type="text"
                required
                pattern="(\d{1,3}(\.\d{1,3}){3}|[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*)"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.ip_address}
                onChange={(e) => setCheckedFields({ ip_address: e.target.value })}
                placeholder={t('printers.modal.hostPlaceholder')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.serialNumber')}</label>
              <input
                type="text"
                disabled
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-bambu-gray cursor-not-allowed"
                value={printer.serial_number}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.serialCannotBeChanged')}</p>
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.accessCode')}</label>
              <AccessCodeInput
                value={form.access_code}
                onChange={(access_code) => setCheckedFields({ access_code })}
                placeholder={t('printers.accessCodePlaceholder')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.model')}</label>
              <select
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.model}
                onChange={(e) => setForm({ ...form, model: e.target.value })}
              >
                <option value="">{t('printers.modal.selectModel')}</option>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'A1' })}>
                  <option value="A1">A1</option>
                  <option value="A1 Mini">A1 Mini</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'A2' })}>
                  <option value="A2L">A2L</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'H2' })}>
                  <option value="H2C">H2C</option>
                  <option value="H2D">H2D</option>
                  <option value="H2D Pro">H2D Pro</option>
                  <option value="H2S">H2S</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'H3' })}>
                  <option value="H3C">H3C</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'P' })}>
                  <option value="P1P">P1P</option>
                  <option value="P1S">P1S</option>
                  <option value="P2S">P2S</option>
                  <option value="P3C">P3C</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'X1' })}>
                  <option value="X1">X1</option>
                  <option value="X1C">X1 Carbon</option>
                  <option value="X1E">X1E</option>
                </optgroup>
                <optgroup label={t('printers.modal.seriesGroup', { series: 'X2' })}>
                  <option value="X2D">X2D</option>
                </optgroup>
              </select>
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.modal.locationGroupLabel')}</label>
              <input
                type="text"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.location}
                onChange={(e) => setForm({ ...form, location: e.target.value })}
                placeholder={t('printers.modal.locationPlaceholder')}
                maxLength={100}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.locationHelp')}</p>
              {accessChangedFor.length > 0 && (
                <p className="flex items-start gap-1.5 text-xs text-yellow-700 dark:text-yellow-400 mt-1">
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-px" />
                  {t('printerAccess.moveWarning', { groups: accessChangedFor.join(', ') })}
                </p>
              )}
            </div>
            <div className="flex items-center gap-2">
              <input
                type="checkbox"
                id="edit_auto_archive"
                checked={form.auto_archive}
                onChange={(e) => setForm({ ...form, auto_archive: e.target.checked })}
                className="rounded border-bambu-dark-tertiary bg-bambu-dark text-bambu-green focus:ring-bambu-green"
              />
              <label htmlFor="edit_auto_archive" className="text-sm text-bambu-gray">
                {t('printers.modal.autoArchiveLabel')}
              </label>
            </div>
            <div>
              <label htmlFor="edit_wear_cost" className="block text-sm text-bambu-gray mb-1">
                {t('printers.modal.wearCostLabel', { currency })}
              </label>
              <input
                id="edit_wear_cost"
                type="number"
                min={0}
                step="0.01"
                inputMode="decimal"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.wear_cost_per_hour}
                onChange={(e) => setForm({ ...form, wear_cost_per_hour: e.target.value })}
                placeholder="0.00"
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.wearCostHelp')}</p>
            </div>
            <div>
              <label htmlFor="edit_abrasive_wear_cost" className="block text-sm text-bambu-gray mb-1">
                {t('printers.modal.abrasiveWearCostLabel', { currency })}
              </label>
              <input
                id="edit_abrasive_wear_cost"
                type="number"
                min={0}
                step="0.01"
                inputMode="decimal"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.abrasive_wear_cost_per_hour}
                onChange={(e) => setForm({ ...form, abrasive_wear_cost_per_hour: e.target.value })}
                placeholder={form.wear_cost_per_hour || '0.00'}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.abrasiveWearCostHelp')}</p>
            </div>
            <div>
              <label htmlFor="edit_dispatch_priority" className="block text-sm text-bambu-gray mb-1">
                {t('printers.modal.dispatchPriorityLabel', 'Priority for any-model jobs')}
              </label>
              <input
                id="edit_dispatch_priority"
                type="number"
                min={0}
                step={1}
                inputMode="numeric"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.dispatch_priority}
                onChange={(e) => setForm({ ...form, dispatch_priority: e.target.value })}
                placeholder="-"
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.dispatchPriorityHelp')}</p>
            </div>
            <div>
              <label htmlFor="edit_require_plate_clear" className="block text-sm text-bambu-gray mb-1">
                {t('printers.modal.requirePlateClearLabel')}
              </label>
              <select
                id="edit_require_plate_clear"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.require_plate_clear}
                onChange={(e) => setForm({ ...form, require_plate_clear: e.target.value })}
              >
                <option value="">
                  {t('printers.modal.requirePlateClearDefault', {
                    value: settings?.require_plate_clear ? t('common.on') : t('common.off'),
                  })}
                </option>
                <option value="on">{t('common.on')}</option>
                <option value="off">{t('common.off')}</option>
              </select>
              <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.requirePlateClearHelp')}</p>
            </div>
            <div>
              <label htmlFor="edit_plate_capacity" className="block text-sm text-bambu-gray mb-1">
                {t('printers.modal.plateCapacityLabel')}
              </label>
              <input
                id="edit_plate_capacity"
                type="number"
                min={0}
                max={999}
                step={1}
                inputMode="numeric"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.plate_capacity}
                onChange={(e) => setForm({ ...form, plate_capacity: e.target.value })}
                placeholder={t('printers.modal.plateCapacityPlaceholder')}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.plateCapacityHelp')}</p>
              {form.plate_capacity.trim() !== '' && Number(form.plate_capacity) > 0 && (
                <div className="mt-2">
                  <div className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      id="edit_plate_changer_show_count"
                      checked={form.plate_changer_show_count}
                      onChange={(e) => setForm({ ...form, plate_changer_show_count: e.target.checked })}
                      className="rounded border-bambu-dark-tertiary bg-bambu-dark text-bambu-green focus:ring-bambu-green"
                    />
                    <label htmlFor="edit_plate_changer_show_count" className="text-sm text-bambu-gray">
                      {t('printers.modal.plateChangerShowCount')}
                    </label>
                  </div>
                  <p className="text-xs text-bambu-gray mt-1">{t('printers.modal.plateChangerShowCountHelp')}</p>
                </div>
              )}
            </div>
            {/* Maintenance Mode toggle (#1476) — checkbox is the inverse of
                is_active because the user-facing concept is "is this printer
                in maintenance" not "is it active". */}
            <div>
              <div className="flex items-center gap-2">
                <input
                  type="checkbox"
                  id="edit_maintenance_mode"
                  checked={!form.is_active}
                  onChange={(e) => setForm({ ...form, is_active: !e.target.checked })}
                  className="rounded border-bambu-dark-tertiary bg-bambu-dark text-amber-400 focus:ring-amber-400"
                />
                <label htmlFor="edit_maintenance_mode" className="text-sm text-bambu-gray flex items-center gap-1.5">
                  <Wrench className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
                  {t('printers.maintenance.editFieldLabel')}
                </label>
              </div>
              <p className="text-xs text-bambu-gray/70 mt-1 ml-6">
                {t('printers.maintenance.editFieldHelp')}
              </p>
              {!form.is_active && (
                <div className="mt-2 ml-6">
                  <MaintenanceReasonField
                    id="edit_maintenance_reason"
                    value={form.maintenance_reason}
                    onChange={(maintenance_reason) => setForm({ ...form, maintenance_reason })}
                  />
                </div>
              )}
            </div>
            {saveWarning ? (
              <div className="rounded-lg bg-amber-50 dark:bg-amber-500/10 border border-amber-300 dark:border-amber-500/30 p-3 space-y-3">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0 text-amber-600 dark:text-amber-400" />
                  <p className="text-sm text-amber-700 dark:text-amber-300">{t('printers.addPreflight.warning')}</p>
                </div>
                <DiagnosticChecklist result={saveWarning} />
                <div className="flex gap-3">
                  {/* Runs the check again on the form's values: the printer
                      may just have been switched on (#3624). */}
                  <Button type="submit" variant="secondary" disabled={checkingSave} className="flex-1">
                    {checkingSave ? t('printers.addPreflight.checking') : t('printers.addPreflight.checkAgain')}
                  </Button>
                  <Button
                    type="button"
                    onClick={doSave}
                    className="flex-1"
                    disabled={updateMutation.isPending}
                  >
                    {t('printers.addPreflight.saveAnyway')}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex gap-3 pt-4">
                <Button type="button" variant="secondary" onClick={onClose} className="flex-1">
                  {t('common.cancel')}
                </Button>
                <Button
                  type="submit"
                  className="flex-1"
                  disabled={updateMutation.isPending || checkingSave}
                >
                  {checkingSave
                    ? t('printers.addPreflight.checking')
                    : updateMutation.isPending
                      ? t('common.saving')
                      : t('printers.modal.saveChanges')}
                </Button>
              </div>
            )}
          </form>
        </CardContent>
      </Card>
    </div>
  );
}

// Component to check if a printer is offline (for power dropdown)
function usePrinterOfflineStatus(printerId: number) {
  const { data: status } = useQuery({
    queryKey: ['printerStatus', printerId],
    queryFn: () => api.getPrinterStatus(printerId),
    refetchInterval: 30000,
  });
  return !status?.connected;
}

// Power dropdown item for an offline printer
function PowerDropdownItem({
  printer,
  plug,
  onPowerOn,
  isPowering,
}: {
  printer: Printer;
  plug: { id: number; name: string };
  onPowerOn: (plugId: number) => void;
  isPowering: boolean;
}) {
  const { t } = useTranslation();
  const isOffline = usePrinterOfflineStatus(printer.id);

  // Fetch plug status
  const { data: plugStatus } = useQuery({
    queryKey: ['smartPlugStatus', plug.id],
    queryFn: () => api.getSmartPlugStatus(plug.id),
    refetchInterval: 10000,
  });

  // Only show if printer is offline
  if (!isOffline) {
    return null;
  }

  return (
    <div className="flex items-center justify-between px-3 py-2 hover:bg-gray-100 dark:hover:bg-bambu-dark-tertiary">
      <div className="flex items-center gap-2 min-w-0">
        <span className="text-sm text-white truncate">{printer.name}</span>
        {plugStatus && (
          <span
            className={`text-xs px-1.5 py-0.5 rounded ${
              plugStatus.state === 'ON'
                ? 'bg-bambu-green/20 text-bambu-green'
                : 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400'
            }`}
          >
            {plugStatus.state || '?'}
          </span>
        )}
      </div>
      <button
        onClick={() => onPowerOn(plug.id)}
        disabled={isPowering || plugStatus?.state === 'ON'}
        className={`px-2 py-1 text-xs rounded transition-colors flex items-center gap-1 ${
          plugStatus?.state === 'ON'
            ? 'bg-bambu-green/20 text-bambu-green cursor-default'
            : 'bg-bambu-green/20 text-bambu-green hover:bg-bambu-green hover:text-white'
        }`}
      >
        <Power className="w-3 h-3" />
        {isPowering ? '...' : t('smartPlugs.on')}
      </button>
    </div>
  );
}

export function PrintersPage() {
  const { t } = useTranslation();
  const { resolvedMode, darkAccent, lightAccent } = useTheme();
  const activeAccent = resolvedMode === 'dark' ? darkAccent : lightAccent;
  const accentButtonClass = {
    green: 'bg-green-500 text-white hover:bg-green-400 border-green-400/60',
    teal: 'bg-teal-500 text-white hover:bg-teal-400 border-teal-400/60',
    blue: 'bg-blue-500 text-white hover:bg-blue-400 border-blue-400/60',
    orange: 'bg-orange-500 text-white hover:bg-orange-400 border-orange-400/60',
    purple: 'bg-purple-500 text-white hover:bg-purple-400 border-purple-400/60',
    red: 'bg-red-500 text-white hover:bg-red-400 border-red-400/60',
  }[activeAccent];
  const [showAddModal, setShowAddModal] = useState(false);
  const [hideDisconnected, setHideDisconnected] = useState(() => {
    return localStorage.getItem('hideDisconnectedPrinters') === 'true';
  });
  const [showPowerDropdown, setShowPowerDropdown] = useState(false);
  const [poweringOn, setPoweringOn] = useState<number | null>(null);
  const [sortBy, setSortBy] = useState<SortOption>(() => {
    return (localStorage.getItem('printerSortBy') as SortOption) || 'name';
  });
  const [sortAsc, setSortAsc] = useState<boolean>(() => {
    return localStorage.getItem('printerSortAsc') !== 'false';
  });
  // Card size: 1=small, 2=medium, 3=large, 4=xl
  const [cardSize, setCardSize] = useState<number>(() => {
    const saved = localStorage.getItem('printerCardSize');
    return saved ? parseInt(saved, 10) : 2; // Default to medium
  });
  // Page view: 'cards' = printer cards (default), 'camwall' = grid of live camera tiles
  const [pageView, setPageView] = useState<'cards' | 'camwall'>(() => {
    return localStorage.getItem('printerPageView') === 'camwall' ? 'camwall' : 'cards';
  });
  // Cam-wall settings — per-user, no backend write (a Pi 4 install caps the
  // live count lower than a NUC; default 4 is the documented Pi 4 ceiling).
  const [camWallMaxLive, setCamWallMaxLive] = useState<number>(() => {
    const saved = parseInt(localStorage.getItem('camWallMaxLive') || '', 10);
    return Number.isFinite(saved) && saved > 0 ? saved : 4;
  });
  const [camWallSnapshotSec, setCamWallSnapshotSec] = useState<number>(() => {
    const saved = parseInt(localStorage.getItem('camWallSnapshotSec') || '', 10);
    return Number.isFinite(saved) && saved > 0 ? saved : 8;
  });
  // 'off' hides the printer-state overlay; 'compact' shows only a state chip;
  // 'full' adds progress, layer, and time-left on printing/paused tiles.
  // Defaulting to 'full' because the cards already show this info — users who
  // pick cam-wall view still want to glance the same details without flipping.
  // Kept apart from the card size: S on the cards also means the compact
  // layout, and a wall of 2 cameras wants big tiles next to small cards (#2735).
  const [camWallTileSize, setCamWallTileSize] = useState<number>(() => {
    const saved = parseInt(localStorage.getItem('camWallTileSize') || '', 10);
    return saved >= 1 && saved <= 4 ? saved : DEFAULT_CAM_WALL_TILE_SIZE;
  });
  const [camWallControlsMode, setCamWallControlsMode] = useState<CamWallControlsMode>(savedCamWallControlsMode);
  const [camWallStatusMode, setCamWallStatusMode] = useState<'off' | 'compact' | 'full'>(() => {
    const saved = localStorage.getItem('camWallStatusMode');
    return saved === 'off' || saved === 'compact' || saved === 'full' ? saved : 'full';
  });
  // Derive viewMode from cardSize: S=compact, M/L/XL=expanded
  const viewMode: ViewMode = cardSize === 1 ? 'compact' : 'expanded';
  const [compactDrilldownPrinterId, setCompactDrilldownPrinterId] = useState<number | null>(null);
  const scrollPrinterIntoView = useCallback((printerId: number) => {
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const card = document.getElementById(`printer-card-${printerId}`);
        if (!card) return;
        const fixedHeaderHeight = document.querySelector('header')?.getBoundingClientRect().height ?? 56;
        const top = card.getBoundingClientRect().top + window.scrollY - fixedHeaderHeight - 16;
        window.scrollTo({
          top: Math.max(0, top),
          behavior: 'smooth',
        });
      });
    });
  }, []);
  const openCompactCard = useCallback((printerId: number) => {
    setCompactDrilldownPrinterId(printerId);
    setCardSize(2);
    localStorage.setItem('printerCardSize', '2');
    scrollPrinterIntoView(printerId);
  }, [scrollPrinterIntoView]);
  const returnToCompactCards = useCallback(() => {
    const printerId = compactDrilldownPrinterId;
    setCompactDrilldownPrinterId(null);
    setCardSize(1);
    localStorage.setItem('printerCardSize', '1');
    if (printerId != null) {
      scrollPrinterIntoView(printerId);
    }
  }, [compactDrilldownPrinterId, scrollPrinterIntoView]);
  const [search, setSearch] = useState('');
  // Both filters persist like every other preference on this page (#2833).
  // `search` deliberately does not: a box that silently refills itself on
  // return is more surprising than a dropdown that remembers.
  const [statusFilter, setStatusFilter] = useState<string>(() => {
    // Validated on read: a value the dropdown no longer offers would filter
    // every printer out, and nothing would explain why.
    const saved = localStorage.getItem('printerStatusFilter');
    return isKnownStatusFilter(saved) ? (saved as string) : 'all';
  });
  const [locationFilter, setLocationFilter] = useState<string>(
    () => localStorage.getItem('printerLocationFilter') || 'all'
  );
  const [statusCacheVersion, setStatusCacheVersion] = useState(0);
  const [collapsedSections, setCollapsedSections] = useState<Record<string, boolean>>(() => {
    try {
      const saved = localStorage.getItem('printerCollapsedSections');
      return saved ? JSON.parse(saved) : {};
    } catch { return {}; }
  });
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  // Which way the camera buttons open a stream. Chosen per click from the
  // button's own menu; null until this browser has made a choice, so the
  // stored setting below can act as the default a fresh browser starts from.
  const [chosenCameraViewMode, setChosenCameraViewMode] = useState<CameraViewMode | null>(
    () => readStoredCameraViewMode()
  );
  // The overlays themselves are hosted by the layout, so they stay open on
  // every page (#2737).
  const { openEmbeddedCamera } = useEmbeddedCameras();
  // Opened from a card, a camera belongs to this page (shown nowhere else).
  const openCardCamera = useCallback((id: number, name: string) => openEmbeddedCamera(id, name, 'printers'), [openEmbeddedCamera]);

  const { data: printers, isLoading } = useQuery({
    queryKey: ['printers'],
    queryFn: api.getPrinters,
  });

  // /#printer-card-<id> (the queue "To do" list, #3615): once the
  // printers are loaded, bring that card into view; in S mode open it.
  // Keyed on the navigation (location.key), so following the same link again
  // scrolls again; marked handled only once the card was there to act on, so
  // printers still loading or a filter hiding it retry when those change.
  const { hash: locationHash, key: locationKey } = useLocation();
  const handledCardNav = useRef<string | null>(null);
  useEffect(() => {
    const match = /^#printer-card-(\d+)$/.exec(locationHash);
    if (!match || !printers || handledCardNav.current === locationKey) return;
    const id = Number(match[1]);
    if (!printers.some((p) => p.id === id)) return;
    if (viewMode === 'compact') {
      handledCardNav.current = locationKey;
      openCompactCard(id);
    } else if (document.getElementById(`printer-card-${id}`)) {
      handledCardNav.current = locationKey;
      scrollPrinterIntoView(id);
    }
  }, [locationHash, locationKey, printers, statusFilter, locationFilter, viewMode, openCompactCard, scrollPrinterIntoView]);

  // Fetch the UI-rendering subset of settings. Uses /ui-preferences (not /settings)
  // so users with printers:read but no settings:read still get the values needed
  // to render the clear-plate button, drying presets, AMS thresholds, etc. (#1293).
  const { data: settings } = useQuery({
    queryKey: ['ui-preferences'],
    queryFn: api.getUiPreferences,
  });
  // Only once the preferences are in: deciding on `undefined` meant a check
  // switched off still went out once per printer on every page load.
  const firmwareChecksOn = settings !== undefined && settings.check_printer_firmware !== false;

  // Parse user-configured temperature/fan presets once, with defensive fallback
  // to built-in defaults on parse failure (validators on the backend already
  // reject malformed writes, so this is just forward-compat).
  const effectiveNozzleTempPresets = useMemo(
    () => parsePresetTriple(settings?.nozzle_temp_presets, NOZZLE_TEMP_DEFAULTS, 0, 320),
    [settings?.nozzle_temp_presets],
  );
  const effectiveBedTempPresets = useMemo(
    () => parsePresetTriple(settings?.bed_temp_presets, BED_TEMP_DEFAULTS, 0, 140),
    [settings?.bed_temp_presets],
  );
  const effectiveChamberTempPresets = useMemo(
    () => parsePresetTriple(settings?.chamber_temp_presets, CHAMBER_TEMP_DEFAULTS, 0, MAX_CHAMBER_TEMP_C),
    [settings?.chamber_temp_presets],
  );
  const effectiveFanSpeedPresets = useMemo(
    () => parsePresetTriple(settings?.fan_speed_presets, FAN_SPEED_DEFAULTS, 0, 100),
    [settings?.fan_speed_presets],
  );

  // Compute drying presets: user-configured (from settings) merged over built-in defaults
  const effectiveDryingPresets = useMemo(() => {
    if (settings?.drying_presets) {
      try {
        const userPresets = JSON.parse(settings.drying_presets);
        if (typeof userPresets === 'object' && userPresets !== null && Object.keys(userPresets).length > 0) {
          return { ...DRYING_PRESETS, ...userPresets };
        }
      } catch { /* ignore parse errors, use defaults */ }
    }
    return DRYING_PRESETS;
  }, [settings?.drying_presets]);

  // The local choice wins over the stored one: someone without settings:update
  // cannot write their pick back, and a preference that silently reverted on
  // the next render would be worse than none at all.
  // A home-screen web app has no second window to open: it would take over
  // the app with no way back (#3419), so its cameras always open as overlays.
  const cameraViewMode: CameraViewMode = isStandaloneWebApp()
    ? 'embedded'
    : chosenCameraViewMode ?? (settings?.camera_view_mode === 'embedded' ? 'embedded' : 'window');

  const selectCameraViewMode = useCallback((mode: CameraViewMode) => {
    storeCameraViewMode(mode);
    setChosenCameraViewMode(mode);
    // Best effort, and only a default for other browsers -- the choice is
    // already in effect here. Users below settings:update simply keep theirs
    // locally, which is why the failure is logged rather than surfaced.
    if (hasPermission('settings:update')) {
      api.updateSettings({ camera_view_mode: mode })
        .then(() => queryClient.invalidateQueries({ queryKey: ['ui-preferences'] }))
        .catch((err) => console.warn('Could not save camera view mode as the default:', err));
    }
  }, [hasPermission, queryClient]);

  // Fetch all smart plugs to know which printers have them
  const { data: smartPlugs } = useQuery({
    queryKey: ['smart-plugs'],
    queryFn: api.getSmartPlugs,
  });

  // Fetch maintenance overview for all printers to show badges
  const { data: maintenanceOverview } = useQuery({
    queryKey: ['maintenanceOverview'],
    queryFn: api.getMaintenanceOverview,
    staleTime: 60 * 1000, // 1 minute
  });

  // Live AI failure detection state for the card badges (#1546). Matches the
  // 10s refetch of the Failure Detection settings panel.
  const { data: obicoPrinterStatus } = useQuery({
    queryKey: ['obico-printer-status'],
    queryFn: api.getObicoPrinterStatus,
    refetchInterval: 10000,
  });
  const { data: octoEverywherePrinterStatus } = useQuery({
    queryKey: ['octoeverywhere-printer-status'],
    queryFn: api.getOctoEverywherePrinterStatus,
    // Discover whether detection is enabled once, then poll only while active.
    // Settings changes invalidate this query; stale data also refreshes on mount/focus.
    refetchInterval: (query) => query.state.data?.enabled ? 10000 : false,
  });
  const aiPrinterStatus = octoEverywherePrinterStatus?.enabled ? octoEverywherePrinterStatus : obicoPrinterStatus;
  // Badge visibility: detection enabled AND this printer in the monitored set
  // (monitored_printers null = all). Live per-print state is passed separately.
  const isAiMonitored = useCallback(
    (printerId: number) =>
      aiPrinterStatus?.enabled === true &&
      (aiPrinterStatus.monitored_printers === null || aiPrinterStatus.monitored_printers.includes(printerId)),
    [aiPrinterStatus],
  );

  // Fetch Spoolman status to enable link spool feature
  const { data: spoolmanStatus } = useQuery({
    queryKey: ['spoolman-status'],
    queryFn: api.getSpoolmanStatus,
    staleTime: 60 * 1000, // 1 minute
  });
  const spoolmanEnabled = spoolmanStatus?.enabled && spoolmanStatus?.connected;


  // Fetch linked spools map (tag -> spool_id) to know which spools are already in Spoolman
  const { data: linkedSpoolsData } = useQuery({
    queryKey: ['linked-spools'],
    queryFn: api.getLinkedSpools,
    enabled: !!spoolmanEnabled,
    staleTime: 30 * 1000, // 30 seconds
  });
  const linkedSpools = linkedSpoolsData?.linked;

  // Fetch spool assignments for inventory feature
  const { data: inventorySettings } = useUiSettings();
  const { data: spoolAssignments, isSuccess: assignmentsReady } = useQuery({
    queryKey: ['spool-assignments'],
    queryFn: () => api.getAssignments(),
    enabled: hasPermission('inventory:view_assignments'),
    staleTime: 30 * 1000,
  });

  const rfidActionsReady = inventorySettings?.spoolman_enabled === false && !spoolmanStatus?.enabled &&
    assignmentsReady && hasPermission('inventory:view_assignments') && hasPermission('inventory:read') &&
    hasPermission('inventory:update');

  const unassignMutation = useMutation({
    mutationFn: ({ printerId, amsId, trayId }: { printerId: number; amsId: number; trayId: number }) =>
      api.unassignSpool(printerId, amsId, trayId),
    onSuccess: (_data, { printerId }) => {
      // The drying plan counts an assigned spool on a blank slot, and its key
      // only follows the printer's tray data, so it needs its own refresh.
      queryClient.invalidateQueries({ queryKey: ['drying-plan', printerId] });
      // Returned, so it stays pending until the slot no longer shows the spool.
      return queryClient.invalidateQueries({ queryKey: ['spool-assignments'] });
    },
    // Called fire-and-forget from the card: without this a failure is silent
    // and the spool simply stays assigned.
    onError: (error: Error) => showToast(error.message || t('spoolman.unlinkFailed'), 'error'),
  });

  const { data: spoolmanSpools, isLoading: spoolmanSpoolsLoading } = useQuery({
    queryKey: ['spoolman-inventory-spools'],
    queryFn: () => api.getSpoolmanInventorySpools(false),
    enabled: !!spoolmanEnabled,
    staleTime: 30 * 1000,
  });

  const { data: spoolmanSlotAssignments, isLoading: spoolmanAssignmentsLoading } = useQuery({
    queryKey: ['spoolman-slot-assignments'],
    queryFn: () => api.getSpoolmanSlotAssignments(),
    enabled: !!spoolmanEnabled,
    staleTime: 30 * 1000,
  });

  const unassignSpoolmanMutation = useMutation({
    mutationFn: (spoolmanSpoolId: number) => api.unassignSpoolmanSlot(spoolmanSpoolId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['spoolman-inventory-spools'] });
      // Only the spool id is known here, so refresh every printer's drying plan.
      queryClient.invalidateQueries({ queryKey: ['drying-plan'] });
      // Returned, so it stays pending until the slot no longer shows the spool.
      return queryClient.invalidateQueries({ queryKey: ['spoolman-slot-assignments'] });
    },
    onError: (error: Error) => showToast(error.message || t('spoolman.unlinkFailed'), 'error'),
  });

  // Helper to find assignment for a specific slot. Built-in rows only count in
  // built-in mode: kept through a switch to Spoolman (#2812), they would
  // otherwise supply a slot's fill level there (#3430). Off whenever Spoolman
  // is enabled, connected or not.
  const getAssignment = (printerId: number, amsId: number | string, trayId: number | string): SpoolAssignment | undefined => {
    if (spoolmanStatus?.enabled) return undefined;
    return spoolAssignments?.find(
      (a) => a.printer_id === printerId && a.ams_id === Number(amsId) && a.tray_id === Number(trayId)
    );
  };

  // Create a map of printer_id -> maintenance info for quick lookup
  const maintenanceByPrinter = maintenanceOverview?.reduce(
    (acc, overview) => {
      acc[overview.printer_id] = {
        due_count: overview.due_count,
        warning_count: overview.warning_count,
        total_print_hours: overview.total_print_hours,
      };
      return acc;
    },
    {} as Record<number, PrinterMaintenanceInfo>
  ) || {};

  // Create a map of printer_id -> smart plug
  const smartPlugByPrinter = smartPlugs?.reduce(
    (acc, plug) => {
      if (plug.printer_id) {
        acc[plug.printer_id] = plug;
      }
      return acc;
    },
    {} as Record<number, typeof smartPlugs[0]>
  ) || {};

  const addMutation = useMutation({
    mutationFn: api.createPrinter,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: ['maintenanceOverview'] });
      setShowAddModal(false);
    },
    onError: (error: Error) => {
      // Localized message when the backend returns a stable error code;
      // the raw message is an English fallback for non-UI clients.
      if (error instanceof ApiError && error.code === 'printer_connection_failed') {
        showToast(t('printers.toast.connectionFailedNotAdded'), 'error');
        return;
      }
      showToast(error.message || t('printers.toast.failedToAdd'), 'error');
    },
  });

  const powerOnMutation = useMutation({
    mutationFn: (plugId: number) => api.controlSmartPlug(plugId, 'on'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['smart-plugs'] });
      setPoweringOn(null);
    },
    onError: () => {
      setPoweringOn(null);
    },
  });

  // Bulk selection state
  const [selectedPrinterIds, setSelectedPrinterIds] = useState<Set<number>>(new Set());
  const [isSelectionMode, setIsSelectionMode] = useState(false);
  const [bulkConfirmAction, setBulkConfirmAction] = useState<'stop' | 'pause' | 'clearPlate' | null>(null);
  const [bulkActionPending, setBulkActionPending] = useState(false);
  const selectionMode = isSelectionMode || selectedPrinterIds.size > 0;

  const toggleSelect = useCallback((id: number) => {
    setSelectedPrinterIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const clearSelection = useCallback(() => {
    setSelectedPrinterIds(new Set());
    setIsSelectionMode(false);
  }, []);

  // Escape key exits selection mode
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && selectionMode) {
        clearSelection();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [selectionMode, clearSelection]);

  const executeBulkAction = useCallback(async (action: 'stop' | 'pause' | 'resume' | 'clearPlate' | 'clearHMS') => {
    setBulkActionPending(true);
    const ids = Array.from(selectedPrinterIds);

    // Filter to only applicable printers based on cached state
    const applicableIds = ids.filter(id => {
      const status = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', id]);
      // clearPlate is checked before the connection filter: it only releases a
      // Bambuddy-side gate, so it applies to a printer Auto Power Off has shut
      // down — every other action here needs to reach the machine (#2864).
      if (action === 'clearPlate') return !!(status as { awaiting_plate_clear?: boolean } | undefined)?.awaiting_plate_clear;
      if (!status?.connected) return false;
      switch (action) {
        case 'stop': return status.state === 'RUNNING' || status.state === 'PAUSE';
        case 'pause': return status.state === 'RUNNING';
        case 'resume': return status.state === 'PAUSE';
        case 'clearHMS': return status.hms_errors && filterKnownHMSErrors(status.hms_errors).length > 0;
        default: return false;
      }
    });

    if (applicableIds.length === 0) {
      showToast(t('printers.bulk.noneApplicable'), 'error');
      setBulkActionPending(false);
      setBulkConfirmAction(null);
      return;
    }

    const apiCall = {
      stop: api.stopPrint,
      pause: api.pausePrint,
      resume: api.resumePrint,
      clearPlate: api.clearPlate,
      clearHMS: api.clearHMSErrors,
    }[action];

    const results = await Promise.allSettled(
      applicableIds.map(id => apiCall(id))
    );

    const succeeded = results.filter(r => r.status === 'fulfilled').length;
    const failed = results.filter(r => r.status === 'rejected').length;

    if (failed === 0) {
      showToast(t('printers.bulk.success', { action: t(`printers.bulk.actions.${action}`), count: succeeded }));
    } else {
      showToast(t('printers.bulk.partial', { succeeded, failed }), 'error');
    }

    // Invalidate status queries for affected printers
    applicableIds.forEach(id => {
      queryClient.invalidateQueries({ queryKey: ['printerStatus', id] });
    });

    setBulkActionPending(false);
    setBulkConfirmAction(null);
  }, [selectedPrinterIds, queryClient, showToast, t]);

  const handleBulkAction = useCallback((action: 'stop' | 'pause' | 'resume' | 'clearPlate' | 'clearHMS') => {
    // Actions that need confirmation
    if (action === 'stop' || action === 'pause' || action === 'clearPlate') {
      setBulkConfirmAction(action);
    } else {
      executeBulkAction(action);
    }
  }, [executeBulkAction]);

  const toggleHideDisconnected = () => {
    const newValue = !hideDisconnected;
    setHideDisconnected(newValue);
    localStorage.setItem('hideDisconnectedPrinters', String(newValue));
  };

  const handleSortChange = (newSort: SortOption) => {
    setSortBy(newSort);
    localStorage.setItem('printerSortBy', newSort);
  };

  const handleStatusFilterChange = (value: string) => {
    setStatusFilter(value);
    localStorage.setItem('printerStatusFilter', value);
  };

  const handleLocationFilterChange = (value: string) => {
    setLocationFilter(value);
    localStorage.setItem('printerLocationFilter', value);
  };

  const toggleSortDirection = () => {
    const newAsc = !sortAsc;
    setSortAsc(newAsc);
    localStorage.setItem('printerSortAsc', String(newAsc));
  };

  // Grid classes based on card size (1=small, 2=medium, 3=large, 4=xl)
  const getGridClasses = () => {
    switch (cardSize) {
      case 1: return 'grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5'; // S: many small cards
      case 2: return 'grid-cols-1 md:grid-cols-2 xl:grid-cols-3'; // M: medium cards
      case 3: return 'grid-cols-1 lg:grid-cols-2'; // L: large cards, 2 columns max
      case 4: return 'grid-cols-1'; // XL: single column, full width
      default: return 'grid-cols-1 md:grid-cols-2 xl:grid-cols-3';
    }
  };

  const cardSizeLabels = ['S', 'M', 'L', 'XL'];

  // Increment version counter whenever a printer status cache entry is updated so
  // filteredPrinters re-computes reactively on WebSocket-driven status changes.
  useEffect(() => {
    const unsubscribe = queryClient.getQueryCache().subscribe((event) => {
      if (
        event.type === 'updated' &&
        Array.isArray(event.query.queryKey) &&
        event.query.queryKey[0] === 'printerStatus'
      ) {
        setStatusCacheVersion(v => v + 1);
      }
    });
    return unsubscribe;
  }, [queryClient]);

  // Filter printers by search term, status, and location
  const filteredPrinters = useMemo(() => {
    if (!printers) return [];
    let result = printers;

    // Text search
    if (search.trim()) {
      const q = search.trim().toLowerCase();
      result = result.filter(p =>
        p.name.toLowerCase().includes(q) ||
        (p.model || '').toLowerCase().includes(q) ||
        (p.location || '').toLowerCase().includes(q) ||
        (p.serial_number || '').toLowerCase().includes(q)
      );
    }

    // Location filter
    if (locationFilter !== 'all') {
      result = result.filter(p => (p.location || '') === locationFilter);
    }

    // Status filter
    if (statusFilter !== 'all') {
      result = result.filter(p => {
        const status = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', p.id]);
        if (!status?.connected) return statusFilter === 'offline';
        const hmsErrors = status.hms_errors ? filterKnownHMSErrors(status.hms_errors) : [];
        switch (statusFilter) {
          case 'printing': return status.state === 'RUNNING';
          case 'paused':   return status.state === 'PAUSE';
          case 'finished': return status.state === 'FINISH';
          case 'error':    return status.state === 'FAILED' || hmsErrors.length > 0;
          case 'idle':     return status.state !== 'RUNNING' && status.state !== 'PAUSE' && status.state !== 'FINISH' && status.state !== 'FAILED' && hmsErrors.length === 0;
          case 'offline':  return false; // Connected printers are never offline
          default:         return true;
        }
      });
    }

    return result;
  // eslint-disable-next-line react-hooks/exhaustive-deps -- statusCacheVersion is intentional: it forces recompute when WebSocket updates printer status cache
  }, [printers, search, statusFilter, locationFilter, queryClient, statusCacheVersion]);

  // Derive unique locations for the location filter dropdown
  const availableLocations = useMemo(() => {
    if (!printers) return [];
    return [...new Set(printers.map(p => p.location || '').filter(Boolean))].sort();
  }, [printers]);

  // A saved location can outlive what it matched -- renamed, cleared, or the
  // only printer that had it deleted. The dropdown is rendered only while some
  // printer has a location, so a stale one would hide every printer *and* the
  // control to undo it, leaving an empty page and no way back (#2833).
  // Deliberately waits for `printers`: it is undefined while the query is in
  // flight, and acting on the empty list that produces would throw the saved
  // filter away every time the page loads.
  useEffect(() => {
    if (!printers || locationFilter === 'all' || availableLocations.includes(locationFilter)) return;
    setLocationFilter('all');
    localStorage.setItem('printerLocationFilter', 'all');
  }, [printers, availableLocations, locationFilter]);

  // Sort printers based on selected option
  const sortedPrinters = useMemo(() => {
    const sorted = [...filteredPrinters];

    switch (sortBy) {
      case 'name':
        sorted.sort((a, b) => a.name.localeCompare(b.name));
        break;
      case 'model':
        sorted.sort((a, b) => (a.model || '').localeCompare(b.model || ''));
        break;
      case 'location':
        // Sort by location, with ungrouped printers last
        sorted.sort((a, b) => {
          const locA = a.location || '';
          const locB = b.location || '';
          if (!locA && locB) return 1;
          if (locA && !locB) return -1;
          return locA.localeCompare(locB) || a.name.localeCompare(b.name);
        });
        break;
      case 'status':
        // Sort by status: HMS errors > printing > idle > offline
        sorted.sort((a, b) => {
          const statusA = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', a.id]);
          const statusB = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', b.id]);

          const getPriority = (s: typeof statusA) => {
            if (!s?.connected) return 3; // offline
            const hmsErrors = s.hms_errors ? filterKnownHMSErrors(s.hms_errors) : [];
            if (hmsErrors.length > 0) return 0; // HMS errors - top priority
            if (s.state === 'RUNNING') return 1; // printing
            return 2; // idle
          };

          return getPriority(statusA) - getPriority(statusB);
        });
        break;
      case 'eta':
        sorted.sort((a, b) => {
          const statusA = queryClient.getQueryData<{ connected: boolean; state: string | null; remaining_time: number | null }>(['printerStatus', a.id]);
          const statusB = queryClient.getQueryData<{ connected: boolean; state: string | null; remaining_time: number | null }>(['printerStatus', b.id]);

          const tier = (s: typeof statusA) => {
            if (!s?.connected) return 3; // offline last
            if (s.state === 'RUNNING' && s.remaining_time != null && s.remaining_time > 0) return 0; // printing with ETA
            if (s.state === 'RUNNING') return 1; // printing without ETA
            return 2; // idle
          };

          const ta = tier(statusA);
          const tb = tier(statusB);
          if (ta !== tb) return ta - tb;
          if (ta === 0) {
            const diff = (statusA!.remaining_time ?? 0) - (statusB!.remaining_time ?? 0);
            if (diff !== 0) return diff;
          }
          return a.name.localeCompare(b.name);
        });
        break;
    }

    // Apply ascending/descending
    if (!sortAsc) {
      sorted.reverse();
    }

    return sorted;
  }, [filteredPrinters, sortBy, sortAsc, queryClient]);

  const selectAll = useCallback(() => {
    setSelectedPrinterIds(new Set(sortedPrinters.map(p => p.id)));
    setIsSelectionMode(true);
  }, [sortedPrinters]);

  const selectByState = useCallback((state: PrinterState) => {
    setSelectedPrinterIds(prev => {
      const next = new Set(prev);
      sortedPrinters.forEach(p => {
        const status = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', p.id]);
        if (classifyPrinterStatus(status) === state) next.add(p.id);
      });
      return next;
    });
    setIsSelectionMode(true);
  }, [sortedPrinters, queryClient]);

  const selectByLocation = useCallback((location: string) => {
    setSelectedPrinterIds(prev => {
      const next = new Set(prev);
      sortedPrinters.filter(p => (p.location || '') === location).forEach(p => next.add(p.id));
      return next;
    });
    setIsSelectionMode(true);
  }, [sortedPrinters]);

  const selectByModel = useCallback((model: string) => {
    setSelectedPrinterIds(prev => {
      const next = new Set(prev);
      sortedPrinters.filter(p => (p.model || 'Unknown') === model).forEach(p => next.add(p.id));
      return next;
    });
    setIsSelectionMode(true);
  }, [sortedPrinters]);

  const toggleSectionCollapse = useCallback((key: string) => {
    setCollapsedSections(prev => {
      const next = { ...prev, [key]: !prev[key] };
      try { localStorage.setItem('printerCollapsedSections', JSON.stringify(next)); } catch { /* quota exceeded / private mode */ }
      return next;
    });
  }, []);

  // Group printers when sorted by location, status, or model
  const groupedPrinters = useMemo(() => {
    if (sortBy === 'name' || sortBy === 'eta') return null;

    const groups: Record<string, typeof sortedPrinters> = {};

    if (sortBy === 'location') {
      sortedPrinters.forEach(printer => {
        const location = printer.location || 'Ungrouped';
        if (!groups[location]) groups[location] = [];
        groups[location].push(printer);
      });
    } else if (sortBy === 'model') {
      sortedPrinters.forEach(printer => {
        const model = printer.model || 'Unknown';
        if (!groups[model]) groups[model] = [];
        groups[model].push(printer);
      });
    } else if (sortBy === 'status') {
      sortedPrinters.forEach(printer => {
        const status = queryClient.getQueryData<{ connected: boolean; state: string | null; hms_errors?: HMSError[] }>(['printerStatus', printer.id]);
        const group = classifyPrinterStatus(status);
        if (!groups[group]) groups[group] = [];
        groups[group].push(printer);
      });
    }

    return groups;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- classifyPrinterStatus & filterKnownHMSErrors are stable module-level functions, not reactive deps; statusCacheVersion forces recompute on WebSocket status updates
  }, [sortBy, sortedPrinters, queryClient, statusCacheVersion]);

  const toolbarRef = useRef<HTMLDivElement>(null);
  const expandedToolbarControlsRef = useRef<HTMLDivElement>(null);
  const expandedToolbarWidthRef = useRef(0);
  const [compactToolbar, setCompactToolbar] = useState(false);

  const measureToolbar = useCallback(() => {
    const toolbar = toolbarRef.current;
    if (!toolbar) return;

    const measuredControlsWidth = expandedToolbarControlsRef.current?.offsetWidth;
    if (measuredControlsWidth) {
      expandedToolbarWidthRef.current = measuredControlsWidth;
    }

    const searchMinimumWidth = 220;
    const gapWidth = 8;
    const shouldCompact = expandedToolbarWidthRef.current > 0 && toolbar.clientWidth < expandedToolbarWidthRef.current + searchMinimumWidth + gapWidth;
    setCompactToolbar(prev => (prev === shouldCompact ? prev : shouldCompact));
  }, []);

  const smartPlugCount = Object.keys(smartPlugByPrinter).length;
  useLayoutEffect(() => {
    measureToolbar();

    const toolbar = toolbarRef.current;
    if (!toolbar) return;

    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measureToolbar);
      return () => window.removeEventListener('resize', measureToolbar);
    }

    const resizeObserver = new ResizeObserver(() => measureToolbar());
    resizeObserver.observe(toolbar);
    window.addEventListener('resize', measureToolbar);

    return () => {
      resizeObserver.disconnect();
      window.removeEventListener('resize', measureToolbar);
    };
  }, [
    measureToolbar,
    printers?.length,
    availableLocations.length,
    hideDisconnected,
    smartPlugCount,
  ]);

  const renderFilterControls = (inMenu = false) => (
    <>
      {/* Status filter */}
      {printers && printers.length > 0 && (
        <ToolbarDropdown
          value={statusFilter}
          onChange={handleStatusFilterChange}
          fullWidth={inMenu}
          options={STATUS_FILTER_OPTIONS.map(option => ({ value: option.value, label: t(option.labelKey) }))}
        />
      )}

      {/* Location filter — only shown when at least one printer has a location */}
      {printers && printers.length > 0 && availableLocations.length > 0 && (
        <ToolbarDropdown
          value={locationFilter}
          onChange={handleLocationFilterChange}
          fullWidth={inMenu}
          options={[
            { value: 'all', label: t('printers.filter.allLocations') },
            ...availableLocations.map(loc => ({ value: loc, label: loc })),
          ]}
        />
      )}

      <button
        type="button"
        onClick={toggleHideDisconnected}
        aria-pressed={hideDisconnected}
        className={`h-8 px-2 rounded-lg border text-sm font-medium transition-colors ${inMenu ? 'w-full' : ''} ${
          hideDisconnected
            ? 'bg-bambu-green border-bambu-green text-white'
            : 'bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary'
        }`}
      >
        {t('printers.hideOffline')}
      </button>
    </>
  );

  const renderViewControls = (inMenu = false) => (
    <>
      {/* Sort dropdown */}
      <div className={`flex items-center gap-1 ${inMenu ? 'w-full' : ''}`}>
        <ToolbarDropdown<SortOption>
          value={sortBy}
          onChange={handleSortChange}
          fullWidth={inMenu}
          options={[
            { value: 'name', label: t('printers.sort.name') },
            { value: 'status', label: t('printers.sort.status') },
            { value: 'model', label: t('printers.sort.model') },
            { value: 'location', label: t('printers.sort.location') },
            { value: 'eta', label: t('printers.sort.eta') },
          ]}
        />
        <button
          onClick={toggleSortDirection}
          className="h-8 shrink-0 px-2 rounded-lg border bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary transition-colors flex items-center justify-center"
          title={sortAsc ? t('printers.sort.descending') : t('printers.sort.ascending')}
        >
          {sortAsc ? (
            <ArrowUp className="w-4 h-4 text-white" />
          ) : (
            <ArrowDown className="w-4 h-4 text-white" />
          )}
        </button>
        <RouterLink
          to="/printer-locations"
          className="h-8 shrink-0 px-2 rounded-lg border bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary transition-colors flex items-center justify-center"
          title={t('printers.locations.title')}
          aria-label={t('printers.locations.title')}
        >
          <Box className="w-4 h-4 text-bambu-green" />
        </RouterLink>
      </div>

      {/* Page view toggle: Cards / Cam Wall */}
      <div className={`flex h-8 items-center bg-bambu-dark rounded-lg border border-bambu-dark-tertiary ${inMenu ? 'w-full' : ''}`}>
        <button
          type="button"
          onClick={() => {
            setPageView('cards');
            localStorage.setItem('printerPageView', 'cards');
          }}
          className={`flex h-full items-center gap-1 rounded-l-lg px-2 text-xs font-medium transition-colors ${inMenu ? 'flex-1 justify-center' : ''} ${
            pageView === 'cards' ? 'bg-bambu-green text-white' : 'text-white hover:bg-bambu-dark-tertiary'
          }`}
          title={t('printers.pageView.cards')}
          aria-pressed={pageView === 'cards'}
        >
          <LayoutGrid className="w-3.5 h-3.5" />
          {inMenu && <span>{t('printers.pageView.cards')}</span>}
        </button>
        <button
          type="button"
          onClick={() => {
            setPageView('camwall');
            localStorage.setItem('printerPageView', 'camwall');
          }}
          className={`flex h-full items-center gap-1 rounded-r-lg px-2 text-xs font-medium transition-colors ${inMenu ? 'flex-1 justify-center' : ''} ${
            pageView === 'camwall' ? 'bg-bambu-green text-white' : 'text-white hover:bg-bambu-dark-tertiary'
          }`}
          title={t('printers.pageView.camWall')}
          aria-pressed={pageView === 'camwall'}
          disabled={!hasPermission('camera:view')}
        >
          <MonitorPlay className="w-3.5 h-3.5" />
          {inMenu && <span>{t('printers.pageView.camWall')}</span>}
        </button>
      </div>

      {/* Cam Wall on its own URL (#2531) — the linkable/bookmarkable form of the
          view, and the page a kiosk token points at. Only offered once the wall
          is the active view, so it doesn't compete with the toggle above. */}
      {pageView === 'camwall' && hasPermission('camera:view') && (
        <RouterLink
          to="/camwall"
          className={`flex h-8 items-center gap-1 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 text-xs font-medium text-white transition-colors hover:bg-bambu-dark-tertiary ${inMenu ? 'w-full justify-center' : ''}`}
          title={t('printers.pageView.openCamWallPage')}
        >
          <ExternalLink className="w-3.5 h-3.5" />
          {inMenu && <span>{t('printers.pageView.openCamWallPage')}</span>}
        </RouterLink>
      )}

      {/* Card size selector */}
      <div className={`flex h-8 items-center bg-bambu-dark rounded-lg border border-bambu-dark-tertiary ${inMenu ? 'w-full' : ''}`}>
        {cardSizeLabels.map((label, index) => {
          const size = index + 1;
          const isSelected = (pageView === 'camwall' ? camWallTileSize : cardSize) === size;
          return (
            <button
              key={label}
              onClick={() => {
                if (pageView === 'camwall') {
                  setCamWallTileSize(size);
                  localStorage.setItem('camWallTileSize', String(size));
                  return;
                }
                setCompactDrilldownPrinterId(null);
                setCardSize(size);
                localStorage.setItem('printerCardSize', String(size));
              }}
              className={`h-full px-2 text-xs font-medium transition-colors ${inMenu ? 'flex-1' : ''} ${
                index === 0 ? 'rounded-l-lg' : ''
              } ${
                index === cardSizeLabels.length - 1 ? 'rounded-r-lg' : ''
              } ${
                isSelected
                  ? 'bg-bambu-green text-white'
                  : 'text-white hover:bg-bambu-dark-tertiary'
              }`}
              title={t(`printers.${pageView === 'camwall' ? 'camWall.tileSize' : 'cardSize'}.${['small', 'medium', 'large', 'extraLarge'][index]}`)}
            >
              {label}
            </button>
          );
        })}
      </div>
    </>
  );

  const renderActionControls = (inMenu = false) => (
    <>
      {/* Bulk select toggle */}
      <button
        onClick={() => {
          if (selectionMode) clearSelection();
          else setIsSelectionMode(true);
        }}
        className={`h-8 px-2 rounded-lg border transition-colors ${inMenu ? 'w-full justify-center gap-1.5 text-sm font-medium flex items-center' : ''} ${
          selectionMode
            ? 'bg-bambu-green border-bambu-green text-white'
            : 'bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary'
        }`}
        title={t('printers.bulk.select')}
        disabled={!hasPermission('printers:control')}
      >
        <CheckSquare className="w-4 h-4" />
        {inMenu && <span>{t('printers.bulk.select')}</span>}
      </button>

      {/* Power dropdown for offline printers with smart plugs */}
      {hideDisconnected && Object.keys(smartPlugByPrinter).length > 0 && (
        <div className={`relative ${inMenu ? 'w-full' : ''}`}>
          <button
            onClick={() => setShowPowerDropdown(!showPowerDropdown)}
            // Every entry switches a plug on, which the server refuses without
            // smart_plugs:control (#3855).
            disabled={!hasPermission('smart_plugs:control')}
            title={hasPermission('smart_plugs:control') ? undefined : t('printers.permission.noSmartPlugControl')}
            className={`h-8 flex items-center gap-1.5 px-2 text-sm rounded-lg border transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
              inMenu
                ? 'w-full justify-between bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary hover:text-white'
                : 'bg-bambu-dark border-bambu-dark-tertiary text-white hover:bg-bambu-dark-tertiary'
            }`}
          >
            <span className="flex items-center gap-1.5">
              <Power className="w-4 h-4" />
              {t('printers.powerOn')}
            </span>
            <ChevronDown className={`w-3 h-3 transition-transform ${showPowerDropdown ? 'rotate-180' : ''}`} />
          </button>
          {showPowerDropdown && (
            <>
              {/* Backdrop to close dropdown */}
              <div
                className="fixed inset-0 z-10"
                onClick={() => setShowPowerDropdown(false)}
              />
              <div className="absolute right-0 mt-2 w-56 bg-white dark:bg-bambu-dark-secondary border border-gray-200 dark:border-bambu-dark-tertiary rounded-lg shadow-lg z-20 py-1">
                <div className="px-3 py-2 text-xs text-gray-500 dark:text-bambu-gray border-b border-gray-200 dark:border-bambu-dark-tertiary">
                  {t('printers.offlinePrintersWithPlugs')}
                </div>
                {printers?.filter(p => smartPlugByPrinter[p.id]).map(printer => (
                  <PowerDropdownItem
                    key={printer.id}
                    printer={printer}
                    plug={smartPlugByPrinter[printer.id]}
                    onPowerOn={(plugId) => {
                      setPoweringOn(plugId);
                      powerOnMutation.mutate(plugId);
                    }}
                    isPowering={poweringOn === smartPlugByPrinter[printer.id]?.id}
                  />
                ))}
                {printers?.filter(p => smartPlugByPrinter[p.id]).length === 0 && (
                  <div className="px-3 py-2 text-sm text-bambu-gray">
                    {t('printers.noPrintersWithSmartPlugs')}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      )}
      <Button
        onClick={() => setShowAddModal(true)}
        disabled={!hasPermission('printers:create')}
        title={!hasPermission('printers:create') ? t('printers.permission.noAdd') : undefined}
        className={`!h-8 !min-h-8 px-2 py-0 ${inMenu ? 'w-full' : ''}`}
      >
        <Plus className="w-4 h-4" />
        {t('printers.addPrinter')}
      </Button>
    </>
  );

  return (
    <div className="p-4 md:p-8">
      <div className="space-y-3 mb-6">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-3">
            <PrinterIcon className="w-7 h-7 text-bambu-green" />
            {t('printers.title')}
          </h1>
          <StatusSummaryBar printers={printers} />
        </div>
        <div ref={toolbarRef} className="relative flex items-center gap-2">
          {/* Only show search bar when printers exist */}
          {printers && printers.length > 0 && (
            <div className="relative min-w-0 flex-1">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-bambu-gray/50" />
              <input
                type="search"
                name="printer-search"
                autoComplete="off"
                data-1p-ignore
                data-lpignore="true"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t('printers.search')}
                aria-label={t('printers.search')}
                className="w-full h-8 pl-9 pr-8 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
              />
              {search && (
                <button
                  type="button"
                  aria-label={t('common.clear')}
                  onClick={() => setSearch('')}
                  className="absolute right-3 top-1/2 -translate-y-1/2 text-bambu-gray hover:text-white"
                >
                  <X className="w-4 h-4" />
                </button>
              )}
            </div>
          )}
          <div
            ref={expandedToolbarControlsRef}
            aria-hidden={compactToolbar}
            inert={compactToolbar}
            className={`${compactToolbar ? 'absolute -left-[9999px] top-0 flex w-max pointer-events-none opacity-0' : 'flex'} ml-auto items-center justify-end gap-2 flex-nowrap [&>*]:shrink-0`}
          >
            <div className="h-6 w-px bg-bambu-dark-tertiary" />
            <div className="flex items-center gap-2">{renderFilterControls()}</div>
            <div className="h-6 w-px bg-bambu-dark-tertiary" />
            <div className="flex items-center gap-2">{renderViewControls()}</div>
            <div className="h-6 w-px bg-bambu-dark-tertiary" />
            <div className="flex items-center gap-2">{renderActionControls()}</div>
          </div>

          {compactToolbar && (
            <div className="ml-auto flex items-center justify-end gap-1">
              <ToolbarMenu label={t('printers.toolbar.filters', 'Filters')} icon={<Filter className="w-4 h-4" />}>
                <div className="flex w-48 flex-col gap-2">{renderFilterControls(true)}</div>
              </ToolbarMenu>
              <ToolbarMenu label={t('printers.toolbar.view', 'View')} icon={<SlidersHorizontal className="w-4 h-4" />}>
                <div className="flex w-48 flex-col gap-2">{renderViewControls(true)}</div>
              </ToolbarMenu>
              <ToolbarMenu label={t('printers.toolbar.actions', 'Actions')} icon={<MoreHorizontal className="w-4 h-4" />}>
                <div className="flex w-48 flex-col gap-2">{renderActionControls(true)}</div>
              </ToolbarMenu>
            </div>
          )}
        </div>
      </div>

      {isLoading ? (
        <div className="text-center py-12 text-bambu-gray">{t('common.loading')}</div>
      ) : printers?.length === 0 ? (
        <Card>
          <CardContent className="text-center py-12">
            <p className="text-bambu-gray mb-4">{t('printers.noPrintersConfigured')}</p>
            <Button
              onClick={() => setShowAddModal(true)}
              disabled={!hasPermission('printers:create')}
              title={!hasPermission('printers:create') ? t('printers.permission.noAdd') : undefined}
            >
              <Plus className="w-4 h-4" />
              {t('printers.addPrinter')}
            </Button>
          </CardContent>
        </Card>
      ) : sortedPrinters.length === 0 && (search.trim() || statusFilter !== 'all' || locationFilter !== 'all') ? (
        <Card>
          <CardContent className="text-center py-12">
            <p className="text-bambu-gray">{t('printers.noSearchResults')}</p>
          </CardContent>
        </Card>
      ) : pageView === 'camwall' ? (
        <CameraWall
          printers={sortedPrinters}
          maxLive={camWallMaxLive}
          snapshotIntervalSec={camWallSnapshotSec}
          tileSize={camWallTileSize}
          onTileClick={(id, name) => {
            // A wall tile has no room for a split button, so it follows the
            // mode the card buttons last chose.
            if (cameraViewMode === 'embedded') {
              openEmbeddedCamera(id, name, 'printers');
            } else {
              openCameraWindow(id);
            }
          }}
          statusMode={camWallStatusMode}
          showControls
          controlsMode={camWallControlsMode}
          onChangeControlsMode={(next) => {
            setCamWallControlsMode(next);
            saveCamWallControlsMode(next);
          }}
          timeFormat={settings?.time_format || 'system'}
          onChangeMaxLive={(next) => {
            setCamWallMaxLive(next);
            localStorage.setItem('camWallMaxLive', String(next));
          }}
          onChangeSnapshotIntervalSec={(next) => {
            setCamWallSnapshotSec(next);
            localStorage.setItem('camWallSnapshotSec', String(next));
          }}
          onChangeStatusMode={(next) => {
            setCamWallStatusMode(next);
            localStorage.setItem('camWallStatusMode', next);
          }}
        />
      ) : groupedPrinters ? (
        /* Grouped view (location, status, or model) */
        <div className="space-y-6">
          {(() => {
            const keys = sortBy === 'status'
              ? STATUS_GROUP_ORDER.filter(k => groupedPrinters[k]?.length > 0)
              : Object.keys(groupedPrinters);
            // For status grouping, asc/desc flips the fixed priority order
            // (asc = error→offline, desc = offline→error). This matches the
            // sort-toggle behaviour for other groupings.
            return (sortAsc ? keys : [...keys].reverse());
          })().map((groupKey) => {
            const groupPrinters = groupedPrinters[groupKey];
            const collapseKey = `${sortBy}:${groupKey}`;
            const isOpen = !collapsedSections[collapseKey];

            const dot = sortBy === 'status'
              ? STATUS_GROUP_META[groupKey]?.dot || 'bg-bambu-green'
              : 'bg-bambu-green';
            const label = sortBy === 'status'
              ? t(STATUS_GROUP_META[groupKey]?.labelKey || groupKey)
              : sortBy === 'location' && groupKey === 'Ungrouped'
                ? t('printers.ungrouped')
                : sortBy === 'model' && groupKey === 'Unknown'
                  ? t('printers.status.unknown')
                  : groupKey;

            return (
              <Collapsible
                key={groupKey}
                open={isOpen}
                onToggle={() => toggleSectionCollapse(collapseKey)}
                summaryClassName="py-1"
                summary={
                  <h2 className="text-lg font-semibold text-white flex items-center gap-2">
                    <span className={`w-2 h-2 rounded-full ${dot}`} />
                    {label}
                    <span className="text-sm font-normal text-bambu-gray">({groupPrinters.length})</span>
                    {selectionMode && (
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          if (sortBy === 'location') selectByLocation(groupKey === 'Ungrouped' ? '' : groupKey);
                          else if (sortBy === 'status') selectByState(groupKey as PrinterState);
                          else if (sortBy === 'model') selectByModel(groupKey);
                        }}
                        className="text-xs text-bambu-green hover:text-bambu-green-light transition-colors ml-1"
                      >
                        {t('printers.bulk.selectAll')}
                      </button>
                    )}
                  </h2>
                }
              >
                <div className={`grid gap-4 ${cardSize >= 3 ? 'gap-6' : ''} ${getGridClasses()}`}>
                  {groupPrinters.map((printer) => (
                    <PrinterCard
                      key={printer.id}
                      printer={printer}
                      hideIfDisconnected={hideDisconnected}
                      maintenanceInfo={maintenanceByPrinter[printer.id]}
                      viewMode={viewMode}
                      cardSize={cardSize}
                      amsThresholds={settings ? {
                        humidityGood: Number(settings.ams_humidity_good) || 40,
                        humidityFair: Number(settings.ams_humidity_fair) || 60,
                        tempGood: Number(settings.ams_temp_good) || 28,
                        tempFair: Number(settings.ams_temp_fair) || 35,
                      } : undefined}
                      spoolmanEnabled={spoolmanEnabled}
                      spoolmanModeOn={!!spoolmanStatus?.enabled}
                      rfidActionsReady={rfidActionsReady}
                      linkedSpools={linkedSpools}
                      spoolmanUrl={spoolmanStatus?.url}
                      onGetAssignment={getAssignment}
                      onUnassignSpool={(pid, aid, tid) => unassignMutation.mutate({ printerId: pid, amsId: aid, trayId: tid })}
                      unassigningSpool={unassignMutation.isPending || unassignSpoolmanMutation.isPending}
                      spoolmanSpools={spoolmanSpools}
                      spoolmanSlotAssignments={spoolmanSlotAssignments}
                      spoolmanLoading={spoolmanSpoolsLoading || spoolmanAssignmentsLoading}
                      onUnassignSpoolmanSpool={(id) => unassignSpoolmanMutation.mutate(id)}
                      timeFormat={settings?.time_format || 'system'}
                      cameraViewMode={cameraViewMode}
                      onOpenEmbeddedCamera={openCardCamera}
                      onSelectCameraViewMode={selectCameraViewMode}
                      checkPrinterFirmware={firmwareChecksOn}
                      dryingPresets={effectiveDryingPresets}
                      nozzleTempPresets={effectiveNozzleTempPresets}
                      bedTempPresets={effectiveBedTempPresets}
                      chamberTempPresets={effectiveChamberTempPresets}
                      fanSpeedPresets={effectiveFanSpeedPresets}
                      requirePlateClear={printer.require_plate_clear ?? settings?.require_plate_clear === true}
                      selectionMode={selectionMode}
                      isSelected={selectedPrinterIds.has(printer.id)}
                      onToggleSelect={toggleSelect}
                      onOpenCompactCard={openCompactCard}
                      aiDetectionEnabled={isAiMonitored(printer.id)}
                      aiDetection={aiPrinterStatus?.enabled ? aiPrinterStatus.per_printer[String(printer.id)] : undefined}
                      aiLastError={aiPrinterStatus?.last_error ?? null}
                      aiLastErrorCode={octoEverywherePrinterStatus?.enabled ? octoEverywherePrinterStatus.last_error_code : null}
                    />
                  ))}
                </div>
              </Collapsible>
            );
          })}
        </div>
      ) : (
        /* Regular grid view */
        <div className={`grid gap-4 ${cardSize >= 3 ? 'gap-6' : ''} ${getGridClasses()}`}>
          {sortedPrinters.map((printer) => (
            <PrinterCard
              key={printer.id}
              printer={printer}
              hideIfDisconnected={hideDisconnected}
              maintenanceInfo={maintenanceByPrinter[printer.id]}
              viewMode={viewMode}
              cardSize={cardSize}
              spoolmanEnabled={spoolmanEnabled}
              spoolmanModeOn={!!spoolmanStatus?.enabled}
              rfidActionsReady={rfidActionsReady}
              linkedSpools={linkedSpools}
              spoolmanUrl={spoolmanStatus?.url}
              onGetAssignment={getAssignment}
              onUnassignSpool={(pid, aid, tid) => unassignMutation.mutate({ printerId: pid, amsId: aid, trayId: tid })}
              unassigningSpool={unassignMutation.isPending || unassignSpoolmanMutation.isPending}
              spoolmanSpools={spoolmanSpools}
              spoolmanSlotAssignments={spoolmanSlotAssignments}
              spoolmanLoading={spoolmanSpoolsLoading || spoolmanAssignmentsLoading}
              onUnassignSpoolmanSpool={(id) => unassignSpoolmanMutation.mutate(id)}
              amsThresholds={settings ? {
                humidityGood: Number(settings.ams_humidity_good) || 40,
                humidityFair: Number(settings.ams_humidity_fair) || 60,
                tempGood: Number(settings.ams_temp_good) || 28,
                tempFair: Number(settings.ams_temp_fair) || 35,
              } : undefined}
              timeFormat={settings?.time_format || 'system'}
              cameraViewMode={cameraViewMode}
              onOpenEmbeddedCamera={openCardCamera}
              onSelectCameraViewMode={selectCameraViewMode}
              checkPrinterFirmware={firmwareChecksOn}
              dryingPresets={effectiveDryingPresets}
              nozzleTempPresets={effectiveNozzleTempPresets}
              bedTempPresets={effectiveBedTempPresets}
              chamberTempPresets={effectiveChamberTempPresets}
              fanSpeedPresets={effectiveFanSpeedPresets}
              requirePlateClear={printer.require_plate_clear ?? settings?.require_plate_clear === true}
              selectionMode={selectionMode}
              isSelected={selectedPrinterIds.has(printer.id)}
              onToggleSelect={toggleSelect}
              onOpenCompactCard={openCompactCard}
              aiDetectionEnabled={isAiMonitored(printer.id)}
              aiDetection={aiPrinterStatus?.enabled ? aiPrinterStatus.per_printer[String(printer.id)] : undefined}
              aiLastError={aiPrinterStatus?.last_error ?? null}
              aiLastErrorCode={octoEverywherePrinterStatus?.enabled ? octoEverywherePrinterStatus.last_error_code : null}
            />
          ))}
        </div>
      )}

      {cardSize === 2 && compactDrilldownPrinterId != null && (
        <button
          type="button"
          onClick={returnToCompactCards}
          className={`fixed bottom-5 left-1/2 z-40 inline-flex -translate-x-1/2 items-center gap-2 rounded-full border px-4 py-2 text-sm font-medium shadow-xl transition-colors ${accentButtonClass}`}
          title={t('common.back', 'Back')}
        >
          <ArrowLeft className="w-4 h-4" />
          {t('common.back', 'Back')}
        </button>
      )}

      {showAddModal && (
        <AddPrinterModal
          onClose={() => setShowAddModal(false)}
          onAdd={(data) => addMutation.mutate(data)}
          existingSerials={printers?.map(p => p.serial_number) || []}
        />
      )}

      {/* Bulk selection toolbar */}
      {selectionMode && printers && (
        <BulkPrinterToolbar
          selectedIds={selectedPrinterIds}
          printers={printers}
          onClose={clearSelection}
          onSelectAll={selectAll}
          onSelectByLocation={selectByLocation}
          onSelectByState={selectByState}
          onAction={handleBulkAction}
          actionPending={bulkActionPending}
        />
      )}

      {/* Bulk action confirmation modals */}
      {bulkConfirmAction === 'stop' && (
        <ConfirmModal
          title={t('printers.bulk.confirm.stopTitle', { count: selectedPrinterIds.size })}
          message={t('printers.bulk.confirm.stopMessage', { count: selectedPrinterIds.size })}
          confirmText={t('printers.bulk.confirm.stopButton')}
          variant="danger"
          isLoading={bulkActionPending}
          onConfirm={() => executeBulkAction('stop')}
          onCancel={() => setBulkConfirmAction(null)}
        />
      )}
      {bulkConfirmAction === 'pause' && (
        <ConfirmModal
          title={t('printers.bulk.confirm.pauseTitle', { count: selectedPrinterIds.size })}
          message={t('printers.bulk.confirm.pauseMessage', { count: selectedPrinterIds.size })}
          confirmText={t('printers.bulk.confirm.pauseButton')}
          isLoading={bulkActionPending}
          onConfirm={() => executeBulkAction('pause')}
          onCancel={() => setBulkConfirmAction(null)}
        />
      )}
      {bulkConfirmAction === 'clearPlate' && (
        <ConfirmModal
          title={t('printers.bulk.confirm.clearPlateTitle', { count: selectedPrinterIds.size })}
          message={t('printers.bulk.confirm.clearPlateMessage', { count: selectedPrinterIds.size })}
          confirmText={t('printers.bulk.confirm.clearPlateButton')}
          isLoading={bulkActionPending}
          onConfirm={() => executeBulkAction('clearPlate')}
          onCancel={() => setBulkConfirmAction(null)}
        />
      )}
    </div>
  );
}
