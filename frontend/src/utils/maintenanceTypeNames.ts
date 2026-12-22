// The default maintenance tasks are stored by their English name, which is
// also how the backend recognises them, so the name stays as it is and is
// translated here (#4052). Keep in step with DEFAULT_MAINTENANCE_TYPES and
// MODEL_MAINTENANCE_TYPES in backend/app/api/routes/maintenance.py; a backend
// test checks that every default name is listed.
const SYSTEM_TYPE_KEYS: Record<string, string> = {
  'Clean Carbon Rods': 'cleanCarbonRods',
  'Lubricate Steel Rods': 'lubricateSteelRods',
  'Clean Steel Rods': 'cleanSteelRods',
  'Lubricate Linear Rails': 'lubricateLinearRails',
  'Clean Linear Rails': 'cleanLinearRails',
  'Clean Nozzle/Hotend': 'cleanNozzleHotend',
  'Check Belt Tension': 'checkBeltTension',
  'Clean Build Plate': 'cleanBuildPlate',
  'Check PTFE Tube': 'checkPtfeTube',
  'Lubricate X/Y Rails (H3C)': 'h3cLubricateXyRails',
  'Grease Z Screws (H3C)': 'h3cGreaseZScrews',
  'Oil XY Idler Pulleys (H3C)': 'h3cOilXyIdlerPulleys',
  'Grease Toolhead (H3C)': 'h3cGreaseToolhead',
  'Oil SwapTek Rack (H3C)': 'h3cOilSwapTekRack',
  'Clean Hotends (H3C)': 'h3cCleanHotends',
  'Clean Extruder Wheel (H3C)': 'h3cCleanExtruderWheel',
  'Clean Cameras (H3C)': 'h3cCleanCameras',
  'Clean Fans (H3C)': 'h3cCleanFans',
  'Replace Air Filter (H3C)': 'h3cReplaceAirFilter',
  'Check Filament Tubes (H3C)': 'h3cCheckFilamentTubes',
  'AMS 3H: Check Desiccant': 'ams3hCheckDesiccant',
  'AMS 3H: Inlets & Gears': 'ams3hInletsGears',
  'AMS 3H: Clean Dryer Fans': 'ams3hCleanDryerFans',
};

/** The name of a maintenance task in the UI language; a custom task keeps its own name. */
export function maintenanceTypeLabel(
  name: string,
  t: (key: string, options: { defaultValue: string }) => string,
): string {
  const key = SYSTEM_TYPE_KEYS[name];
  return key ? t(`maintenance.systemTypes.${key}`, { defaultValue: name }) : name;
}
