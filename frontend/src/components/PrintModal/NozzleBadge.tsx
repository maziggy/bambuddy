import { useTranslation } from 'react-i18next';

/**
 * L/R badge for one nozzle of a dual-nozzle printer (0 = right, 1 = left).
 *
 * Shared by the filament row and the slot picker, so the side a filament was
 * sliced for and the side a slot feeds read the same (#4119).
 */
export function NozzleBadge({ nozzleId }: { nozzleId: number }) {
  const { t } = useTranslation();
  return (
    <span
      className="inline-flex items-center justify-center w-3.5 h-3.5 rounded text-[9px] font-bold leading-none bg-bambu-gray/20 text-bambu-gray shrink-0"
      title={nozzleId === 1 ? t('printModal.leftNozzleTooltip') : t('printModal.rightNozzleTooltip')}
    >
      {nozzleId === 1 ? t('printModal.leftNozzle') : t('printModal.rightNozzle')}
    </span>
  );
}
