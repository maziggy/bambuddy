import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  materialDemandApi,
  warehouseShoppingHandoffApi,
  type MaterialDemandReport,
  type ShoppingListHandoffResult,
} from '../../api/procurement';
import i18n from '../../i18n';
import { MaterialDemandDialog } from '../../components/orders/MaterialDemandDialog';

const report: MaterialDemandReport = {
  origin: 'offer',
  origin_id: 4,
  origin_number: 'OFFER-4',
  checked_at: '2026-12-22T00:00:00Z',
  lines: [
    {
      source_key: 'plate:plate-one',
      description: 'Plate 1',
      resource_kind: 'filament',
      small_part_id: null,
      unit_code: 'GRM',
      required_quantity: '120',
      covered_quantity: '120',
      shortage_quantity: '0',
      transferable: false,
    },
    {
      source_key: 'small-part:1:0',
      description: 'M3 screw',
      resource_kind: 'small_part',
      small_part_id: 1,
      unit_code: 'C62',
      required_quantity: '12',
      covered_quantity: '10',
      shortage_quantity: '2',
      transferable: true,
    },
  ],
};

const handoffResult: ShoppingListHandoffResult = {
  items: [],
  demands: [],
  skipped: [],
};

function mount(ui: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<MemoryRouter><QueryClientProvider client={client}>{ui}</QueryClientProvider></MemoryRouter>);
}

describe('MaterialDemandDialog', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('en');
  });

  afterEach(() => vi.restoreAllMocks());

  it('shows requirement, coverage and shortage per line and hands the shortage to the shopping list', async () => {
    const demand = vi.spyOn(materialDemandApi, 'forOffer').mockResolvedValue(report);
    const handoff = vi.spyOn(warehouseShoppingHandoffApi, 'handoff').mockResolvedValue(handoffResult);
    const user = userEvent.setup();
    mount(
      <MaterialDemandDialog
        origin="offer"
        originId={4}
        originNumber="OFFER-4"
        canUpdate
        onClose={() => {}}
      />,
    );

    const dialog = await screen.findByRole('dialog', { name: 'Material demand · OFFER-4' });
    expect(await within(dialog).findByText('M3 screw')).toBeInTheDocument();
    expect(within(dialog).getByText('Plate 1')).toBeInTheDocument();
    expect(within(dialog).getByText('g')).toBeInTheDocument();
    expect(within(dialog).getByText('12')).toBeInTheDocument();
    expect(within(dialog).getByText('10')).toBeInTheDocument();
    expect(demand).toHaveBeenCalledWith(4);

    await user.click(within(dialog).getByRole('button', { name: 'Add the shortage to the shopping list' }));
    await waitFor(() => expect(handoff).toHaveBeenCalledWith('offer', 4, ['small-part:1:0']));
    expect(await within(dialog).findByRole('status')).toHaveTextContent(
      'The shortage was added to the shopping list.',
    );
  });

  it('hides write controls for readers without inventory update permission', async () => {
    vi.spyOn(materialDemandApi, 'forOrder').mockResolvedValue({ ...report, origin: 'order' });
    mount(
      <MaterialDemandDialog
        origin="order"
        originId={8}
        originNumber="ORDER-8"
        canUpdate={false}
        onClose={() => {}}
      />,
    );

    const dialog = await screen.findByRole('dialog', { name: 'Material demand · ORDER-8' });
    expect(await within(dialog).findByText('M3 screw')).toBeInTheDocument();
    expect(
      within(dialog).queryByRole('button', { name: 'Add the shortage to the shopping list' }),
    ).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('reports a load error with a retry control', async () => {
    vi.spyOn(materialDemandApi, 'forOffer').mockRejectedValueOnce(new Error('offline'));
    const demand = vi.spyOn(materialDemandApi, 'forOffer').mockResolvedValue(report);
    mount(
      <MaterialDemandDialog
        origin="offer"
        originId={4}
        originNumber="OFFER-4"
        canUpdate
        onClose={() => {}}
      />,
    );

    const dialog = await screen.findByRole('dialog', { name: 'Material demand · OFFER-4' });
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'The material demand could not be loaded.',
    );
    await userEvent.setup().click(within(dialog).getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(demand).toHaveBeenCalledTimes(2));
  });
});
