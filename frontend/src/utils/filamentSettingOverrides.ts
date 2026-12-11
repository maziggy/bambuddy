/**
 * Filament settings set per slot in the Slice dialog (#3878).
 *
 * The keys and ranges are the backend's (`FILAMENT_SETTING_KEYS` in
 * `backend/app/services/filament_setting_overrides.py`), which drops
 * anything else with a warning and slices without it. They are checked here
 * first so the dialog can say which field is wrong instead of slicing
 * without the value the user typed.
 */

export type FilamentSettingKey =
  | 'nozzle_temperature'
  | 'nozzle_temperature_initial_layer'
  | 'filament_flow_ratio'
  | 'filament_retraction_length'
  | 'filament_max_volumetric_speed';

export interface FilamentSettingSpec {
  key: FilamentSettingKey;
  /** The i18n key of the field label, under `slice.filamentSettings`. */
  labelKey: string;
  unit?: string;
  integer: boolean;
  min: number;
  max: number;
  /** The minimum itself is refused: a flow ratio or a speed of 0 extrudes nothing. */
  minExclusive?: boolean;
  step: number;
}

/** In the order the dialog shows them. */
export const FILAMENT_SETTINGS: readonly FilamentSettingSpec[] = [
  { key: 'nozzle_temperature', labelKey: 'nozzleTemperature', unit: '°C', integer: true, min: 165, max: 360, step: 1 },
  {
    key: 'nozzle_temperature_initial_layer',
    labelKey: 'nozzleTemperatureInitialLayer',
    unit: '°C',
    integer: true,
    min: 165,
    max: 360,
    step: 1,
  },
  { key: 'filament_flow_ratio', labelKey: 'flowRatio', integer: false, min: 0, max: 2, minExclusive: true, step: 0.01 },
  { key: 'filament_retraction_length', labelKey: 'retractionLength', unit: 'mm', integer: false, min: 0, max: 20, step: 0.1 },
  {
    key: 'filament_max_volumetric_speed',
    labelKey: 'maxVolumetricSpeed',
    unit: 'mm³/s',
    integer: false,
    min: 0,
    max: 200,
    minExclusive: true,
    step: 0.1,
  },
];

/** What a slot's fields hold: the text typed per setting. Empty means untouched. */
export type FilamentSettingValues = Partial<Record<FilamentSettingKey, string>>;

export type FilamentSettingError = 'notNumber' | 'notWhole' | 'outOfRange';

const DECIMAL = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;

/** Why a typed value would be refused, or null when it is fine or empty. */
export function filamentSettingError(spec: FilamentSettingSpec, raw: string | undefined): FilamentSettingError | null {
  const text = (raw ?? '').trim();
  if (text === '') return null;
  // Plain decimal only: `Number` also reads "0x10", which the backend refuses.
  if (!DECIMAL.test(text)) return 'notNumber';
  const value = Number(text);
  if (!Number.isFinite(value)) return 'notNumber';
  if (spec.integer && !Number.isInteger(value)) return 'notWhole';
  const tooLow = spec.minExclusive ? value <= spec.min : value < spec.min;
  if (tooLow || value > spec.max) return 'outOfRange';
  return null;
}

/** Whether any field of any slot holds a value the backend would refuse. */
export function hasFilamentSettingErrors(slots: FilamentSettingValues[]): boolean {
  return slots.some((values) =>
    FILAMENT_SETTINGS.some((spec) => filamentSettingError(spec, values[spec.key]) !== null),
  );
}

/**
 * The settings one slot slices with: the file's value for each setting the
 * user ticked, then every value typed in the slot's fields, which wins.
 */
export function slotFilamentSettings(
  fileValues: Record<string, string> | undefined,
  ticked: readonly string[],
  typed: FilamentSettingValues,
): Record<string, string> {
  const merged: Record<string, string> = {};
  for (const spec of FILAMENT_SETTINGS) {
    const fromFile = fileValues?.[spec.key];
    if (ticked.includes(spec.key) && fromFile != null && fromFile !== '') merged[spec.key] = fromFile;
    const value = (typed[spec.key] ?? '').trim();
    if (value !== '') merged[spec.key] = value;
  }
  return merged;
}

/**
 * A per-slot list for the request, or null when no slot has anything: the
 * field is then left out, so an untouched dialog sends exactly what it sent
 * before. Slots after the last one with something are dropped; the backend
 * reads a shorter list as "the rest keep their preset".
 */
function perSlotPayload<T>(perSlot: T[], isEmpty: (slot: T) => boolean): T[] | null {
  let last = -1;
  perSlot.forEach((slot, i) => {
    if (!isEmpty(slot)) last = i;
  });
  return last < 0 ? null : perSlot.slice(0, last + 1);
}

/** The request's `filament_setting_overrides`: the typed values per slot. */
export function filamentSettingOverridesPayload(perSlot: Record<string, string>[]): Record<string, string>[] | null {
  return perSlotPayload(perSlot, (slot) => Object.keys(slot).length === 0);
}

/**
 * The request's `design_filament_setting_keys`: per slot, the settings to
 * carry from the file. Only keys, as `design_overrides` sends for the process
 * settings; the backend reads the values from the file.
 */
export function designFilamentSettingKeysPayload(perSlot: string[][]): string[][] | null {
  return perSlotPayload(perSlot, (slot) => slot.length === 0);
}
