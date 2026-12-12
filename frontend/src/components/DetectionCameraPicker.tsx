import { useEffect, useId, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useQueries } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { api, type LiveviewCamera, type Printer, type PrinterStatus } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useLiveviewCamera } from '../hooks/useLiveviewCamera';
import { useSaveDetectionSetting } from '../hooks/useDetectionCamera';
import { Toggle } from './Toggle';
import { detectionCameras } from '../utils/aiDetection';
import { hasExternalCamera } from '../utils/camera';

/** The choice applies: the printer has both cameras and streams its own (#3870). */
function pickerApplies(printer: Printer, status?: Partial<PrinterStatus>) {
  return !hasExternalCamera(printer) && (status?.cameras?.length ?? 0) > 1;
}

interface DetectionCameraPickerProps {
  printer: Printer;
  status?: Partial<PrinterStatus>;
  // The provider is on and monitors this printer: only then is anything paused.
  watched?: boolean;
  // The provider is off, like the rest of its controls.
  disabled?: boolean;
  className?: string;
}

/**
 * The camera failure detection reads on a printer with two (#3870). A printer
 * setting, not a provider one: Obico and OctoEverywhere show the same value,
 * from the printers query both read (the hint says so). Not rendered for one
 * camera or an external camera, which detection reads instead.
 *
 * Under it: a one-click switch back while detection is paused, and the opt-in
 * to switch the live view to this camera whenever a print starts.
 */
export function DetectionCameraPicker({ printer, status, watched = false, disabled = false, className = '' }: DetectionCameraPickerProps) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const selectId = useId();
  const hintId = useId();
  const pausedId = useId();
  const atStartId = useId();
  const atStartHintId = useId();

  const cameraSave = useSaveDetectionSetting(printer.id);
  const atStartSave = useSaveDetectionSetting(printer.id);
  const cam = useLiveviewCamera(printer.id, status, hasExternalCamera(printer));

  const { wanted: saved } = detectionCameras(printer.detection_camera);
  const value = cameraSave.isPending && cameraSave.variables?.detection_camera ? cameraSave.variables.detection_camera : saved;
  const live = status?.connected ? status.active_camera : null;
  const paused = watched && !!live && live !== value;

  // The switch back the keyboard was on goes once the pause ends: focus moves
  // to the camera select beside it, not the page body (#3870).
  const selectRef = useRef<HTMLSelectElement>(null);
  const switchFocused = useRef(false);
  useEffect(() => {
    if (!paused && switchFocused.current) {
      switchFocused.current = false;
      selectRef.current?.focus();
    }
  }, [paused]);

  if (!pickerApplies(printer, status)) return null;

  const canEdit = hasPermission('printers:update');
  const atStart =
    atStartSave.isPending && atStartSave.variables?.detection_camera_at_print_start !== undefined
      ? atStartSave.variables.detection_camera_at_print_start
      : !!printer.detection_camera_at_print_start;
  const switchingBack = cam.pending === value;
  // Why it is disabled, on a wrapper: a disabled control shows no title.
  const disabledReason = !canEdit
    ? t('printers.permission.noEdit')
    : disabled
      ? t('failureDetection.cameraNeedsDetection')
      : undefined;

  return (
    <div className={className}>
      <div className="flex items-center gap-2">
        <label htmlFor={selectId} className="text-sm text-bambu-gray">
          {t('failureDetection.camera')}
        </label>
        <span title={disabledReason}>
          <select
            ref={selectRef}
            id={selectId}
            value={value}
            onChange={(e) => cameraSave.mutate({ detection_camera: e.target.value as LiveviewCamera })}
            disabled={!!disabledReason}
            aria-describedby={paused ? `${hintId} ${pausedId}` : hintId}
            className="bg-bambu-dark border border-bambu-dark-tertiary rounded px-2 py-1 text-white text-sm disabled:opacity-50"
          >
            <option value="chamber">{t('camera.switch.names.chamber')}</option>
            <option value="birdseye">{t('camera.switch.names.birdseye')}</option>
          </select>
        </span>
      </div>
      <p id={hintId} className="text-xs text-bambu-gray mt-1">
        {t('failureDetection.cameraHint')}
      </p>
      {paused && (
        <p id={pausedId} className="text-xs text-amber-700 dark:text-amber-400 mt-0.5">
          {t('failureDetection.cameraPausedNow', { camera: t(`camera.switch.names.${live}`) })}
          {/* The fix, where the pause is reported (#3870): printers:control, not printers:update. */}
          {cam.available && cam.canSwitch && (
            <>
              {' '}
              <button
                type="button"
                onClick={() => cam.switchTo(value)}
                onFocus={() => (switchFocused.current = true)}
                onBlur={(e) => {
                  if (e.relatedTarget) switchFocused.current = false;
                }}
                aria-disabled={cam.pending !== null || undefined}
                aria-busy={switchingBack || undefined}
                title={t('camera.switch.switchToHint', { camera: t(`camera.switch.names.${value}`) })}
                className="inline-flex items-center gap-1 font-medium text-bambu-green hover:underline aria-disabled:no-underline"
              >
                {switchingBack && <Loader2 className="w-3 h-3 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
                {switchingBack
                  ? t('camera.switch.switching', { camera: t(`camera.switch.names.${value}`) })
                  : t('printers.aiDetection.switchBack', { camera: t(`camera.switch.names.${value}`) })}
              </button>
            </>
          )}
        </p>
      )}
      <div className="flex items-start gap-2 mt-2" title={disabledReason}>
        <Toggle
          id={atStartId}
          checked={atStart}
          onChange={(checked) => atStartSave.mutate({ detection_camera_at_print_start: checked })}
          disabled={!!disabledReason}
          describedBy={atStartHintId}
        />
        <div className="min-w-0">
          <label htmlFor={atStartId} className={`text-sm ${disabledReason ? 'text-bambu-gray' : 'text-white'}`}>
            {t('failureDetection.cameraAtPrintStart')}
          </label>
          <p id={atStartHintId} className="text-xs text-bambu-gray">
            {t('failureDetection.cameraAtPrintStartHint')}
          </p>
        </div>
      </div>
    </div>
  );
}

