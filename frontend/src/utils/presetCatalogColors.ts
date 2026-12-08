// The colour catalogue entries offered as "<preset> colors" when a slot is
// configured: the selected preset's manufacturer and material.

import type { ColorCatalogEntry } from '../api/client';

export function catalogColorsForPreset(
  catalog: ColorCatalogEntry[],
  fullName: string,
  brand: string,
): ColorCatalogEntry[] {
  // The catalog uses the variant as part of the material field (e.g., material="PLA Metal")
  const materialVariant = fullName
    .replace(/^(Bambu\s*(Lab)?|eSUN|Polymaker|Overture|Sunlu|Hatchbox)\s*/i, '')
    .trim()
    .toUpperCase();
  const upperBrand = brand.toUpperCase();

  const fromBrand = catalog.filter(entry => {
    if (!upperBrand) return true;
    const entryManufacturer = entry.manufacturer.toUpperCase();
    // Fuzzy match: "Bambu" matches "Bambu Lab", etc.
    return entryManufacturer.includes(upperBrand) || upperBrand.includes(entryManufacturer);
  });

  // A material named exactly wins. The loose match is only for presets whose
  // material the catalogue doesn't name: one material often contains another
  // ("TPU 95A" / "TPU 95A HF", "PLA Silk" / "PLA Silk+"), so matching both
  // lists every colour of the pair twice (#3915). A colour saved without a
  // material fits any of the brand's presets, so it stays either way.
  const exact = fromBrand.filter(entry => {
    const entryMaterial = (entry.material || '').toUpperCase();
    return entryMaterial === materialVariant || entryMaterial === '';
  });
  if (exact.some(entry => entry.material)) return exact;

  return fromBrand.filter(entry => {
    const entryMaterial = (entry.material || '').toUpperCase();
    return entryMaterial.includes(materialVariant) || materialVariant.includes(entryMaterial);
  });
}
