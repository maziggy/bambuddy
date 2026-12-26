
import type { Printer, SpoolKProfile } from '../../api/client';
import type { LocationWithSlots } from '../../utils/locationLabels';

// Which operation the spool form is performing. Lives here (rather than in
// SpoolFormModal) so validateForm can key off it without a circular import;
// SpoolFormModal re-exports it for existing consumers.
export type SpoolFormMode = 'create' | 'edit' | 'copy';

// Catalog color display type (moved from component)
export interface CatalogDisplayColor {
  name: string;
  hex: string;
  manufacturer?: string;
  material?: string;
  // #1340: a catalog entry can carry a gradient + visual effect. When the user
  // picks the entry, we copy these onto the spool's color metadata — the bug
  // was that they were never propagated past the API layer.
  extra_colors?: string | null;
  effect_type?: string | null;
  // Catalog hex incl. alpha (RRGGBBAA) for ordering: `hex` has the alpha stripped,
  // which would hide a Clear entry from the colour sort.
  sortHex?: string;
}

// Form data structure
export interface SpoolFormData {
  material: string;
  subtype: string;
  brand: string;
  color_name: string;
  rgba: string;
  // #1154: extra gradient stops + visual effect. Stored as the canonical
  // server form ("ec984c,6cd4bc,..." — no `#`, lowercase). Empty string means
  // solid (the default).
  extra_colors: string;
  effect_type: string;
  label_weight: number;
  core_weight: number;
  core_weight_catalog_id: number | null;
  weight_used: number;
  slicer_filament: string;
  note: string;
  cost_per_kg: number | null;
  // User-defined category + per-spool low-stock threshold override (#729).
  category: string;
  low_stock_threshold_pct: number | null;
  // Internal material / article number (#2870) — the purchasing identifier
  // shared by all spools of the same product. Free text.
  material_number: string;
  location_id: number | null;
  // Last drying (#2863), as a datetime-local value in the browser's time zone.
  // Empty means never dried. Only shown and sent when editing.
  last_dried_at: string;
  // When set the spool is linked to a specific Spoolman filament catalog entry;
  // the backend skips find_or_create_filament() and uses this ID directly.
  spoolman_filament_id: number | null;
}

export const defaultFormData: SpoolFormData = {
  material: '',
  subtype: '',
  brand: '',
  color_name: '',
  rgba: '808080FF',
  extra_colors: '',
  effect_type: '',
  label_weight: 1000,
  core_weight: 250,
  core_weight_catalog_id: null,
  weight_used: 0,
  slicer_filament: '',
  note: '',
  cost_per_kg: null,
  category: '',
  low_stock_threshold_pct: null,
  material_number: '',
  location_id: null,
  last_dried_at: '',
  spoolman_filament_id: null,
};

// The optional nozzle temperature range of a spool (#3769). Kept apart from
// SpoolFormData: what it holds matters less than where it came from, because
// only a range the user typed or picked a preset for is sent on save. One the
// dialog merely loaded from the spool is left out of an edit (#3768).
//   none   -- empty, nothing to send
//   own    -- loaded from the spool being edited or copied
//   typed  -- the user changed it
//   preset -- filled in from the chosen slicer preset ("from preset")
export type NozzleTempSource = 'none' | 'own' | 'typed' | 'preset';

export interface NozzleTemps {
  // Input text, so a half-typed number is not rounded away.
  min: string;
  max: string;
  source: NozzleTempSource;
}

export const emptyNozzleTemps: NozzleTemps = { min: '', max: '', source: 'none' };

// Printer with calibrations type
export interface PrinterWithCalibrations {
  printer: Printer & { connected?: boolean };
  calibrations: CalibrationProfile[];
  // Nozzle hardware as the printer reports it, kept so the Printers tab can
  // list a model's installed diameters. Read as a SET of diameters only --
  // never indexed by extruder, because which array position belongs to which
  // extruder is unsettled between the two MQTT parsers. Optional: callers that
  // predate the Printers tab (SpoolBuddy's write-tag page) do not supply it.
  nozzles?: { nozzle_diameter?: string; nozzle_type?: string }[];
}

// One spool's chosen preset for a printer model, as the Printers tab holds it
// before it is saved. `name` is kept alongside the code so the row can be
// rendered without re-searching the preset list.
export interface PresetChoice {
  code: string;
  name: string;
}

