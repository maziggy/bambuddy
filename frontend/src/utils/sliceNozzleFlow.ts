/**
 * The nozzle flow a slice is cut for: Standard or High Flow (#3136).
 *
 * Sliced with profiles, the slicer cuts every extruder for a Standard nozzle
 * unless it is told otherwise, and a printer with a High Flow nozzle then
 * warns that the file does not match it. The Slice dialog offers the choice
 * and takes its default from the first online printer of the profile's model,
 * by name, whose nozzles report their flow at the profile's nozzle size: the
 * same rule the backend uses when a request leaves the flow out.
 *
 * The model lists mirror `backend/app/utils/printer_models.py`
 * (`SINGLE_NOZZLE_FLOW_MODELS`, `DUAL_NOZZLE_MODELS`, `NOZZLE_RACK_MODELS`).
 */
import type { LoadedSpoolPrinter, NozzleSide } from '../api/client';

// The slicer's own names for a nozzle's flow (`--nozzle-volume-type`).
export const NOZZLE_FLOWS = ['Standard', 'High Flow', 'TPU High Flow', 'TPU285', 'E3D High Flow'] as const;
export type NozzleFlowName = (typeof NOZZLE_FLOWS)[number];

/** The flows that are a nozzle of their own kind, with the key of their name. */
export const SPECIAL_NOZZLE_FLOWS: { value: NozzleFlowName; labelKey: string }[] = [
  { value: 'TPU High Flow', labelKey: 'printers.nozzleTpuHighFlow' },
  { value: 'TPU285', labelKey: 'printers.nozzleTpu285' },
  { value: 'E3D High Flow', labelKey: 'printers.nozzleE3dHighFlow' },
];

const normalise = (model: string) => model.toUpperCase().replace(/[^A-Z0-9]/g, '');

// Sold with one nozzle flow only, so there is nothing to choose.
const SINGLE_FLOW_MODELS: ReadonlySet<string> = new Set([
  'A1', 'A1MINI', 'A2L', 'A1M', 'N1', 'N2S', 'N9', 'A04', 'A11', 'A12',
]);
const DUAL_NOZZLE_MODELS: ReadonlySet<string> = new Set([
  'H2D', 'H2DPRO', 'H2C', 'X2D', 'O1D', 'O1E', 'O2D', 'O1C', 'O1C2', 'N6',
]);
// Changes hotends during a print: no one nozzle on the carriage is the job's,
// so the carriage is read as its whole rack (`rackAsNozzle`), and there is no
// side to pick per filament.
const NOZZLE_RACK_MODELS: ReadonlySet<string> = new Set(['H2C', 'O1C', 'O1C2']);

/** Whether a model is sold with both Standard and High Flow nozzles. */
export function hasNozzleFlowChoice(model: string | null | undefined): boolean {
  return !!model && !SINGLE_FLOW_MODELS.has(normalise(model));
}

/** How many extruders the slicer gives the model. */
export function extruderCount(model: string | null | undefined): number {
  return model && DUAL_NOZZLE_MODELS.has(normalise(model)) ? 2 : 1;
}

/** The nozzle size in a profile name ("Bambu Lab P2S 0.8 nozzle"), or null. */
export function profileNozzleDiameter(name: string | null | undefined): string | null {
  const match = /(\d+(?:\.\d+)?)\s*nozzle/i.exec(name ?? '');
  return match ? match[1] : null;
}

function sameSize(a: string | null | undefined, b: string): boolean {
  const x = Number.parseFloat(a ?? '');
  return Number.isFinite(x) && Math.abs(x - Number.parseFloat(b)) < 1e-6;
}

/**
 * Whether the Slice dialog offers a nozzle side per filament (#3814): a
 * dual-nozzle printer whose two nozzles stay on their extruders. A rack
 * (H2C) fetches the nozzle each part needs.
 */
export function hasNozzleSideChoice(model: string | null | undefined): boolean {
  return extruderCount(model) === 2 && !(model && NOZZLE_RACK_MODELS.has(normalise(model)));
}

/** The nozzle sizes a dual-nozzle printer has fitted, by slicer extruder (1 left, 2 right). */
export interface FittedSides {
  printerName: string;
  sizes: Record<1 | 2, string>;
}

/**
 * The fitted sizes of every printer, by name, that reports both: the
 * printers the slice may print on, as the backend reads them to place each
 * filament. Empty on a model without the choice.
 */
export function fittedSides(printers: LoadedSpoolPrinter[], model: string | null | undefined): FittedSides[] {
  if (!hasNozzleSideChoice(model)) return [];
  const out: FittedSides[] = [];
  for (const printer of printers) {
    const size = (id: number) => (printer.nozzles ?? []).find((n) => n.extruder_id === id)?.diameter || null;
    const left = size(1);
    const right = size(0);
    if (left && right) out.push({ printerName: printer.name, sizes: { 1: left, 2: right } });
  }
  return out;
}

