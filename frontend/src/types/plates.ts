export interface PlateFilament {
  slot_id: number;
  type: string;
  color: string;
  // The slicer preset (GFA01, ...); names the product line for colour names
  tray_info_idx?: string;
  used_grams: number;
  used_meters: number;
  // True when this AMS slot is consumed by the picked plate. False
  // means the slot is configured project-wide but the picked plate
  // doesn't paint with it. Sliced 3MFs (.gcode.3mf) report only used
  // filaments — the field is true for every entry. Unsliced project
  // files report ALL project slots; SliceModal disables the unused
  // rows so the user only interacts with the dropdowns that matter,
  // while the backend still passes the complete list to the slicer
  // CLI to prevent silent fallback to embedded defaults.
  used_in_plate?: boolean;
}

// A mixed filament slot (#3901): Bambu Studio's color mixing prints it by
// alternating thin layers of the physical filaments in `components` (1-based
// slot ids). Never a slot to load or map. `ratios` holds one share per
// component, empty when the file gives no usable set; `gradient` is the first
// component's share at the bottom and the top of a Z gradient.
export interface MixedFilament {
  slot_id: number;
  type: string;
  color: string;
  components: number[];
  ratios: number[];
  gradient: { start: number; end: number } | null;
  /** False when the plate prints nothing with this mix (#3919). */
  used_in_plate?: boolean;
}

export interface PlateMetadata {
  index: number;
  name: string | null;
  objects: string[];
  object_count?: number;
  has_thumbnail: boolean;
  thumbnail_url: string | null;
  print_time_seconds: number | null;
  filament_used_grams: number | null;
  filaments: PlateFilament[];
  // The mixes this plate prints, apart from `filaments` (#3901).
  mixed_filaments?: MixedFilament[];
  // Per-plate build plate type so multi-plate prints can show the right
  // plate at scheduling time (#1281). Falls back to null for older 3MFs
  // that don't carry curr_bed_type in slice_info.config.
  bed_type?: string | null;
}

// Printer / process preset names the source 3MF was prepared with, read from
// its project_settings.config. Used by the SliceModal to default its printer
// and process dropdowns (#1325). Null / absent when the file carries no
// embedded slicer config (STL, plain model 3MF, parse failure).
// The bed the 3MF was prepared for, in mm, from its printable_area and
// printable_height (#3813). Null when the file does not say; viewers then
// keep their 256 mm default.
export interface BuildVolume {
  x: number;
  y: number;
  z: number;
}

interface EmbeddedPresets {
  embedded_printer?: string | null;
  embedded_process?: string | null;
  // Process settings the designer changed away from the stock preset, read
  // from the 3MF's own `different_settings_to_system` (#2622). Offered in the
  // SliceModal so a re-slice for another printer can carry them instead of
  // losing them to the picked process profile. Empty for STL, OrcaSlicer
  // files, and older exports that predate the field.
  design_overrides?: DesignOverride[];
  // Per filament slot of the file, the filament settings its designer changed
  // from the system preset (#3878), as `{setting: value}`. Only the settings
  // the Slice dialog sets, and only for the slot that changed them; the
  // dialog's "Use the file's filament settings" carries them.
  design_filament_setting_overrides?: Record<string, string>[];
  build_volume?: BuildVolume | null;
}

// One process setting the designer deviated on. `printer_coupled` marks the
// values that only make sense on the machine they were tuned for (speeds,
// accelerations, prime-tower geometry) — offered, but never pre-selected.
// `preset_defining` marks the ones that *are* the picked process preset —
// layer height and first layer height — which must not be carried over an
// explicit preset pick without the user asking. Also offered, never
// pre-selected.
export interface DesignOverride {
  key: string;
  value: unknown;
  printer_coupled: boolean;
  preset_defining: boolean;
}

export interface ArchivePlatesResponse extends EmbeddedPresets {
  archive_id: number;
  filename: string;
  plates: PlateMetadata[];
  is_multi_plate: boolean;
  has_gcode?: boolean;
  /** The project defines a mixed-color filament on some plate (#3919). */
  has_mixed_filaments?: boolean;
}

export interface LibraryFilePlatesResponse extends EmbeddedPresets {
  file_id: number;
  filename: string;
  plates: PlateMetadata[];
  is_multi_plate: boolean;
  /** The project defines a mixed-color filament on some plate (#3919). */
  has_mixed_filaments?: boolean;
}

export interface ViewerPlateSelectionState {
  selected_plate_id: number | null;
}

export interface PlateAssignment {
  object_id: string;
  plate_id: number | null;
}
