import { useState, useRef, useEffect, useMemo } from 'react';
import { Scale } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useToast } from '../../contexts/ToastContext';
import { toDateTimeLocalValue } from '../../utils/date';
import { locationLabelWithFreeSlots } from '../../utils/locationLabels';
import type { AdditionalSectionProps } from './types';
import { splitSuggested, brandSuggestedNames } from './utils';
import { GroupHeading } from './GroupHeading';
import { brandAliases as findBrandAliases } from './catalogColors';

const NO_ALIASES: string[] = [];

function SpoolWeightPicker({
  catalog,
  value,
  onChange,
  catalogId,
  onCatalogIdChange,
  brand = '',
  brandAliases = NO_ALIASES,
}: {
  catalog: { id: number; name: string; weight: number }[];
  value: number;
  onChange: (weight: number) => void;
  catalogId: number | null;
  onCatalogIdChange: (id: number | null) => void;
  // Optional: entries named after this brand are listed first (#3619).
  brand?: string;
  // Other names of the brand in the colour catalog, matched like the brand itself.
  brandAliases?: string[];
}) {
  const { t } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  const [search, setSearch] = useState('');
  const dropdownRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const handleClick = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClick);
    return () => document.removeEventListener('mousedown', handleClick);
  }, []);

  // When value changes, auto-select if there's only one matching entry or keep selection if it still matches
  useEffect(() => {
    // If no catalog loaded yet, skip matching logic
    if (catalog.length === 0) {
      return;
    }

    const matches = catalog.filter(e => e.weight === value);

    // If currently selected entry still matches the weight, keep it selected
    if (catalogId) {
      const selected = catalog.find(e => e.id === catalogId);
      if (selected && selected.weight === value) {
        return; // Keep current selection
      }
    }

    // If exactly one match, auto-select it
    if (matches.length === 1) {
      onCatalogIdChange(matches[0].id);
    } else if (matches.length === 0) {
      // No matches, clear selection to prevent stale catalog ID
      if (catalogId !== null) {
        onCatalogIdChange(null);
      }
    }
    // If multiple matches, don't auto-select - let user choose
  }, [value, catalog, catalogId, onCatalogIdChange]);

  const filtered = useMemo(() => {
    if (!search) return catalog;
    const s = search.toLowerCase();
    return catalog.filter(e =>
      e.name.toLowerCase().includes(s) ||
      e.weight.toString().includes(s),
    );
  }, [catalog, search]);

  // Empty spools of the chosen brand first; nothing is hidden (#3619).
  const groups = useMemo(
    () => splitSuggested(filtered, brandSuggestedNames(filtered.map(e => e.name), brand, brandAliases), e => e.name),
    [filtered, brand, brandAliases],
  );

  // Find all entries matching the current weight
  const matchingEntries = useMemo(() => {
    return catalog.filter(e => e.weight === value);
  }, [catalog, value]);

  // Display value: show catalog name if selected by ID, otherwise show first match
  const displayValue = useMemo(() => {
    if (isOpen) return search;

    // If a catalog ID is explicitly selected, use that
    if (catalogId) {
      const entry = catalog.find(e => e.id === catalogId);
      if (entry) return entry.name;
    }

    // Otherwise, show the first matching entry as a suggestion
    if (matchingEntries.length > 0) {
      return matchingEntries[0].name;
    }

    // Leave empty if there are no matches
    return '';
  }, [isOpen, search, catalogId, catalog, matchingEntries]);

  const renderEntry = (entry: { id: number; name: string; weight: number }) => (
    <button
      key={entry.id}
      type="button"
      className={`w-full px-3 py-2 text-left text-sm hover:bg-bambu-dark-tertiary flex justify-between items-center ${
        (catalogId ? entry.id === catalogId : entry.weight === value)
          ? 'bg-bambu-green/10 text-bambu-green'
          : 'text-white'
      }`}
      onClick={() => {
        onCatalogIdChange(entry.id);
        onChange(entry.weight);
        setIsOpen(false);
        setSearch('');
      }}
    >
      <span className="truncate">{entry.name}</span>
      <span className="font-mono text-xs text-bambu-gray ml-2 shrink-0">{entry.weight}g</span>
    </button>
  );

  return (
    <div>
      <label className="block text-sm font-medium text-bambu-gray mb-1">
        <span className="flex items-center gap-2">
          <Scale className="w-3.5 h-3.5 text-bambu-gray" />
          {t('inventory.coreWeight')}
        </span>
      </label>
      <div className="flex gap-2 items-center">
        <div className="flex-1 min-w-0 relative" ref={dropdownRef}>
          <input
            ref={inputRef}
            type="text"
            className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
            placeholder={t('inventory.searchSpoolWeight')}
            value={displayValue}
            onFocus={() => {
              setIsOpen(true);
              setSearch('');
            }}
            onChange={(e) => {
              setSearch(e.target.value);
              setIsOpen(true);
            }}
          />
          {isOpen && (
            <div className="absolute z-50 w-full mt-1 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-lg max-h-64 overflow-y-auto">
              {filtered.length === 0 ? (
                <div className="px-3 py-2 text-sm text-bambu-gray">{t('inventory.noResults')}</div>
              ) : (
                <>
                  {groups.top.length > 0 && (
                    <>
                      <GroupHeading label={t('inventory.suggestedOptions')} />
                      {groups.top.map(renderEntry)}
                    </>
                  )}
                  {groups.rest.length > 0 && (
                    <>
                      {groups.top.length > 0 && <GroupHeading label={t('inventory.allOptions')} />}
                      {groups.rest.map(renderEntry)}
                    </>
                  )}
                </>
              )}
            </div>
          )}
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <input
            type="number"
            className="w-16 px-2 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm text-center font-mono focus:outline-none focus:border-bambu-green"
            value={value}
            min={0}
            max={2000}
            onChange={(e) => {
              const val = parseInt(e.target.value);
              if (!isNaN(val) && val >= 0) onChange(val);
            }}
          />
          <span className="text-bambu-gray text-sm">g</span>
        </div>
      </div>
    </div>
  );
}