// Calibration profile from printer status
export interface CalibrationProfile {
  cali_idx: number;
  filament_id: string;
  setting_id: string;
  name: string;
  k_value: number;
  n_coef: number;
  extruder_id?: number | null;
  nozzle_diameter?: string;
  // The nozzle this profile was filed under, e.g. "HH00-0.4" (high flow) or
  // "HS00-0.4" (standard). Empty on printers that declare none -- an X1C sends
  // none at all -- which means "unknown", never Standard. See utils/nozzleFlow.
  nozzle_id?: string;
  // On a printer with a hotend rack, the hotend the profile is filed under:
  // 16 + its rack position. Absent everywhere else.
  nozzle_pos?: number | null;
}

// Printers tab props. `modelPresets` is keyed by `presetKey(model, diameter)`
// and holds only the models the user has overridden -- an absent entry is
// "inherit the spool's own preset", which is exactly what the backend cascade
// does with a missing row. `selectedProfiles` is keyed by hotend
// (`printerId:extruder:diameter`), one K profile per hotend by construction.
export interface PrinterProfilesSectionProps {
  formData: SpoolFormData;
  printersWithCalibrations: PrinterWithCalibrations[];
  filamentOptions: FilamentOption[];
  modelPresets: Map<string, PresetChoice>;
  setModelPresets: React.Dispatch<React.SetStateAction<Map<string, PresetChoice>>>;
  selectedProfiles: Map<string, CalibrationProfile>;
  setSelectedProfiles: React.Dispatch<React.SetStateAction<Map<string, CalibrationProfile>>>;
  // Which row of the model list is open. A group id (see ModelGroup), not a
  // model name: a printer that has not reported its model still gets a row.
  selectedGroupId: string;
  setSelectedGroupId: (groupId: string) => void;
  // Backend printer-model registry ("Bambu Lab X1 Carbon" -> "X1C"), used to
  // read the model out of a preset name so each model is offered only the
  // presets that belong to it. Undefined until the query resolves, which just
  // means no filtering yet rather than an empty list.
  printerModels?: Record<string, string>;
  // True while the printers are still being asked for their calibration
  // tables. Distinguishes "no printers" from "not answered yet": the fetch is
  // several MQTT round trips per machine, so the gap is seconds, not a frame.
  isLoading?: boolean;
}

// Where a filament option came from. Shown as a badge beside the name, using
// the same wording and colours as the Configure AMS Slot modal, so "which of
// my four preset sources is this?" reads the same everywhere in the app.
export type FilamentOptionSource = 'cloud' | 'orca_cloud' | 'local' | 'builtin';

// Filament option from presets
export interface FilamentOption {
  code: string;
  name: string;
  displayName: string;
  isCustom: boolean;
  allCodes: string[];
  source: FilamentOptionSource;
  // Imported presets only: the slicer's own list of printer presets this one
  // is for ("Bambu Lab A1 0.2 nozzle"). Decides which model and nozzle rows of
  // the spool's Printers tab offer it (#3731).
  compatiblePrinters?: string[];
}

// Color preset
export interface ColorPreset {
  name: string;
  hex: string;
}

// Section props base
export interface SectionProps {
  formData: SpoolFormData;
  updateField: <K extends keyof SpoolFormData>(key: K, value: SpoolFormData[K]) => void;
}

// Filament section props
export interface FilamentSectionProps extends SectionProps {
  cloudAuthenticated: boolean;
  loadingCloudPresets: boolean;
  presetInputValue: string;
  setPresetInputValue: (value: string) => void;
  selectedPresetOption?: FilamentOption;
  filamentOptions: FilamentOption[];
  availableBrands: string[];
  availableMaterials: string[];
  // Brands/materials the catalog and slicer presets know to pair with the other
  // field's current value (#1905). These sort to the top under a "Suggested"
  // heading — they are never used to hide the rest, because doing so made
  // legitimate combinations (Elegoo ASA) look impossible to enter.
  suggestedBrands: string[];
  suggestedMaterials: string[];
  splitPresetProductLine?: boolean;
  quickAdd: boolean;
  // Whether preset/brand/subtype are mandatory for this submission — see
  // validateForm. Drives the " *" markers so the form never advertises a
  // requirement it won't enforce (#1905).
  detailsRequired: boolean;
  // Show the Quantity field: quick-add mode and copy mode.
  showQuantity: boolean;
  quantity: number;
  onQuantityChange: (value: number) => void;
  errors?: Partial<Record<keyof SpoolFormData, string>>;
  // Optional nozzle temperature range (#3769). Left out in Spoolman mode, where
  // the range is a single temperature on the filament.
  nozzleTemps?: NozzleTemps;
  onNozzleTempsChange?: (min: string, max: string) => void;
  // Why the range cannot be saved (see readNozzleTemps); shown under the field.
  nozzleTempsError?: 'nozzleTempIncomplete' | 'nozzleTempInvalid' | null;
}

