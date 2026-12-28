import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';

import {
  SHOPPING_LIST_QUERY,
  materialDemandApi,
  warehouseShoppingHandoffApi,
  type MaterialDemandLine,
  type MaterialDemandOrigin,
} from '../../api/procurement';
import { warehouseQuantity } from '../warehouse/warehouseGoodsCopy';
import { warehouseUnit } from '../warehouse/warehouseTableValues';
import { Button, Checkbox, Modal } from '../ui';

const COPY_KEY = 'orders.runtimeDomain.materialDemand';

export function MaterialDemandDialog({
  origin,
  originId,
  originNumber,
  canUpdate,
  onClose,
}: {
  origin: MaterialDemandOrigin;
  originId: number;
  originNumber: string;
  canUpdate: boolean;
  onClose: () => void;
}) {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage ?? i18n.language;
  const text = (key: string) => t(`${COPY_KEY}.${key}`);
  const client = useQueryClient();
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const report = useQuery({
    queryKey: ['material-demand', origin, originId],
    queryFn: () =>
      origin === 'offer' ? materialDemandApi.forOffer(originId) : materialDemandApi.forOrder(originId),
  });
  const handoff = useMutation({
    mutationFn: (sourceKeys: string[]) => warehouseShoppingHandoffApi.handoff(origin, originId, sourceKeys),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: SHOPPING_LIST_QUERY });
    },
  });

  const lines = report.data?.lines ?? [];
  const transferable = lines.filter((line) => line.transferable && Number(line.shortage_quantity) > 0);
  const isSelected = (line: MaterialDemandLine) => selected[line.source_key] ?? true;
  const chosen = transferable.filter(isSelected).map((line) => line.source_key);
  const amount = (value: string) => warehouseQuantity(value, locale);

  return (
    <Modal
      open
      title={`${text('title')} · ${originNumber}`}
      closeLabel={t('common.close')}
      onClose={onClose}
      footer={
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link
            to="/warehouse/reorder"
            className="text-sm font-medium text-accent-foreground hover:underline"
          >
            {text('openShoppingList')}
          </Link>
          <div className="flex items-center gap-2">
            <Button variant="secondary" onClick={onClose}>
              {t('common.close')}
            </Button>
            {canUpdate && transferable.length > 0 && (
              <Button
                disabled={chosen.length === 0 || handoff.isPending}
                onClick={() => handoff.mutate(chosen)}
              >
                {text('handoff')}
              </Button>
            )}
          </div>
        </div>
      }
    >
      <div className="space-y-3 text-sm text-table-secondary">
        {report.isPending && <p role="status">{t('common.loading')}</p>}
        {report.isError && (
          <div role="alert" className="flex items-center gap-2">
            <span>{text('loadError')}</span>
            <Button variant="ghost" onClick={() => void report.refetch()}>
              {t('common.retry')}
            </Button>
          </div>
        )}
        {handoff.isError && <p role="alert">{handoff.error.message}</p>}
        {handoff.isSuccess && <p role="status">{text('handoffSuccess')}</p>}
        {report.data && transferable.length === 0 && <p>{text('noShortage')}</p>}
        {lines.length > 0 && (
          <table className="w-full text-sm">
            <thead className="text-left text-xs uppercase tracking-wide text-table-secondary">
              <tr>
                <th scope="col" className="pb-2">{text('position')}</th>
                <th scope="col" className="pb-2 text-right">{text('required')}</th>
                <th scope="col" className="pb-2 text-right">{text('covered')}</th>
                <th scope="col" className="pb-2 text-right">{text('shortage')}</th>
                {canUpdate && transferable.length > 0 && <th scope="col" className="pb-2" />}
              </tr>
            </thead>
            <tbody>
              {lines.map((line) => {
                const short = Number(line.shortage_quantity) > 0;
                const selectable = line.transferable && short;
                return (
                  <tr key={line.source_key} className="border-t border-bambu-dark-tertiary">
                    <td className="py-2 pr-3">
                      <span className="wrap-break-word text-white">{line.description || line.source_key}</span>
                      <span className="ml-2 text-xs text-table-secondary">
                        {warehouseUnit(line.unit_code, t('common.unitShortPiece'))}
                      </span>
                    </td>
                    <td className="py-2 text-right tabular-nums">{amount(line.required_quantity)}</td>
                    <td className="py-2 text-right tabular-nums">{amount(line.covered_quantity)}</td>
                    <td className={`py-2 text-right tabular-nums ${short ? 'font-semibold text-amber-500' : ''}`}>
                      {amount(line.shortage_quantity)}
                    </td>
                    {canUpdate && transferable.length > 0 && (
                      <td className="py-2 pl-3 text-right">
                        {selectable && (
                          <Checkbox
                            checked={isSelected(line)}
                            onCheckedChange={(checked) =>
                              setSelected((current) => ({ ...current, [line.source_key]: checked }))
                            }
                            ariaLabel={`${text('handoff')} · ${line.description || line.source_key}`}
                          />
                        )}
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </Modal>
  );
}
