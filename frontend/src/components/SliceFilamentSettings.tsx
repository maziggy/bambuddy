/**
 * Filament settings per slot for the Slice dialog (#3878).
 *
 * The filament side of the process-settings panel: a handful of values a
 * filament preset sets (nozzle temperature, flow ratio, retraction, maximum
 * volumetric speed) that the user can set for one slice, per slot, without a
 * preset of their own. Rows follow `SlicerSettingsPanel`'s look: the label on
 * the left with a dot when changed, the file's value offered behind a tick
 * before the field, a reset button after the unit.
 *
 * A setting the source 3MF's filament changed for that slot is offered "from
 * file", unticked: like the designer's speeds and temperatures on the process
 * side (#2622), these were tuned for the printer the file was made for. A value
 * typed in the field wins over the file's.
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, RotateCcw } from 'lucide-react';

import {
  FILAMENT_SETTINGS,
  filamentSettingError,
  slotFilamentSettings,
  type FilamentSettingKey,
  type FilamentSettingSpec,
  type FilamentSettingValues,
} from '../utils/filamentSettingOverrides';

export interface FilamentSettingsSlot {
  /** Position in the slice's filament list, 0-based. */
  index: number;
  label: string;
  color?: string;
  /** The settings the source file changed for this slot, if any. */
  fileValues?: Record<string, string>;
}

interface Props {
  slots: FilamentSettingsSlot[];
  /** Per slot (by `index`), what is typed in its fields. */
  typed: FilamentSettingValues[];
  /** Per slot (by `index`), the settings whose file value is ticked. */
  ticked: FilamentSettingKey[][];
  onTypedChange: (index: number, values: FilamentSettingValues) => void;
  onTickedChange: (index: number, keys: FilamentSettingKey[]) => void;
  disabled?: boolean;
}

export default function SliceFilamentSettings({
  slots,
  typed,
  ticked,
  onTypedChange,
  onTickedChange,
  disabled = false,
}: Props) {
  const { t } = useTranslation();
  // Which slots are unfolded. Folded by default: four slots of five fields
  // each would push everything else in the column out of view.
  const [open, setOpen] = useState<Set<number>>(new Set());

  if (slots.length === 0) {
    return <p className="text-xs text-bambu-gray/70">{t('slice.filamentSettings.noSlots')}</p>;
  }

  return (
    <div className="space-y-2">
      {slots.map((slot) => {
        const values = typed[slot.index] ?? {};
        const keys = ticked[slot.index] ?? [];
        const offered = FILAMENT_SETTINGS.filter((spec) => slot.fileValues?.[spec.key] != null);
        const count = Object.keys(slotFilamentSettings(slot.fileValues, keys, values)).length;
        const isOpen = open.has(slot.index);
        const allTicked = offered.length > 0 && offered.every((spec) => keys.includes(spec.key));
        return (
          <div
            key={slot.index}
            className="rounded border border-bambu-dark-tertiary/60"
            data-testid={`slice-filament-settings-${slot.index}`}
          >
            <button
              type="button"
              aria-expanded={isOpen}
              onClick={() =>
                setOpen((current) => {
                  const next = new Set(current);
                  if (next.has(slot.index)) next.delete(slot.index);
                  else next.add(slot.index);
                  return next;
                })
              }
              className="flex w-full items-center justify-between gap-2 px-2 py-1.5 text-left text-xs"
            >
              <span className="flex min-w-0 items-center gap-2 text-white">
                <ChevronDown
                  className={`h-3 w-3 shrink-0 text-bambu-gray transition-transform ${isOpen ? '' : '-rotate-90'}`}
                />
                {slot.color && (
                  <span
                    className="h-3 w-3 shrink-0 rounded-full border border-bambu-dark-tertiary"
                    style={{ backgroundColor: slot.color }}
                    aria-hidden="true"
                  />
                )}
                <span className="truncate">{slot.label}</span>
              </span>
              <span className="shrink-0 text-bambu-gray">
                {count > 0
                  ? t('slice.processSettingsChanged', { count })
                  : t('slice.processSettingsUnchanged')}
              </span>
            </button>
            {isOpen && (
              <div className="space-y-1.5 border-t border-bambu-dark-tertiary/60 px-2 py-2">
                {offered.length > 0 && (
                  <label className="flex items-start gap-2 text-xs text-bambu-gray cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={allTicked}
                      disabled={disabled}
                      onChange={(e) =>
                        onTickedChange(slot.index, e.target.checked ? offered.map((spec) => spec.key) : [])
                      }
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
                    slotIndex={slot.index}
                    slotLabel={slot.label}
                    spec={spec}
                    typed={values[spec.key]}
                    fileValue={slot.fileValues?.[spec.key]}
                    fileOn={keys.includes(spec.key)}
                    disabled={disabled}
                    onType={(value) => {
                      const next = { ...values };
                      if (value === undefined) delete next[spec.key];
                      else next[spec.key] = value;
                      onTypedChange(slot.index, next);
                    }}
                    onToggleFile={(on) =>
                      onTickedChange(
                        slot.index,
                        on ? [...keys.filter((k) => k !== spec.key), spec.key] : keys.filter((k) => k !== spec.key),
                      )
                    }
                  />
                ))}
              </div>
            )}
          </div>
        );
      })}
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
