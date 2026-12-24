/**
 * Nozzle flow type: Standard, High Flow and the TPU and E3D nozzles.
 *
 * A printer files each calibration profile under a nozzle id of the form
 * `HH00-0.4` (high flow) or `HS00-0.4` (standard), so on a machine that sells
 * both, the flow is part of a K profile's identity — the same filament reads a
 * different K value through each.
 *
 * Two spellings have to reduce to the same answer, which is why this compares
 * two characters rather than four:
 *
 *   - a calibration entry says `HH00-0.4`
 *   - the fitted nozzle reports its type as `HH01`
 *
 * Both measured on an H2D; the trailing digits are a hardware variant that the
 * calibration table normalises to `00`.
 *
 * And it can legitimately be absent. An X1C answers `extrusion_cali_get` with
 * `nozzle_id: ''` on every profile — measured, all eight — even though the
 * machine really does take either nozzle. So "no flow" means *unknown*, never
 * Standard: inventing a value here and then filtering on it would drop every
 * X1C profile the moment a high-flow nozzle was fitted. (BambuStudio's own
 * parser defaults a missing id to Standard for *display*, which is fine for a
 * label and wrong for a lookup key.)
 */

/**
 * The flow of a nozzle, as the two letters a calibration entry files it under
 * (`HS00-0.4`): Standard, High Flow, TPU High Flow, TPU 2.85 mm, E3D High Flow.
 */
export type NozzleFlow = 'HH' | 'HS' | 'HU' | 'HT' | 'HB';

/**
 * The second letter of a nozzle type and the flow it means, as Bambu Studio
 * reads it (`_str2_nozzle_flow_type`). Studio also folds A and X into Standard
 * and E into High Flow; they stay unknown here, which matches any profile, as
 * on the backend (`slot_nozzle.py`).
 */
const FLOW_BY_LETTER: Record<string, NozzleFlow> = {
  S: 'HS',
  H: 'HH',
  U: 'HU',
  T: 'HT',
  B: 'HB',
};

const FLOW_LABELS: Record<NozzleFlow, string> = {
  HS: 'S',
  HH: 'HF',
  HU: 'TPU HF',
  HT: 'TPU 2.85',
  HB: 'E3D HF',
};

/** The translation key of each flow's full name. */
export const FLOW_NAME_KEYS: Record<NozzleFlow, string> = {
  HS: 'printers.nozzleStandardFlow',
  HH: 'printers.nozzleHighFlow',
  HU: 'printers.nozzleTpuHighFlow',
  HT: 'printers.nozzleTpu285',
  HB: 'printers.nozzleE3dHighFlow',
};

/**
 * The flow in a nozzle id (`HH00-0.4`) or a nozzle type (`HH01`, `HT01`, or
 * the bare `HH`). A nozzle material spelled out (`hardened_steel`) is none.
 */
export function normaliseFlow(raw: string | null | undefined): NozzleFlow | null {
  const text = (raw ?? '').trim().toUpperCase();
  // Standard and High Flow by their first two letters alone, as before the
  // other three were read, so nothing that was a flow stops being one.
  const code = text.slice(0, 2);
  if (code === 'HH' || code === 'HS') return code;
  const match = /^H([A-Z])(?:\d\d|$)/.exec(text);
  return match ? FLOW_BY_LETTER[match[1]] ?? null : null;
}

/** Short label for a flow code, or null when there is nothing to say. */
export function flowLabel(flow: NozzleFlow | null): string | null {
  return flow ? FLOW_LABELS[flow] : null;
}

/** The prefix a calibration entry of this flow has in its nozzle id: `HS00`. */
export function flowNozzleIdPrefix(flow: NozzleFlow): string {
  return `${flow}00`;
}

/**
 * Whether a stored K profile's flow applies to the nozzle now fitted.
 *
 * Unknown on either side matches: every profile stored before flow was
 * recorded has none, as does every profile from a printer whose table omits it.
 * Mirrors `SlotNozzle.flow_matches` on the backend, which is what actually
 * decides at assign time — this is the same rule for the picker's benefit.
 */
export function flowApplies(
  storedFlow: string | null | undefined,
  fittedFlow: string | null | undefined,
): boolean {
  const stored = normaliseFlow(storedFlow);
  const fitted = normaliseFlow(fittedFlow);
  if (!stored || !fitted) return true;
  return stored === fitted;
}

/**
 * A slice's `volume_type` and the flow a hotend reports for it; any other name
 * is unknown. The H3C rack's TPU 2.85 mm and E3D High Flow hotends are written
 * as `TPU285` and `E3D High Flow` by the rack slicing (#3987).
 */
const FLOW_BY_VOLUME_TYPE: Record<string, NozzleFlow> = {
  standard: 'HS',
  'high flow': 'HH',
  'tpu high flow': 'HU',
  tpu285: 'HT',
  'e3d high flow': 'HB',
};

/**
 * The flow a slice's `volume_type` names (`"High Flow"` -> `HH`), or null.
 * Mirrors `volume_type_flow` in the backend's `slot_nozzle.py` (#3883).
 */
export function volumeTypeFlow(volumeType: string | null | undefined): NozzleFlow | null {
  return FLOW_BY_VOLUME_TYPE[(volumeType ?? '').trim().toLowerCase()] ?? null;
}
