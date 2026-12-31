import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2 } from 'lucide-react';
import { api } from '../api/client';
import { formatNumber } from '../utils/number';

// Consumption, cost and stock grouped by the purchase-source supplier
// (#2988) — "how much did we run through supplier X" straight from the
// recorded usage history, archived spools included.

interface SupplierStatsProps {
  currency: string;
  // The dashboard timeframe, the same one every other widget on that page
  // honours. It scopes consumption and cost; stock is point-in-time.
  dateFrom?: string;
  dateTo?: string;
}

function formatGrams(g: number): string {
  if (Math.abs(g) >= 1000) return `${formatNumber(g / 1000, 2)} kg`;
  return `${Math.round(g)} g`;
}

export function SupplierStats({ currency, dateFrom, dateTo }: SupplierStatsProps) {
  const { t } = useTranslation();
  const { data, isLoading, isError } = useQuery({
    queryKey: ['supplier-stats', dateFrom ?? 'all', dateTo ?? 'all'],
    queryFn: () => api.getSupplierStats(dateFrom, dateTo),
  });

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-8">
        <Loader2 className="w-6 h-6 text-bambu-green animate-spin" />
      </div>
    );
  }

  // A failed request is not an empty inventory: reporting a 403 or a 500 as
  // "you have not assigned any" tells the user they have not done something
  // they have.
  if (isError) {
    return (
      <p className="flex items-center gap-2 text-sm text-red-400 py-4">
        <AlertTriangle className="w-4 h-4" />
        {t('stats.suppliers.error')}
      </p>
    );
  }

  if (!data || data.length === 0) {
    return <p className="text-sm text-bambu-gray py-4">{t('stats.suppliers.empty')}</p>;
  }

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-xs text-bambu-gray border-b border-bambu-dark-tertiary">
            <th className="py-2 pr-4 font-medium">{t('stats.suppliers.supplier')}</th>
            <th className="py-2 pr-4 font-medium text-right">{t('stats.suppliers.spools')}</th>
            <th className="py-2 pr-4 font-medium text-right">{t('stats.suppliers.remaining')}</th>
            <th className="py-2 pr-4 font-medium text-right">{t('stats.suppliers.consumed')}</th>
            <th className="py-2 font-medium text-right">{t('stats.suppliers.cost')}</th>
          </tr>
        </thead>
        <tbody>
          {data.map((row) => (
            <tr key={row.supplier_id} className="border-b border-bambu-dark-tertiary/50 last:border-b-0">
              <td className="py-2 pr-4 text-white font-medium">{row.supplier_name}</td>
              <td className="py-2 pr-4 text-bambu-gray text-right">{row.spool_count}</td>
              <td className="py-2 pr-4 text-bambu-gray text-right">{formatGrams(row.remaining_g)}</td>
              <td className="py-2 pr-4 text-bambu-gray text-right">{formatGrams(row.consumed_g)}</td>
              <td className="py-2 text-bambu-gray text-right">
                {currency} {formatNumber(row.cost, 2)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