// Color section props
export interface ColorSectionProps extends SectionProps {
  recentColors: ColorPreset[];
  onColorUsed: (color: ColorPreset) => void;
  catalogColors: {
    manufacturer: string;
    color_name: string;
    hex_color: string;
    material: string | null;
    extra_colors?: string | null;
    effect_type?: string | null;
  }[];
}

// Additional section props
/** A storage location as offered in the spool form's picker. */
export type SpoolFormLocation = LocationWithSlots;

export interface AdditionalSectionProps extends SectionProps {
  spoolCatalog: { id: number; name: string; weight: number }[];
  currencySymbol: string;
  // Categories already used on other spools — drives the category autocomplete
  // datalist so users naturally re-use existing names instead of creating
  // near-duplicates ("Production" vs "production" vs "prod"). #729
  availableCategories: string[];
  // Material numbers already used on other spools — same autocomplete idea
  // as availableCategories, for the internal article number (#2870).
  availableMaterialNumbers: string[];
  // Global low-stock threshold (%); shown as placeholder on the per-spool
  // override input so users see what they're overriding. #729
  globalLowStockThreshold: number;
  availableLocations?: SpoolFormLocation[];
  /** Max. spools is optional (null = no limit). */
  onCreateLocation?: (name: string, maxSpools: number | null) => Promise<SpoolFormLocation | null>;
  /** Location the spool is saved in (edit mode). It already sits there, so the
   *  free-slot count of that location does not take it into account. */
  savedLocationId?: number | null;
  // When true the "Last dried" field is shown. Edit mode only: a new spool
  // has no drying record to correct (#2863).
  showLastDried?: boolean;
  // Chosen brand: empty spools named after it are listed first (#3619).
  brand?: string;
  // Colour catalog: tells which product lines / manufacturer the brand goes by, so spool
  // names of those are suggested too (#3619). Optional; without it only the brand matches.
  catalogColors?: ColorSectionProps['catalogColors'];
  // When true the material number input is hidden: in Spoolman mode the
  // number is Spoolman's filament-level article_number, maintained in
  // Spoolman itself and shown read-only in the list (#2870).
  spoolmanMode?: boolean;
}

// PA Profile section props
export interface PAProfileSectionProps {
  formData: SpoolFormData;
  printersWithCalibrations: PrinterWithCalibrations[];
  selectedProfiles: Set<string>;
  setSelectedProfiles: React.Dispatch<React.SetStateAction<Set<string>>>;
  expandedPrinters: Set<string>;
  setExpandedPrinters: React.Dispatch<React.SetStateAction<Set<string>>>;
}

// Fields that are prefilled by SpoolmanFilamentPicker. A manual edit to any of
// these breaks the Spoolman catalog link (clears spoolman_filament_id).
// Defined at module scope to avoid stale-closure issues if handlers are memoised.
export const SPOOLMAN_LINKED_FIELDS = new Set<keyof SpoolFormData>([
  'material',
  'subtype',
  'brand',
  'rgba',
  'color_name',
  'label_weight',
]);

// Validation result
export interface ValidationResult {
  isValid: boolean;
  errors: Partial<Record<keyof SpoolFormData, string>>;
}

export function validateForm(
  formData: SpoolFormData,
  quickAdd = false,
  spoolmanMode = false,
  mode: SpoolFormMode = 'create',
): ValidationResult {
  const errors: Partial<Record<keyof SpoolFormData, string>> = {};

  // Quick-add and Spoolman mode only require material (unless a catalog entry
  // is pre-selected). Edit and copy relax the same way (#1905): the spool
  // already exists, and a row created by quick-add, CSV import or an RFID scan
  // has no preset/brand/subtype — demanding them here blocked every later edit,
  // even one that only changed the storage location. The backend only ever
  // required material (SpoolCreate/SpoolUpdate in schemas/spool.py).
  if (quickAdd || spoolmanMode || mode !== 'create') {
    if (!formData.material && !formData.spoolman_filament_id) {
      errors.material = 'Material is required';
    }
    return {
      isValid: Object.keys(errors).length === 0,
      errors,
    };
  }

  if (!formData.slicer_filament) {
    errors.slicer_filament = 'Slicer preset is required';
  }

  if (!formData.material) {
    errors.material = 'Material is required';
  }

  if (!formData.brand) {
    errors.brand = 'Brand is required';
  }

  if (!formData.subtype) {
    errors.subtype = 'Subtype is required';
  }

  return {
    isValid: Object.keys(errors).length === 0,
    errors,
  };
}

// Existing K-profile for a spool (from saved data)
export interface SavedKProfile extends SpoolKProfile {
  printer_serial?: string;
}
