/**
 * The filament types an AMS slot can carry, as the backend knows them
 * (`backend/app/utils/filament_types.py`, `_PRINTER_TYPES`; a test keeps the
 * two lists equal).
 *
 * The Configure AMS Slot dialog read a preset's type from its name with a
 * short list of base materials and a `\b` match, and a hyphen is a word
 * boundary: "Eryone PETG-CF Matte" went to the slot as PETG, and a job sliced
 * for PETG-CF waited for that filament forever (#4006).
 */
export const PRINTER_FILAMENT_TYPES: readonly string[] = [
  'PLA-AERO', 'ASA-AERO',
  'PAHT-CF', 'PA12-CF', 'PETG-CF',
  'PPS-CF', 'PPS-GF', 'PPA-CF', 'PPA-GF', 'PLA-CF', 'PLA-GF', 'PA6-CF', 'PA6-GF',
  'ABS-GF', 'ASA-CF', 'ASA-GF', 'PET-CF', 'PC-ABS',
  'PA-CF', 'PC-CF', 'PP-CF', 'PP-GF', 'PE-CF',
  'PLA-S', 'ABS-S', 'PA-S',
  'PCTG', 'PETG', 'BVOH', 'HIPS', 'PEEK',
  'PLA', 'PHA', 'ABS', 'ASA', 'TPU', 'PVA', 'PPS', 'EVA', 'PEI',
  'PC', 'PA', 'PP', 'PE',
];

/** Names that are a type by another name (the backend's `_TYPE_ALIASES`). */
const TYPE_ALIASES: Record<string, string> = { NYLON: 'PA' };

// Longest first, so "PETG-CF" is found before the "PETG" inside it; stable,
// so the order above still decides ties of one length.
const LONGEST_FIRST = [...PRINTER_FILAMENT_TYPES, ...Object.keys(TYPE_ALIASES)].sort((a, b) => b.length - a.length);

/** Whether a material name is a slot type exactly. */
export function isPrinterFilamentType(material: string): boolean {
  return PRINTER_FILAMENT_TYPES.includes(material.toUpperCase());
}

/**
 * The first slot type named in `text`, with where it stands for splitting
 * brand from variant. Longest names first, so "PETG-CF" is found before the
 * "PETG" inside it; a name counts only with no letter or digit beside it, so
 * "PA" is not found in "PA6". A hyphen may follow ("eSUN PLA-Matte" is PLA).
 */
export function findPrinterFilamentType(text: string): { type: string; index: number; length: number } | null {
  const upper = text.toUpperCase();
  // A hyphenated type written with a space is still that type, as in the
  // backend: "Bambu PLA Aero" is PLA-AERO. Adjacent words only, and only when
  // the join is a type exactly.
  const words = [...upper.matchAll(/[A-Z0-9+-]+/g)];
  for (let i = 0; i + 1 < words.length; i++) {
    const joined = `${words[i][0]}-${words[i + 1][0]}`;
    if (PRINTER_FILAMENT_TYPES.includes(joined)) {
      const index = words[i].index!;
      return { type: joined, index, length: words[i + 1].index! + words[i + 1][0].length - index };
    }
  }
  for (const name of LONGEST_FIRST) {
    // No lookbehind: the browser baseline (Safari 16.0) lacks it. The names
    // hold letters, digits and hyphens only, so they need no escaping.
    const match = new RegExp(`(^|[^A-Z0-9])${name}(?![A-Z0-9])`).exec(upper);
    if (match) {
      return { type: TYPE_ALIASES[name] ?? name, index: match.index + match[1].length, length: name.length };
    }
  }
  return null;
}