/** Whether a printer's nozzle on a side is the profile's size: null when the profile's size is unknown. */
export function sideFits(fitted: FittedSides, side: 1 | 2, diameter: string | null): boolean | null {
  if (diameter == null) return null;
  return sameSize(fitted.sizes[side], diameter);
}

/**
 * The side the nozzle sizes put an Auto filament on: the right when every
 * printer has another size on the left and the profile's on the right, the
 * left when every one has the profile's size there; null when they do not
 * decide it (sizes unknown, printers that disagree), and the backend then
 * keeps the side it plans from the spools.
 */
export function autoSide(fitted: FittedSides[], diameter: string | null): 1 | 2 | null {
  if (fitted.length === 0 || diameter == null) return null;
  if (fitted.every((f) => sideFits(f, 1, diameter) === false && sideFits(f, 2, diameter) === true)) return 2;
  if (fitted.every((f) => sideFits(f, 1, diameter) === true)) return 1;
  return null;
}

/** The side a filament prints from: the one picked, else the one the sizes decide, else the left. */
export function resolvedSide(choice: NozzleSide, fitted: FittedSides[], diameter: string | null): 1 | 2 {
  if (choice !== 0) return choice;
  return autoSide(fitted, diameter) ?? 1;
}

/** The first printer whose nozzle on ``side`` is not the profile's size, or null. */
export function sideMisfit(fitted: FittedSides[], side: 1 | 2, diameter: string | null): FittedSides | null {
  return fitted.find((f) => sideFits(f, side, diameter) === false) ?? null;
}

/** The size on ``side`` when every printer has the same, else null. */
export function sideSize(fitted: FittedSides[], side: 1 | 2): string | null {
  const sizes = new Set(fitted.map((f) => f.sizes[side]));
  return sizes.size === 1 ? [...sizes][0] : null;
}

// The extruder a nozzle rack's carriage is, by MQTT id (H2C).
const RACK_EXTRUDER_ID = 0;

type ReportedNozzle = { diameter: string | null; flow: string | null };

/**
 * A nozzle rack as one nozzle: the profile's size with the flow every rack
 * nozzle of that size shares, or null when none is that size, one does not
 * say, or Standard and High Flow are mixed. Mirrors `rack_flow` in
 * `backend/app/services/nozzle_volume_type.py`.
 */
function rackAsNozzle(rack: ReportedNozzle[], diameter: string | null): ReportedNozzle | null {
  if (diameter == null) return null;
  const flows = new Set(rack.filter((n) => sameSize(n.diameter, diameter)).map((n) => n.flow));
  if (flows.size !== 1) return null;
  const [flow] = [...flows];
  return flow ? { diameter, flow } : null;
}

/**
 * The flows the first printer that can tell reports, one per slicer extruder,
 * with the printer's name; null when none can.
 *
 * `printers` are the online printers of the profile's model, in the order the
 * backend lists them (by name). Slicer extruder 1 of a Bambu dual-nozzle
 * printer is its left nozzle, MQTT extruder id 1; extruder 2 is id 0.
 *
 * `usedSides` are the slicer extruders the slice prints from (#3814), null for
 * every one. Only those need a nozzle of the profile's size that states its
 * flow; another one takes the flow its nozzle reports, or Standard.
 */
export function defaultNozzleFlows(
  printers: LoadedSpoolPrinter[],
  model: string | null | undefined,
  diameter: string | null,
  usedSides: ReadonlySet<number> | null = null,
): { flows: NozzleFlowName[]; printerName: string } | null {
  if (!hasNozzleFlowChoice(model)) return null;
  const isRack = !!model && NOZZLE_RACK_MODELS.has(normalise(model));
  const mqttIds = extruderCount(model) === 2 ? [1, 0] : [0];
  for (const printer of printers) {
    const flows: NozzleFlowName[] = [];
    for (const [index, id] of mqttIds.entries()) {
      // A nozzle rack's carriage (H2C, MQTT 0) prints with whichever rack
      // nozzle a part needs: it stands for the rack, at the profile's size.
      const nozzle =
        isRack && id === RACK_EXTRUDER_ID
          ? rackAsNozzle(printer.rack ?? [], diameter)
          : (printer.nozzles ?? []).find((n) => n.extruder_id === id);
      const flow = NOZZLE_FLOWS.find((f) => f === nozzle?.flow) ?? null;
      if (usedSides != null && !usedSides.has(index + 1)) {
        flows.push(flow ?? 'Standard');
        continue;
      }
      if (!flow) break;
      if (diameter != null && !sameSize(nozzle?.diameter, diameter)) break;
      flows.push(flow);
    }
    if (flows.length === mqttIds.length) return { flows, printerName: printer.name };
  }
  return null;
}
