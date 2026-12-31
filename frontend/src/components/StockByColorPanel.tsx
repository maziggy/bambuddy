import { useTranslation } from 'react-i18next';
import { X } from 'lucide-react';
import { FilamentSwatch } from './FilamentSwatch';
import type { ColorStock } from '../utils/inventoryGrouping';
import { formatNumber } from '../utils/number';

function formatStock(g: number): string {
  return g >= 1000 ? `${formatNumber(g / 1000, 1)} kg` : `${Math.round(g)} g`;
}

/** What is left of each material, subtype and colour (#3284). */
export function StockByColorPanel({ rows, onClose }: { rows: ColorStock[]; onClose: () => void }) {
  const { t } = useTranslation();

  return (
    <section className="bg-bambu-dark-secondary rounded-lg p-4" aria-labelledby="stock-by-color-title">
      <div className="flex items-center justify-between gap-2 mb-3">
        <h2 id="stock-by-color-title" className="text-sm font-semibold text-white">
          {t('inventory.stockByColor.title')}
        </h2>
        <button
          type="button"
          onClick={onClose}
          aria-label={t('common.close')}
          className="p-1 rounded text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary transition-colors"
        >
          <X className="w-4 h-4" />
        </button>
      </div>
      {rows.length === 0 ? (
        <p className="text-sm text-bambu-gray">{t('inventory.stockByColor.empty')}</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-bambu-gray text-left">
                <th className="py-1.5 pr-4 font-medium">{t('inventory.stockByColor.material')}</th>
                <th className="py-1.5 pr-4 font-medium">{t('inventory.stockByColor.color')}</th>
                <th className="py-1.5 pr-4 font-medium text-right">{t('inventory.stockByColor.spools')}</th>
                <th className="py-1.5 font-medium text-right">{t('inventory.stockByColor.remaining')}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.key} className="border-t border-bambu-dark-tertiary" data-testid="stock-by-color-row">
                  <td className="py-1.5 pr-4 text-white whitespace-nowrap">
                    {[row.material || t('common.unknown'), row.subtype].filter(Boolean).join(' ')}
                  </td>
                  <td className="py-1.5 pr-4">
                    <span
                      className="inline-flex items-center gap-2 text-bambu-gray"
                      title={row.brands.length ? t('inventory.stockByColor.brands', { brands: row.brands.join(', ') }) : undefined}
                    >
                      <FilamentSwatch
                        rgba={row.sample.rgba}
                        extraColors={row.sample.extra_colors}
                        effectType={row.sample.effect_type}
                        effectSize="table"
                        subtype={row.sample.subtype}
                      />
                      {row.colorName || '-'}
                    </span>
                  </td>
                  <td className="py-1.5 pr-4 text-right text-bambu-gray">{row.spools}</td>
                  <td className="py-1.5 text-right text-white font-medium whitespace-nowrap">{formatStock(row.remaining)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
