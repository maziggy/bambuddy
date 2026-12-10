import type { DesignOverride } from '../types/plates';

export const SUBLAYER_KEY = 'enable_mixed_color_sublayer';
const KEY = SUBLAYER_KEY;

export const isOn = (value: unknown) => value === true || value === 1 || value === '1' || value === 'true';
const isSet = (value: unknown) => value !== undefined && value !== null && value !== '';

/**
 * Whether the slice prints gradient mixes with sublayers (#3919), the way the
 * slicer will see it: the value set in the dialog, else the project's when its
 * value is taken (in ``takenFromFile``), else the picked preset's, else off.
 *
 * The slicer CLI keeps a process key the project changed whether or not it is
 * ticked (verified 2026-12-08), so the Slice dialog ticks the project's value by
 * default and sends the preset's explicitly when it is unticked
 * (``sublayerOverride``): the tick then means what it says.
 */
export function effectiveSublayer(
  processOverrides: Record<string, unknown>,
  designOverrides: ReadonlyArray<DesignOverride>,
  presetValues: Record<string, unknown> | undefined,
  takenFromFile: ReadonlySet<string>,
): boolean {
  if (isSet(processOverrides[KEY])) return isOn(processOverrides[KEY]);
  const fromFile = designOverrides.find((o) => o.key === KEY);
  if (fromFile && isSet(fromFile.value) && takenFromFile.has(KEY)) return isOn(fromFile.value);
  return isOn(presetValues?.[KEY]);
}

/**
 * The sublayer value to send explicitly, or null: the preset's, when the
 * project sets one the user left unticked and nothing was typed, since the
 * slicer would otherwise keep the project's.
 */
export function sublayerOverride(
  processOverrides: Record<string, unknown>,
  designOverrides: ReadonlyArray<DesignOverride>,
  presetValues: Record<string, unknown> | undefined,
  takenFromFile: ReadonlySet<string>,
): '0' | '1' | null {
  if (isSet(processOverrides[KEY])) return null;
  if (!designOverrides.some((o) => o.key === KEY) || takenFromFile.has(KEY)) return null;
  return isOn(presetValues?.[KEY]) ? '1' : '0';
}
