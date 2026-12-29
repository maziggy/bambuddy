/**
 * #4164: storage locations inside other locations. The Storage tab groups the
 * cards under the location they sit in, and the table's location filter takes
 * in everything below the location picked.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import InventoryPageRouter from '../../pages/InventoryPage';

const BASE = {
  subtype: null, brand: 'eSun', color_name: 'Blue', rgba: '0000FFFF',
  extra_colors: null, effect_type: null, label_weight: 1000, core_weight: 250, core_weight_catalog_id: null,
  weight_used: 400, slicer_filament: null, slicer_filament_name: null, nozzle_temp_min: null,
  nozzle_temp_max: null, note: null, added_full: null, last_used: null, encode_time: null, tag_uid: null,
  tray_uuid: null, data_origin: null, tag_type: null, archived_at: null, created_at: '2025-01-01T00:00:00Z',
  updated_at: '2025-01-01T00:00:00Z', k_profiles: [], cost_per_kg: null, last_scale_weight: null,
  last_weighed_at: null, category: null, low_stock_threshold_pct: null,
  spoolman_id: null, spoolman_filament_id: null,
};

const SPOOLS = [
  { ...BASE, id: 1, material: 'PLA', location_id: 10, storage_location: 'Garage' },
  { ...BASE, id: 2, material: 'PETG', location_id: 11, storage_location: 'Rack 1' },
  { ...BASE, id: 3, material: 'ABS', location_id: 12, storage_location: 'Shelf 2' },
  { ...BASE, id: 4, material: 'TPU', location_id: 13, storage_location: 'Office' },
];

const loc = (id: number, name: string, path: string, parent_id: number | null) => ({
  id, name, path, parent_id, identifier: null, max_spools: null, spool_count: 1, created_at: '', updated_at: '',
});

const LOCATIONS = [
  loc(10, 'Garage', 'Garage', null),
  loc(11, 'Rack 1', 'Garage / Rack 1', 10),
  loc(12, 'Shelf 2', 'Garage / Rack 1 / Shelf 2', 11),
  loc(13, 'Office', 'Office', null),
];

const COLUMNS = JSON.stringify([
  { id: 'material', label: 'Material', visible: true },
  { id: 'storage_location', label: 'Storage', visible: true },
]);

beforeEach(() => {
  vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
    key === 'bambuddy-inventory-columns' ? COLUMNS : null,
  );
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  server.use(
    http.get('/api/v1/inventory/spools', () => HttpResponse.json(SPOOLS)),
    http.get('/api/v1/inventory/locations', () => HttpResponse.json(LOCATIONS)),
  );
});

afterEach(() => {
  vi.mocked(localStorage.getItem).mockReset();
  window.history.pushState({}, '', '/');
});

/** The text of the table's body rows, without the filter dropdowns. */
function rowsText(): string {
  return screen
    .queryAllByRole('row')
    .slice(1)
    .map((row) => row.textContent ?? '')
    .join('\n');
}

describe('Nested storage locations', () => {
  it('groups the Storage tab cards under the location they sit in', async () => {
    window.history.pushState({}, '', '/inventory?tab=storage');
    render(<InventoryPageRouter />);
    await screen.findByTestId('storage-box-10');

    const top = screen.getByTestId('storage-group-top');
    expect(within(top).getByTestId('storage-box-10')).toBeInTheDocument();
    expect(within(top).getByTestId('storage-box-13')).toBeInTheDocument();
    const garage = screen.getByTestId('storage-group-Garage');
    expect(within(garage).getByRole('heading', { name: 'Garage' })).toBeInTheDocument();
    expect(within(garage).getByTestId('storage-box-11')).toHaveTextContent('Rack 1');
    const rack = screen.getByTestId('storage-group-Garage / Rack 1');
    expect(within(rack).getByTestId('storage-box-12')).toHaveTextContent('Shelf 2');
  });

  it('finds a card by the path it sits in', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/inventory?tab=storage');
    render(<InventoryPageRouter />);
    await screen.findByTestId('storage-box-10');
    await user.type(screen.getByPlaceholderText(/search/i), 'Rack 1');
    await waitFor(() => expect(screen.queryByTestId('storage-box-13')).toBeNull());
    expect(screen.getByTestId('storage-box-12')).toBeInTheDocument();
    expect(screen.queryByTestId('storage-box-10')).toBeNull();
  });

  it('offers the Move to targets by path', async () => {
    window.history.pushState({}, '', '/inventory?tab=storage');
    render(<InventoryPageRouter />);
    await screen.findByTestId('storage-box-10');
    const picker = screen.getByRole('combobox', { name: 'Move spool 1 to another location' });
    expect(within(picker).getByRole('option', { name: 'Garage / Rack 1 / Shelf 2' })).toBeInTheDocument();
  });

  it('filters the table by a location and everything inside it', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/inventory');
    render(<InventoryPageRouter />);
    await waitFor(() => expect(rowsText()).toContain('PETG'));
    const chip = screen
      .getAllByRole('combobox')
      .find((el) => within(el).queryByRole('option', { name: 'Garage / Rack 1' }));
    expect(chip).toBeDefined();
    await user.selectOptions(chip!, '11');
    await waitFor(() => expect(rowsText()).not.toMatch(/\bPLA\b/));
    expect(rowsText()).toContain('PETG');
    expect(rowsText()).toContain('ABS');
    expect(rowsText()).not.toContain('TPU');
  });
});
