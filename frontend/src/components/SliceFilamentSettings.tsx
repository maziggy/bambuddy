/**
 * One filament slot's settings in the Slice dialog (#3878).
 *
 * The filament side of the process-settings panel: a handful of values a
 * filament preset sets (nozzle temperature, flow ratio, retraction, maximum
 * volumetric speed) that the user can set for one slice, without a preset of
 * their own. Opened from the settings button on the slot's own row, so the
 * values sit under the preset they change. Rows follow
 * `SlicerSettingsPanel`'s look: the label on the left with a dot when changed,
 * the file's value offered behind a tick before the field, a reset button
 * after the unit.
 *
 * A setting the source 3MF's filament changed for that slot is offered "from
 * file", unticked: like the designer's speeds and temperatures on the process
 * side (#2622), these were tuned for the printer the file was made for. A value
 * typed in the field wins over the file's.
 */

import { useTranslation } from 'react-i18next';
import { RotateCcw } from 'lucide-react';

import {
  FILAMENT_SETTINGS,
  filamentSettingError,
  type FilamentSettingKey,
  type FilamentSettingSpec,
  type FilamentSettingValues,
} from '../utils/filamentSettingOverrides';

interface Props {
  /** Position in the slice's filament list, 0-based. */
  slotIndex: number;
  /** The slot's label, for the fields' accessible names. */
  slotLabel: string;
  /** The settings the source file changed for this slot, if any. */
  fileValues?: Record<string, string>;
  /** What is typed in the slot's fields. */
  typed: FilamentSettingValues;
  /** The settings whose file value is ticked. */
  ticked: FilamentSettingKey[];
  onTypedChange: (values: FilamentSettingValues) => void;
  onTickedChange: (keys: FilamentSettingKey[]) => void;
  /** The file's own settings drive the slice: nothing here applies. */
  embedded?: boolean;
  disabled?: boolean;
}

export default function SliceFilamentSettings({
  slotIndex,
  slotLabel,
  fileValues,
  typed,
  ticked,
  onTypedChange,
  onTickedChange,
  embedded = false,
  disabled = false,
}: Props) {
  const { t } = useTranslation();
  const offered = FILAMENT_SETTINGS.filter((spec) => fileValues?.[spec.key] != null);
  const allTicked = offered.length > 0 && offered.every((spec) => ticked.includes(spec.key));
  const off = disabled || embedded;

  return (
    <div
      className="space-y-1.5 rounded border border-bambu-dark-tertiary/60 px-2 py-2"
      data-testid={`slice-filament-settings-${slotIndex}`}
    >
      <p className="text-xs text-bambu-gray/70">
        {embedded ? t('slice.processSettingsEmbedded') : t('slice.filamentSettings.hint')}
      </p>
      {offered.length > 0 && (
        <label className="flex items-start gap-2 text-xs text-bambu-gray cursor-pointer select-none">
          <input
            type="checkbox"
            checked={allTicked}
            disabled={off}
            onChange={(e) => onTickedChange(e.target.checked ? offered.map((spec) => spec.key) : [])}
            className="mt-0.5 cursor-pointer disabled:opacity-40"
          />
          <span>
            {t('slice.filamentSettings.useFile', { count: offered.length })}
            <span className="block text-bambu-gray/70">{t('slice.filamentSettings.useFileHint')}</span>
          </span>
        </label>
      )}
      {FILAMENT_SETTINGS.map((spec) => (
        <SettingRow
          key={spec.key}
          slotIndex={slotIndex}
          slotLabel={slotLabel}
          spec={spec}
          typed={typed[spec.key]}
          fileValue={fileValues?.[spec.key]}
          fileOn={ticked.includes(spec.key)}
          disabled={off}
          onType={(value) => {
            const next = { ...typed };
            if (value === undefined) delete next[spec.key];
            else next[spec.key] = value;
            onTypedChange(next);
          }}
          onToggleFile={(on) =>
            onTickedChange(
              on ? [...ticked.filter((k) => k !== spec.key), spec.key] : ticked.filter((k) => k !== spec.key),
            )
          }
        />
      ))}
    </div>
  );
}

interface RowProps {
  slotIndex: number;
  slotLabel: string;
  spec: FilamentSettingSpec;
  typed: string | undefined;
  fileValue: string | undefined;
  fileOn: boolean;
  disabled: boolean;
  onType: (value: string | undefined) => void;
  onToggleFile: (on: boolean) => void;
}

