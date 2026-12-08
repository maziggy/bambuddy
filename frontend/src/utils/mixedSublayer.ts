import type { DesignOverride } from '../types/plates';

const KEY = 'enable_mixed_color_sublayer';

const isOn = (value: unknown) => value === true || value === 1 || value === '1' || value === 'true';
const isSet = (value: unknown) => value !== undefined && value !== null && value !== '';

/**
 * Whether the slice prints gradient mixes with sublayers (#3919), the way the
 * slicer will see it: the value set in the dialog, else the project's (a
 * process key the project changed is kept by the CLI whether or not the user
 * ticked it, verified 2026-12-08), else the picked preset's, else off.
 */
export function effectiveSublayer(
  processOverrides: Record<string, unknown>,
  designOverrides: ReadonlyArray<DesignOverride>,
  presetValues: Record<string, unknown> | undefined,
): boolean {
  if (isSet(processOverrides[KEY])) return isOn(processOverrides[KEY]);
  const fromFile = designOverrides.find((o) => o.key === KEY);
  if (fromFile && isSet(fromFile.value)) return isOn(fromFile.value);
  return isOn(presetValues?.[KEY]);
}