interface DetectionPrinterListProps {
  printers: Printer[];
  // null: every printer is monitored ("monitor all").
  enabledPrinters: number[] | null;
  onToggle: (printerId: number, checked: boolean) => void;
  toggleDisabled: boolean;
  // The provider is on.
  enabled: boolean;
}

/**
 * A provider's per-printer list. With a chosen subset each row has its
 * checkbox and, for a printer with two cameras, the camera picker under it.
 * Under "monitor all" there are no rows to put it in, so the printers with a
 * camera choice get their own titled list (#3870): the choice must not hide
 * behind the default, nor read as "only this printer is monitored".
 */
export function DetectionPrinterList({ printers, enabledPrinters, onToggle, toggleDisabled, enabled }: DetectionPrinterListProps) {
  const { t } = useTranslation();
  const statuses = useQueries({
    queries: printers.map((printer) => ({
      queryKey: ['printerStatus', printer.id],
      queryFn: () => api.getPrinterStatus(printer.id),
      staleTime: 30 * 1000, // the WebSocket keeps this warm
    })),
  });
  const rows = printers.map((printer, i) => ({ printer, status: statuses[i]?.data }));
  const watched = (printerId: number) => enabled && (enabledPrinters === null || enabledPrinters.includes(printerId));

  if (enabledPrinters === null) {
    const withPicker = rows.filter(({ printer, status }) => pickerApplies(printer, status));
    if (withPicker.length === 0) return null;
    return (
      <div className="mt-3 pt-3 border-t border-bambu-dark-tertiary space-y-2">
        <div className="text-sm text-bambu-gray">{t('failureDetection.cameraPerPrinter')}</div>
        {withPicker.map(({ printer, status }) => (
          <div key={printer.id}>
            <div className="text-sm text-white">{printer.name}</div>
            <DetectionCameraPicker
              printer={printer}
              status={status}
              watched={watched(printer.id)}
              disabled={!enabled}
              className="mt-1"
            />
          </div>
        ))}
      </div>
    );
  }

  return (
    <div className="pl-5 space-y-1 border-l border-gray-700">
      {rows.map(({ printer, status }) => (
        <div key={printer.id}>
          <label className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={enabledPrinters.includes(printer.id)}
              onChange={(e) => onToggle(printer.id, e.target.checked)}
              disabled={toggleDisabled}
            />
            <span className="text-white">{printer.name}</span>
          </label>
          <DetectionCameraPicker
            printer={printer}
            status={status}
            watched={watched(printer.id)}
            disabled={!enabled}
            className="mt-1 mb-2 pl-6"
          />
        </div>
      ))}
    </div>
  );
}