function SettingRow({
  slotIndex,
  slotLabel,
  spec,
  typed,
  fileValue,
  fileOn,
  disabled,
  onType,
  onToggleFile,
}: RowProps) {
  const { t } = useTranslation();
  const id = `slice-filament-${slotIndex}-${spec.key}`;
  const name = t(`slice.filamentSettings.${spec.labelKey}`);
  const error = filamentSettingError(spec, typed);
  const modified = (typed ?? '').trim() !== '' || (fileOn && fileValue != null);
  // What the slice uses, in the panel's precedence: typed, then the file's
  // value when ticked, else the preset's. An emptied field ('') shows the
  // value it falls back to as its placeholder, rather than snapping the file's
  // value back in while it is being retyped.
  const current = typed !== undefined ? typed : fileOn && fileValue != null ? fileValue : '';
  const range = spec.minExclusive
    ? t('slice.filamentSettings.rangeAbove', { min: spec.min, max: spec.max })
    : t('slice.filamentSettings.range', { min: spec.min, max: spec.max });
  const message =
    error === 'notNumber'
      ? t('slice.filamentSettings.notNumber')
      : error === 'notWhole'
        ? t('slice.filamentSettings.notWhole')
        : error === 'outOfRange'
          ? range
          : null;

  return (
    <div>
      <div className="flex items-center gap-2">
        <label htmlFor={id} className="flex min-w-0 flex-1 items-center gap-1 text-xs text-bambu-gray">
          <span className="truncate" title={name}>
            {name}
          </span>
          {modified && (
            <span className="shrink-0 text-bambu-green" aria-hidden="true">
              •
            </span>
          )}
          {fileValue != null && (
            <span
              className="shrink-0 rounded bg-amber-100 px-1 py-0.5 text-[10px] text-amber-700 dark:bg-amber-500/20 dark:text-amber-400"
              title={t('slicerSettings.fromFilePrinterCoupledHint')}
            >
              {t('slicerSettings.fromFile')}
            </span>
          )}
        </label>
        <div className="flex shrink-0 items-center gap-1.5">
          <span className="flex w-3 shrink-0 justify-center">
            {fileValue != null && (
              <input
                type="checkbox"
                checked={fileOn}
                disabled={disabled}
                onChange={(e) => onToggleFile(e.target.checked)}
                aria-label={t('slice.filamentSettings.useFileValue', { setting: name, value: fileValue, slot: slotLabel })}
                title={t('slice.filamentSettings.useFileValue', { setting: name, value: fileValue, slot: slotLabel })}
                className="w-3 h-3 cursor-pointer disabled:opacity-40"
              />
            )}
          </span>
          <div className="w-24">
            <input
              id={id}
              type="text"
              inputMode="decimal"
              value={current}
              // An emptied field slices with the file's value when that is
              // ticked, else the preset's; the placeholder says which.
              placeholder={fileOn && fileValue != null ? fileValue : t('slice.filamentSettings.presetPlaceholder')}
              // Blank is empty: the placeholder then says what the slice uses.
              onChange={(e) => onType(e.target.value.trim() === '' ? '' : e.target.value)}
              disabled={disabled}
              aria-label={`${name}: ${slotLabel}`}
              aria-invalid={error !== null}
              aria-describedby={message ? `${id}-error` : undefined}
              title={range}
              className={`w-full rounded border bg-bambu-dark px-1.5 py-0.5 text-xs text-white placeholder:text-bambu-gray/60 focus:outline-none disabled:opacity-40 ${
                error ? 'border-red-500 focus:border-red-500' : 'border-bambu-dark-tertiary focus:border-bambu-green'
              }`}
            />
          </div>
          <span className="w-12 shrink-0 whitespace-nowrap text-[0.65rem] text-bambu-gray/60">{spec.unit ?? ''}</span>
          <button
            type="button"
            onClick={() => onType(undefined)}
            disabled={disabled || typed === undefined}
            // Named per field: every row has one, and "Reset to default" alone
            // does not say which.
            aria-label={`${t('slicerSettings.resetOption')}: ${name}`}
            className={`p-0.5 transition-opacity ${
              typed !== undefined ? 'text-bambu-gray hover:text-white' : 'opacity-0 pointer-events-none'
            }`}
          >
            <RotateCcw className="w-3 h-3" />
          </button>
        </div>
      </div>
      {message && (
        <p id={`${id}-error`} className="mt-0.5 text-right text-[0.65rem] text-red-500 dark:text-red-400" role="alert">
          {message}
        </p>
      )}
    </div>
  );
}