/** Empty = no limit (null); a whole number 1-1000 = that limit; anything else = undefined (invalid). */
function parseMaxSpools(raw: string): number | null | undefined {
  const trimmed = raw.trim();
  if (trimmed === '') return null;
  const n = Number(trimmed);
  return Number.isInteger(n) && n >= 1 && n <= 1000 ? n : undefined;
}

export function AdditionalSection({
  formData,
  updateField,
  spoolCatalog,
  currencySymbol,
  availableCategories,
  availableMaterialNumbers,
  availableLocations = [],
  onCreateLocation,
  savedLocationId = null,
  globalLowStockThreshold,
  spoolmanMode = false,
  showLastDried = false,
  brand,
  catalogColors,
}: AdditionalSectionProps) {
  const { t } = useTranslation();
  // Product lines / manufacturer the catalog knows the brand by (#3619).
  const aliases = useMemo(() => findBrandAliases(catalogColors ?? [], brand), [catalogColors, brand]);
  const { showToast } = useToast();
  const [measuredInput, setMeasuredInput] = useState('');
  const [isMeasuredFocused, setIsMeasuredFocused] = useState(false);
  const [remainingInput, setRemainingInput] = useState('');
  const [isRemainingFocused, setIsRemainingFocused] = useState(false);
  const [newLocationName, setNewLocationName] = useState('');
  const [creatingLocation, setCreatingLocation] = useState(false);
  const [newLocationMax, setNewLocationMax] = useState('');

  const remainingWeight = Math.max(0, formData.label_weight - formData.weight_used);
  const measuredDefault = formData.core_weight + remainingWeight;

  useEffect(() => {
    if (!isMeasuredFocused) {
      setMeasuredInput(String(measuredDefault));
    }
  }, [isMeasuredFocused, measuredDefault]);

  useEffect(() => {
    if (!isRemainingFocused) {
      setRemainingInput(String(remainingWeight));
    }
  }, [isRemainingFocused, remainingWeight]);

  return (
    // Two columns from sm up. These are all short single-value fields, and at
    // the form's width one per row left most of each row empty and pushed the
    // rest below the fold. The two that stay full width earn it: the spool
    // catalogue picker carries a long product name beside its own number
    // input, and the note is a textarea.
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-4">
      {/* Empty Spool Weight. Shown in Spoolman mode too: Spoolman keeps a
          per-spool spool_weight that overrides the filament type's, and it is
          the tare every weigh-in subtracts (#2908). */}
      <div className="sm:col-span-2">
        <SpoolWeightPicker
          catalog={spoolCatalog}
          value={formData.core_weight}
          onChange={(weight) => updateField('core_weight', weight)}
          catalogId={formData.core_weight_catalog_id}
          onCatalogIdChange={(id) => updateField('core_weight_catalog_id', id)}
          brand={brand}
          brandAliases={aliases}
        />
      </div>

      {/* Current Weight (remaining filament) */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1">{t('inventory.currentWeight')}</label>
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <input
              type="number"
              value={remainingInput}
              min={0}
              max={formData.label_weight}
              onFocus={() => setIsRemainingFocused(true)}
              onChange={(e) => {
                setRemainingInput(e.target.value);
              }}
              onBlur={() => {
                setIsRemainingFocused(false);
                const raw = remainingInput.trim();
                const remaining = Number(raw);
                if (!raw || !Number.isFinite(remaining) || remaining < 0 || remaining > formData.label_weight) {
                  setRemainingInput(String(remainingWeight));
                  return;
                }
                const rounded = Math.round(remaining);
                updateField('weight_used', Math.max(0, formData.label_weight - rounded));
                setRemainingInput(String(rounded));
              }}
              className="w-full px-3 py-2 pr-7 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
            />
            <span className="absolute right-2 top-1/2 -translate-y-1/2 text-xs text-bambu-gray">g</span>
          </div>
          <span className="text-xs text-bambu-gray shrink-0">/ {formData.label_weight}g</span>
        </div>
      </div>

      {/* Measured Weight (empty spool + remaining filament) */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1">{t('inventory.measuredWeight')}</label>
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <input
              type="number"
              value={measuredInput}
              min={0}
              onFocus={() => setIsMeasuredFocused(true)}
              onChange={(e) => {
                setMeasuredInput(e.target.value);
              }}
              onBlur={() => {
                setIsMeasuredFocused(false);
                const raw = measuredInput.trim();
                const measured = Number(raw);
                const minAllowed = formData.core_weight;
                const maxAllowed = formData.core_weight + formData.label_weight;

                if (!raw || !Number.isFinite(measured) || measured < minAllowed || measured > maxAllowed) {
                  showToast(t('inventory.measuredWeightError', { min: minAllowed, max: maxAllowed }), 'error');
                  setMeasuredInput(String(measuredDefault));
                  return;
                }

                const rounded = Math.round(measured);
                const remaining = Math.max(0, Math.min(formData.label_weight, rounded - formData.core_weight));
                updateField('weight_used', Math.max(0, formData.label_weight - remaining));
                setMeasuredInput(String(rounded));
              }}
              className="w-full px-3 py-2 pr-7 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
            />
            <span className="absolute right-2 top-1/2 -translate-y-1/2 text-xs text-bambu-gray">g</span>
          </div>
          <span className="text-xs text-bambu-gray shrink-0">/ {formData.core_weight + formData.label_weight}g</span>
        </div>
      </div>

      {/* Cost per kg */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1">{t('inventory.costPerKg', 'Cost per kg')}</label>
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <span className="absolute left-3 top-1/2 -translate-y-1/2 text-bambu-gray text-sm pointer-events-none">{currencySymbol}</span>
            <input
              type="number"
              value={formData.cost_per_kg ?? ''}
              min={0}
              step={0.01}
              placeholder="0.00"
              onChange={(e) => {
                const value = e.target.value === '' ? null : parseFloat(e.target.value);
                updateField('cost_per_kg', value);
              }}
              style={{ paddingLeft: `${Math.max(2, currencySymbol.length * 0.6 + 1)}rem` }}
              className="w-full py-2 pr-3 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
            />
          </div>
        </div>
      </div>

      {/* Material number (#2870). Hidden in Spoolman mode: there the number
          is Spoolman's filament-level article_number, maintained in Spoolman
          itself and surfaced read-only in the list. */}
      {!spoolmanMode && (
        <div>
          <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="spool-material-number">
            {t('inventory.materialNumber')}
          </label>
          <input
            id="spool-material-number"
            type="text"
            list="spool-material-number-options"
            className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
            placeholder={t('inventory.materialNumberPlaceholder')}
            value={formData.material_number}
            maxLength={64}
            onChange={(e) => updateField('material_number', e.target.value)}
          />
          {availableMaterialNumbers.length > 0 && (
            <datalist id="spool-material-number-options">
              {availableMaterialNumbers.map((n) => <option key={n} value={n} />)}
            </datalist>
          )}
          <p className="text-xs text-bambu-gray mt-1">{t('inventory.materialNumberHelp')}</p>
        </div>
      )}

      {/* Category (#729) */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="spool-category">
          {t('inventory.category')}
        </label>
        <input
          id="spool-category"
          type="text"
          list="spool-category-options"
          className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
          placeholder={t('inventory.categoryPlaceholder')}
          value={formData.category}
          maxLength={50}
          onChange={(e) => updateField('category', e.target.value)}
        />
        {availableCategories.length > 0 && (
          <datalist id="spool-category-options">
            {availableCategories.map((c) => <option key={c} value={c} />)}
          </datalist>
        )}
      </div>

      {/* Per-spool low-stock threshold override (#729) */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="spool-low-stock-threshold">
          {t('inventory.lowStockThresholdOverride')}
        </label>
        <div className="flex items-center gap-2">
          <div className="relative flex-1">
            <input
              id="spool-low-stock-threshold"
              type="number"
              className="w-full px-3 py-2 pr-8 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
              placeholder={String(globalLowStockThreshold)}
              value={formData.low_stock_threshold_pct ?? ''}
              min={1}
              max={99}
              step={1}
              onChange={(e) => {
                const raw = e.target.value;
                if (raw === '') {
                  updateField('low_stock_threshold_pct', null);
                  return;
                }
                const n = Number(raw);
                if (Number.isFinite(n)) {
                  updateField('low_stock_threshold_pct', Math.min(99, Math.max(1, Math.round(n))));
                }
              }}
            />
            <span className="absolute right-3 top-1/2 -translate-y-1/2 text-xs text-bambu-gray pointer-events-none">%</span>
          </div>
        </div>
        <p className="text-xs text-bambu-gray mt-1">
          {t('inventory.lowStockThresholdOverrideHelp', { global: globalLowStockThreshold })}
        </p>
      </div>

      {/* Storage Location */}
      <div>
        <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="spool-storage-location">
          {t('inventory.storageLocation')}
        </label>
        <select
          id="spool-storage-location"
          className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
          value={formData.location_id ?? ''}
          onChange={(e) => {
            const raw = e.target.value;
            if (!raw) {
              updateField('location_id', null);
              return;
            }
            const id = Number(raw);
            updateField('location_id', id);
          }}
        >
          <option value="">{t('inventory.storageLocationNone')}</option>
          {availableLocations.map((loc) => (
            <option key={loc.id} value={loc.id}>{locationLabelWithFreeSlots(loc, savedLocationId, t)}</option>
          ))}
        </select>
        {onCreateLocation && (
          <div className="mt-2 flex gap-2">
            <input
              type="text"
              maxLength={255}
              className="flex-1 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
              placeholder={t('locations.createPlaceholder')}
              value={newLocationName}
              onChange={(e) => setNewLocationName(e.target.value)}
            />
            <input
              type="number"
              min={1}
              max={1000}
              step={1}
              aria-label={t('locations.maxSpools')}
              title={t('locations.maxSpoolsHint')}
              className="w-28 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green"
              placeholder={t('locations.maxSpools')}
              value={newLocationMax}
              onChange={(e) => setNewLocationMax(e.target.value)}
            />
            <button
              type="button"
              className="px-3 py-2 text-sm rounded-lg bg-bambu-dark-tertiary text-white hover:bg-bambu-gray-dark disabled:opacity-50"
              disabled={!newLocationName.trim() || creatingLocation || parseMaxSpools(newLocationMax) === undefined}
              onClick={async () => {
                const trimmed = newLocationName.trim();
                const maxSpools = parseMaxSpools(newLocationMax);
                if (!trimmed || !onCreateLocation || maxSpools === undefined) return;
                setCreatingLocation(true);
                try {
                  const created = await onCreateLocation(trimmed, maxSpools);
                  if (created) {
                    updateField('location_id', created.id);
                    setNewLocationName('');
                    setNewLocationMax('');
                  }
                } finally {
                  setCreatingLocation(false);
                }
              }}
            >
              {t('locations.addShort')}
            </button>
          </div>
        )}
      </div>

      {/* Last dried (#2863). Stamped by AMS drying runs; set here for a
          spool dried in an external dryer. */}
      {showLastDried && (
        <div>
          <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="spool-last-dried">
            {t('inventory.lastDried')}
          </label>
          <div className="flex gap-2">
            <input
              id="spool-last-dried"
              type="datetime-local"
              className="flex-1 min-w-0 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
              value={formData.last_dried_at}
              onChange={(e) => updateField('last_dried_at', e.target.value)}
            />
            <button
              type="button"
              className="px-3 py-2 text-sm rounded-lg bg-bambu-dark-tertiary text-white hover:bg-bambu-gray-dark"
              onClick={() => updateField('last_dried_at', toDateTimeLocalValue(new Date()))}
            >
              {t('inventory.lastDriedNow')}
            </button>
          </div>
          <p className="text-xs text-bambu-gray mt-1">{t('inventory.lastDriedHelp')}</p>
        </div>
      )}

      {/* Note */}
      <div className="sm:col-span-2">
        <label className="block text-sm font-medium text-bambu-gray mb-1">{t('inventory.note')}</label>
        <textarea
          className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm placeholder:text-bambu-gray/50 focus:outline-none focus:border-bambu-green resize-none min-h-[80px]"
          placeholder={t('inventory.notePlaceholder')}
          value={formData.note}
          onChange={(e) => updateField('note', e.target.value)}
        />
      </div>
    </div>
  );
}
