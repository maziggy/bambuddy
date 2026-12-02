import { useTranslation } from 'react-i18next';
import type { FilamentParts } from '../api/client';
import { FILAMENT_PART_STYLES, PART_ORDER, formatGrams, formatShare } from '../utils/filamentSplit';

function PartGlyph({ part }: { part: keyof FilamentParts }) {
  const { color, glyph } = FILAMENT_PART_STYLES[part];
  return (
    <span
      aria-hidden="true"
      className="inline-flex items-center justify-center w-5 h-5 shrink-0 rounded text-[11px] leading-none text-gray-900"
      style={{ backgroundColor: color }}
    >
      {glyph}
    </span>
  );
}

function usePartLabels(): Record<keyof FilamentParts, string> {
  const { t } = useTranslation();
  return {
    model: t('filamentSplit.model'),
    support: t('filamentSplit.support'),
    prime_tower: t('filamentSplit.primeTower'),
    purges: t('filamentSplit.purges'),
    brim_skirt: t('filamentSplit.brimSkirt'),
    prime_line: t('filamentSplit.primeLine'),
  };
}

/**
 * The split of one print, or of many added up: a bar of the parts, then each
 * part with its grams and share, then what does not end up in the part.
 */
export function FilamentBreakdown({ parts, totalGrams, wasteGrams }: { parts: FilamentParts; totalGrams: number; wasteGrams: number }) {
  const { t } = useTranslation();
  const labels = usePartLabels();
  const summary = PART_ORDER.map((part) => `${labels[part]} ${formatGrams(parts[part])}`).join(', ');

  return (
    <div className="space-y-3" data-testid="filament-breakdown">
      <div
        role="img"
        aria-label={t('filamentSplit.chartLabel', { summary })}
        className="flex h-3 w-full overflow-hidden rounded-full bg-bambu-dark"
      >
        {totalGrams > 0 &&
          PART_ORDER.filter((part) => parts[part] > 0).map((part) => (
            <span
              key={part}
              className="h-full"
              style={{ width: `${(parts[part] / totalGrams) * 100}%`, backgroundColor: FILAMENT_PART_STYLES[part].color }}
            />
          ))}
      </div>
      <dl className="grid grid-cols-[1fr_auto_auto] items-center gap-x-3 gap-y-1.5 text-sm">
        {PART_ORDER.map((part) => (
          <div key={part} className="contents" data-testid={`filament-part-${part}`}>
            <dt className="flex items-center gap-2 min-w-0 text-bambu-gray-light">
              <PartGlyph part={part} />
              <span className="truncate">{labels[part]}</span>
            </dt>
            <dd className="text-white text-right tabular-nums">{formatGrams(parts[part])}</dd>
            <dd className="text-bambu-gray text-right tabular-nums w-12">{formatShare(parts[part], totalGrams)}</dd>
          </div>
        ))}
      </dl>
      <p className="text-sm text-white font-medium" data-testid="filament-not-in-part">
        {t('filamentSplit.notInPart', { grams: formatGrams(wasteGrams), percent: formatShare(wasteGrams, totalGrams) })}
      </p>
    </div>
  );
}
