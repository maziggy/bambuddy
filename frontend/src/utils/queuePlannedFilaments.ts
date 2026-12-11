import { getColorName } from './colors';
import { productLineOf } from '../components/PrintModal/useFilamentLabels';
import type { PrintQueueItem } from '../api/client';
import type { PlateMetadata } from '../types/plates';

/** One filament a queued job is set to use, before any AMS slot is known. */
export interface PlannedFilament {
  slotId: number;
  type: string;
  color: string;
  colorName: string;
}

type Overrides = PrintQueueItem['filament_overrides'];
type Variant = NonNullable<PrintQueueItem['variants']>[number];

/**
 * The filaments a plate of a sliced file is set to use, with the queue's
 * overrides applied (#3132).
 *
 * Plate metadata says which 3MF slots the plate consumes; an override replaces
 * only its own slot, so a multi-colour job can mix the slice's colours and the
 * ones picked in the print dialog. Without plate metadata (still loading, or
 * an old source) the overrides alone are the user's intention. ``null`` when
 * neither says anything.
 */
export function plannedQueueFilaments(
  plateId: number | null,
  overrides: Overrides,
  plates: PlateMetadata[],
  filamentNameByIdx: Record<string, string> = {},
): PlannedFilament[] | null {
  const selectedPlate = plateId != null ? plates.find((plate) => plate.index === plateId) : plates[0];

  if (selectedPlate) {
    const bySlot = new Map((overrides ?? []).map((override) => [override.slot_id, override]));
    return selectedPlate.filaments
      // A plate lists the filaments it uses, a support filament the slicer
      // weighs at 0.00 g among them (#3939).
      .filter((filament) => filament.used_in_plate !== false)
      .map((filament) => {
        const override = bySlot.get(filament.slot_id);
        const color = override?.color ?? filament.color;
        const type = override?.type ?? filament.type;
        // An override is another filament: the plate's preset is not its own.
        const productLine = override
          ? productLineOf(override.tray_info_idx, override.type, filamentNameByIdx)
          : productLineOf(filament.tray_info_idx, filament.type, filamentNameByIdx);
        return {
          slotId: filament.slot_id,
          type,
          color,
          colorName: override?.color_name?.trim() || getColorName(color, productLine),
        };
      });
  }

  if (overrides?.length) {
    return overrides.map((override) => ({
      slotId: override.slot_id,
      type: override.type,
      color: override.color,
      colorName:
        override.color_name?.trim() ||
        getColorName(override.color, productLineOf(override.tray_info_idx, override.type, filamentNameByIdx)),
    }));
  }

  return null;
}

/** What one alternative of a cross-model job (#671) prints: its plate and its filaments (#3846). */
export interface VariantPlan {
  model: string;
  /** The plate's name, or ``null`` for a file with one plate or no plate chosen. */
  plateLabel: string | null;
  filaments: PlannedFilament[];
}

/** The plate label of ``plateId`` in a file's plate list, as the queue card names a plate. */
export function plateLabelOf(
  platesData: { is_multi_plate: boolean; plates: PlateMetadata[] } | undefined,
  plateId: number | null | undefined,
  plateNumber: (index: number) => string,
): string | null {
  if (!platesData?.is_multi_plate || plateId == null) return null;
  return platesData.plates.find((plate) => plate.index === plateId)?.name || plateNumber(plateId);
}

/** Each alternative's plan, from its own plate list (``undefined`` while it loads). */
export function variantPlans(
  variants: Variant[],
  platesByVariant: Array<{ is_multi_plate: boolean; plates: PlateMetadata[] } | undefined>,
  plateNumber: (index: number) => string,
  filamentNameByIdx: Record<string, string> = {},
): VariantPlan[] {
  return variants.map((variant, i) => {
    const platesData = platesByVariant[i];
    return {
      model: variant.target_model,
      plateLabel: plateLabelOf(platesData, variant.plate_id, plateNumber),
      filaments:
        plannedQueueFilaments(
          variant.plate_id ?? null,
          variant.filament_overrides ?? null,
          platesData?.plates ?? [],
          filamentNameByIdx,
        ) ?? [],
    };
  });
}

/**
 * Whether every alternative prints the same plate in the same filaments, so
 * one label says it for all of them. Compared by type and colour per slot,
 * the way the card shows them.
 */
export function plansAgree(plans: VariantPlan[]): boolean {
  const key = (plan: VariantPlan) =>
    JSON.stringify([
      plan.plateLabel,
      plan.filaments.map((f) => [f.slotId, f.type.toUpperCase(), f.color.toUpperCase().slice(0, 6)]),
    ]);
  return plans.every((plan) => key(plan) === key(plans[0]));
}
