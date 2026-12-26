import { useTranslation } from 'react-i18next';
import type { CostCenterSummary } from '../../api/client';

interface CostCenterSelectProps {
  costCenters: CostCenterSummary[];
  // The edited job's center when it isn't in costCenters: the editor may not
  // bill it, but the job stays on it unless they pick another (#4026).
  itemCostCenter?: { id: number; name: string } | null;
  selectedCostCenterId: number | null;
  onChange: (costCenterId: number | null) => void;
}

export function CostCenterSelect({
  costCenters,
  itemCostCenter = null,
  selectedCostCenterId,
  onChange,
}: CostCenterSelectProps) {
  const { t } = useTranslation();

  if (costCenters.length === 0 && itemCostCenter == null) return null;
  const selectedCostCenter = costCenters.find((center) => center.id === selectedCostCenterId);

  return (
    <div className="space-y-1">
      <label htmlFor="printCostCenter" className="text-sm text-bambu-gray">
        {t('printModal.costCenter', 'Cost center')}
      </label>
      <select
        id="printCostCenter"
        value={selectedCostCenterId ?? ''}
        onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}
        className="w-full px-3 py-2 text-sm bg-bambu-dark border border-bambu-dark-tertiary rounded text-white focus:outline-none focus:ring-1 focus:ring-bambu-green"
      >
        {selectedCostCenterId == null && (
          <option value="" disabled>
            {t('finance.selectCostCenter')}
          </option>
        )}
        {itemCostCenter && <option value={itemCostCenter.id}>{itemCostCenter.name}</option>}
        {costCenters.map((center) => (
          <option key={center.id} value={center.id}>
            {center.name}{center.is_private ? ` (${t('printModal.personalDefault', 'Personal')})` : ''}
          </option>
        ))}
      </select>
      {selectedCostCenter?.budget_mode === 'none' && (
        <p className="text-xs text-bambu-gray">
          {t('printModal.unlimitedNoBudget', 'Unlimited – no budget limit is set.')}
        </p>
      )}
    </div>
  );
}
