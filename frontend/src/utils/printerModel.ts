// Map SSDP model codes to display names
export function mapModelCode(ssdpModel: string | null): string {
  if (!ssdpModel) return '';
  const modelMap: Record<string, string> = {
    // H2 Series
    'O1D': 'H2D',
    'O1E': 'H2D Pro',
    'O2D': 'H2D Pro',
    'O1C': 'H2C',
    'O1C2': 'H2C',
    'O1S': 'H2S',
    // H3 Series (model_id in BambuStudio's "Bambu Lab H3C.json")
    'N10': 'H3C',
    // P3 Series (model_id in BambuStudio's "Bambu Lab P3C.json", #3737)
    'N11': 'P3C',
    // X1 Series
    'BL-P001': 'X1C',
    'BL-P002': 'X1',
    'BL-P003': 'X1E',
    'C13': 'X1E',
    // X2 Series
    'N6': 'X2D',
    // A2 Series
    'N9': 'A2L',
    // P Series. A real P1P 3MF carries C11 next to "Bambu Lab P1P"; the
    // backend's PRINTER_MODEL_ID_MAP and the virtual printer use the same codes.
    'C11': 'P1P',
    'C12': 'P1S',
    'N7': 'P2S',
    // A1 Series
    'N2S': 'A1',
    'N1': 'A1 Mini',
    'A11': 'A1',
    'A12': 'A1 Mini',
    'A04': 'A1 Mini',
    // Direct matches
    'X1C': 'X1C',
    'X1': 'X1',
    'X1E': 'X1E',
    'X2D': 'X2D',
    'P1S': 'P1S',
    'P1P': 'P1P',
    'P2S': 'P2S',
    'A1': 'A1',
    'A1 Mini': 'A1 Mini',
    'A2L': 'A2L',
    'H2D': 'H2D',
    'H2D Pro': 'H2D Pro',
    'H2C': 'H2C',
    'H2S': 'H2S',
    'H3C': 'H3C',
    'P3C': 'P3C',
  };
  return modelMap[ssdpModel] || ssdpModel;
}

// Printers Bambu Studio offers nozzle offset calibration for: the two-nozzle
// printers and the H3C / P3C, whose hotends come from a rack (#3886). Must
// match NOZZLE_OFFSET_CALI_MODELS in backend utils/printer_models.py.
const NOZZLE_OFFSET_CALI_MODELS = new Set(['H2D', 'H2DPRO', 'O1D', 'O1E', 'O2D', 'H2C', 'O1C', 'O1C2', 'X2D', 'N6', 'H3C', 'N10', 'P3C', 'N11']);

/** Whether a print on `model` (or a printer reporting two nozzles) takes the nozzle offset calibration choice. */
export function supportsNozzleOffsetCali(model: string | null | undefined, nozzleCount?: number | null): boolean {
  if (nozzleCount === 2) return true;
  return !!model && NOZZLE_OFFSET_CALI_MODELS.has(model.toUpperCase().replace(/[\s-]/g, ''));
}
