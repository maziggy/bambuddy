/**
 * The Storage tab of the inventory: one card per location with its spools and
 * free slots, the "Move to" picker, and the links that open the tab on a location.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { setAuthToken } from '../../api/client';
import { render } from '../utils';
import { server } from '../mocks/server';
import InventoryPageRouter from '../../pages/InventoryPage';

// Keep the real DndContext but expose its props, so a drag can be finished from the test:
// jsdom has no layout, which the pointer and keyboard sensors need to find a target.
let dndProps: any = null;
vi.mock('@dnd-kit/core', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@dnd-kit/core')>();
  const React = await import('react');
  return {
    ...actual,
    DndContext: (props: any) => {
      dndProps = props;
      return React.createElement(actual.DndContext, props);
    },
  };
});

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
  { ...BASE, id: 1, material: 'PLA', location_id: 10, storage_location: 'Drybox 1' },
  { ...BASE, id: 2, material: 'PETG', location_id: 10, storage_location: 'Drybox 1' },
  { ...BASE, id: 3, material: 'ABS', location_id: null, storage_location: 'Old shelf' },
  { ...BASE, id: 4, material: 'TPU', location_id: 10, storage_location: 'Drybox 1', archived_at: '2026-01-01T00:00:00Z' },
];

const LOCATIONS = [
  { id: 10, name: 'Drybox 1', identifier: null, max_spools: 4, spool_count: 2, created_at: '', updated_at: '' },
  { id: 11, name: 'Shelf A', identifier: null, max_spools: null, spool_count: 0, created_at: '', updated_at: '' },
  { id: 12, name: 'Big rack', identifier: null, max_spools: 100, spool_count: 0, created_at: '', updated_at: '' },
];

const COLUMNS = JSON.stringify([
  { id: 'material', label: 'Material', visible: true },
  { id: 'storage_location', label: 'Storage', visible: true },
]);

let patched: { id: string; body: unknown } | null;
let spoolmanPatched: { id: string; body: unknown } | null;

beforeEach(() => {
  patched = null;
  spoolmanPatched = null;
  vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
    key === 'bambuddy-inventory-columns' ? COLUMNS : null,
  );
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  server.use(
    http.get('/api/v1/inventory/spools', () => HttpResponse.json(SPOOLS)),
    http.get('/api/v1/inventory/locations', () => HttpResponse.json(LOCATIONS)),
    http.patch('/api/v1/inventory/spools/:id', async ({ params, request }) => {
      patched = { id: String(params.id), body: await request.json() };
      return HttpResponse.json(SPOOLS[0]);
    }),
  );
});

afterEach(() => {
  vi.mocked(localStorage.getItem).mockReset();
  window.history.pushState({}, '', '/');
});

async function openStorageTab() {
  window.history.pushState({}, '', '/inventory?tab=storage');
  render(<InventoryPageRouter />);
  return screen.findByTestId('storage-box-10');
}

describe('InventoryPage — Storage tab', () => {
  it('opens from the tab bar and leaves the table behind', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);
    await user.click(await screen.findByRole('tab', { name: 'Storage' }));
    await screen.findByTestId('storage-box-10');
    expect(screen.queryAllByRole('columnheader')).toHaveLength(0);
    expect(window.location.search).toBe('?tab=storage');
  });

  it('shows a card per location with fill level, free slots and spools without archived ones', async () => {
    const box = await openStorageTab();
    expect(within(box).getByText('2 / 4')).toBeInTheDocument();
    expect(within(box).getAllByTestId('storage-free-slot')).toHaveLength(2);
    expect(within(box).queryByText(/TPU/)).toBeNull();
    expect(screen.getByTestId('storage-box-11')).toHaveTextContent('No spools here yet');
    expect(screen.getByTestId('storage-box-0')).toHaveTextContent('ABS');
  });

  it('counts the free slots it does not draw', async () => {
    await openStorageTab();
    const slots = within(screen.getByTestId('storage-box-12')).getAllByTestId('storage-free-slot');
    expect(slots).toHaveLength(12);
    expect(slots[11]).toHaveTextContent('+88');
  });

  it('moves a spool with the Move to picker', async () => {
    const user = userEvent.setup();
    await openStorageTab();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Move spool 2 to another location' }), '11');
    await waitFor(() => expect(patched).toEqual({ id: '2', body: { location_id: 11 } }));
  });

  it('clears the location with "No location"', async () => {
    const user = userEvent.setup();
    await openStorageTab();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Move spool 1 to another location' }), 'none');
    await waitFor(() => expect(patched).toEqual({ id: '1', body: { location_id: null } }));
  });

  it('works on the Spoolman inventory', async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () =>
        HttpResponse.json({ spoolman_enabled: 'true', spoolman_url: 'http://spoolman' }),
      ),
      http.get('/api/v1/spoolman/inventory/spools', () => HttpResponse.json([SPOOLS[0]])),
      http.patch('/api/v1/spoolman/inventory/spools/:id', async ({ params, request }) => {
        spoolmanPatched = { id: String(params.id), body: await request.json() };
        return HttpResponse.json(SPOOLS[0]);
      }),
    );
    const user = userEvent.setup();
    await openStorageTab();
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Move spool 1 to another location' }), '11');
    await waitFor(() => expect(spoolmanPatched).toEqual({ id: '1', body: { location_id: 11 } }));
    expect(patched).toBeNull();
  });

  it('filters by search and by free slots', async () => {
    const user = userEvent.setup();
    await openStorageTab();
    await user.type(screen.getByRole('searchbox'), 'ABS');
    await waitFor(() => expect(screen.queryByTestId('storage-box-10')).toBeNull());
    expect(screen.getByTestId('storage-box-0')).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox'));
    await user.click(screen.getByRole('checkbox', { name: 'Free slots only' }));
    expect(screen.queryByTestId('storage-box-11')).toBeNull();
    expect(screen.getByTestId('storage-box-10')).toBeInTheDocument();
  });

  it('edits one location from its card', async () => {
    const user = userEvent.setup();
    await openStorageTab();
    await user.click(screen.getByRole('button', { name: 'Edit Drybox 1' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByLabelText('Name')).toHaveValue('Drybox 1');
    expect(within(dialog).getByLabelText('Max. spools')).toHaveValue(4);
  });
});

describe('InventoryPage — Storage tab drag and drop', () => {
  const dragEvent = (spoolId: number, boxId: number | null) => ({
    active: { id: `storage-drag-${spoolId}`, data: { current: { spoolId } } },
    over: boxId === null ? null : { id: `storage-drop-${boxId}`, data: { current: { boxId } } },
  });
  const startDrag = (spoolId: number) => act(() => dndProps.onDragStart(dragEvent(spoolId, null)));
  const drop = (spoolId: number, boxId: number | null) => act(() => dndProps.onDragEnd(dragEvent(spoolId, boxId)));

  it('gives every spool a drag handle for users who can edit spools', async () => {
    await openStorageTab();
    expect(screen.getAllByRole('button', { name: /^Drag spool \d+ to another location$/ })).toHaveLength(3);
  });

  it('moves a spool dropped on another card through the same call as "Move to"', async () => {
    await openStorageTab();
    drop(2, 11);
    await waitFor(() => expect(patched).toEqual({ id: '2', body: { location_id: 11 } }));
  });

  it('moves through the Spoolman endpoint in Spoolman mode', async () => {
    server.use(
      http.get('/api/v1/settings/spoolman', () =>
        HttpResponse.json({ spoolman_enabled: 'true', spoolman_url: 'http://spoolman' }),
      ),
      http.get('/api/v1/spoolman/inventory/spools', () => HttpResponse.json([SPOOLS[0]])),
      http.patch('/api/v1/spoolman/inventory/spools/:id', async ({ params, request }) => {
        spoolmanPatched = { id: String(params.id), body: await request.json() };
        return HttpResponse.json(SPOOLS[0]);
      }),
    );
    await openStorageTab();
    await screen.findByRole('button', { name: 'Drag spool 1 to another location' });
    drop(1, 11);
    await waitFor(() => expect(spoolmanPatched).toEqual({ id: '1', body: { location_id: 11 } }));
    expect(patched).toBeNull();
  });

  it('clears the location when a spool is dropped on "No location"', async () => {
    await openStorageTab();
    drop(1, 0);
    await waitFor(() => expect(patched).toEqual({ id: '1', body: { location_id: null } }));
  });

  it('shows "No location" as a drop target while dragging, also when no spool sits there', async () => {
    server.use(http.get('/api/v1/inventory/spools', () => HttpResponse.json(SPOOLS.filter((s) => s.id !== 3))));
    await openStorageTab();
    expect(screen.queryByTestId('storage-box-0')).toBeNull();
    startDrag(1);
    expect(await screen.findByTestId('storage-box-0')).toHaveAttribute('data-drop-state', 'target');
    drop(1, 0);
    await waitFor(() => expect(patched).toEqual({ id: '1', body: { location_id: null } }));
  });

  describe('on a card without a free slot', () => {
    beforeEach(() => {
      server.use(
        http.get('/api/v1/inventory/locations', () =>
          HttpResponse.json([{ ...LOCATIONS[0], max_spools: 2 }, LOCATIONS[1], LOCATIONS[2]]),
        ),
      );
    });

    it('marks the full card while dragging and the others as targets', async () => {
      await openStorageTab();
      startDrag(3);
      expect(await screen.findByTestId('storage-box-10')).toHaveAttribute('data-drop-state', 'refused');
      expect(screen.getByTestId('storage-box-10')).toHaveTextContent('Full');
      expect(screen.getByTestId('storage-box-11')).toHaveAttribute('data-drop-state', 'target');
    });

    it('refuses the drop and moves nothing', async () => {
      await openStorageTab();
      startDrag(3);
      drop(3, 10);
      expect(await screen.findByText('Drybox 1 has no free slot')).toBeInTheDocument();
      expect(patched).toBeNull();
      expect(screen.getByTestId('storage-box-10')).not.toHaveAttribute('data-drop-state');
    });
  });

  it('ignores a drop on the card the spool already sits in, or outside any card', async () => {
    await openStorageTab();
    drop(1, 10);
    drop(1, null);
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(patched).toBeNull();
  });

  describe('for users who may only read the inventory', () => {
    beforeEach(() => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({ id: 7, username: 'viewer', is_admin: false, permissions: ['inventory:read'] }),
        ),
      );
    });
    afterEach(() => {
      setAuthToken(null);
    });

    it('offers no drag handle and ignores a drop', async () => {
      await openStorageTab();
      expect(screen.queryAllByRole('button', { name: /^Drag spool/ })).toHaveLength(0);
      drop(2, 11);
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(patched).toBeNull();
    });
  });
});

describe('InventoryPage — Storage tab with locations it does not know yet', () => {
  // Spoolman mode: loading the spools adds locations that the cached list lacks.
  const NEW_SPOOL = { ...BASE, id: 5, material: 'ASA', location_id: 13, storage_location: 'Fresh box' };
  const FRESH = { id: 13, name: 'Fresh box', identifier: null, max_spools: null, spool_count: 1, created_at: '', updated_at: '' };

  it('refetches the locations and then shows the spool on its card', async () => {
    let locationRequests = 0;
    server.use(
      http.get('/api/v1/inventory/spools', () => HttpResponse.json([...SPOOLS, NEW_SPOOL])),
      http.get('/api/v1/inventory/locations', () => {
        locationRequests += 1;
        return HttpResponse.json(locationRequests === 1 ? LOCATIONS : [...LOCATIONS, FRESH]);
      }),
    );
    await openStorageTab();
    const card = await screen.findByTestId('storage-box-13');
    expect(within(card).getByText(/ASA/)).toBeInTheDocument();
    expect(within(screen.getByTestId('storage-box-0')).queryByText(/ASA/)).toBeNull();
    expect(screen.getByText('3 of 4 spools are in a storage location')).toBeInTheDocument();
  });

  it('keeps a spool of a location that stays unknown in "No location", unplaced, and asks only once', async () => {
    let locationRequests = 0;
    server.use(
      http.get('/api/v1/inventory/spools', () => HttpResponse.json([...SPOOLS, NEW_SPOOL])),
      http.get('/api/v1/inventory/locations', () => {
        locationRequests += 1;
        return HttpResponse.json(LOCATIONS);
      }),
    );
    await openStorageTab();
    expect(within(screen.getByTestId('storage-box-0')).getByText(/ASA/)).toBeInTheDocument();
    expect(screen.getByText('2 of 4 spools are in a storage location')).toBeInTheDocument();
    await waitFor(() => expect(locationRequests).toBeGreaterThanOrEqual(2));
    const settled = locationRequests;
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(locationRequests).toBe(settled);
  });

  it('does not refetch the locations when it knows every one', async () => {
    let locationRequests = 0;
    server.use(
      http.get('/api/v1/inventory/locations', () => {
        locationRequests += 1;
        return HttpResponse.json(LOCATIONS);
      }),
    );
    await openStorageTab();
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(locationRequests).toBe(1);
  });

  it('opens a link to "No location" on a spool whose location it does not know', async () => {
    server.use(
      http.get('/api/v1/inventory/spools', () => HttpResponse.json([...SPOOLS, NEW_SPOOL])),
      http.get('/api/v1/inventory/locations', () => HttpResponse.json(LOCATIONS)),
    );
    window.history.pushState({}, '', '/inventory?tab=storage#location-0-spool-5');
    render(<InventoryPageRouter />);
    await waitFor(() =>
      expect(document.getElementById('storage-spool-5')).toHaveAttribute('data-highlighted', 'true'),
    );
  });
});

describe('InventoryPage — links to the Storage tab and filters', () => {
  it.each(['#location-999', '#location-0'])('leaves the search and filters alone after a link to the missing card %s', async (hash) => {
    server.use(http.get('/api/v1/inventory/spools', () => HttpResponse.json([SPOOLS[0], SPOOLS[1]])));
    const user = userEvent.setup();
    window.history.pushState({}, '', `/inventory?tab=storage${hash}`);
    render(<InventoryPageRouter />);
    await screen.findByTestId('storage-box-10');

    await user.type(screen.getByRole('searchbox'), 'PLA');
    await user.click(screen.getByRole('checkbox', { name: 'Free slots only' }));

    expect(screen.getByRole('searchbox')).toHaveValue('PLA');
    expect(screen.getByRole('checkbox', { name: 'Free slots only' })).toBeChecked();
    expect(screen.queryByTestId('storage-box-11')).toBeNull();
  });

  it('clears the search and filters so the linked card cannot stay hidden', async () => {
    const user = userEvent.setup();
    await openStorageTab();
    await user.type(screen.getByRole('searchbox'), 'ABS');
    await user.click(screen.getByRole('checkbox', { name: 'Free slots only' }));
    await waitFor(() => expect(screen.queryByTestId('storage-box-10')).toBeNull());

    act(() => {
      window.history.pushState({}, '', '/inventory?tab=storage#location-10-spool-1');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });

    await waitFor(() => expect(screen.getByTestId('storage-box-10')).toHaveAttribute('data-highlighted', 'true'));
    expect(screen.getByRole('searchbox')).toHaveValue('');
    expect(screen.getByRole('checkbox', { name: 'Free slots only' })).not.toBeChecked();
  });

  it('filters the table from page 1 without a history entry when a location is picked in the modal', async () => {
    const many = Array.from({ length: 40 }, (_, i) => ({ ...SPOOLS[0], id: 100 + i }));
    server.use(http.get('/api/v1/inventory/spools', () => HttpResponse.json(many)));
    const user = userEvent.setup();
    window.history.pushState({}, '', '/inventory');
    render(<InventoryPageRouter />);
    await screen.findByText('Page 1 of 3');
    await user.click(screen.getByText('Page 1 of 3').nextElementSibling as HTMLElement);
    await screen.findByText('Page 2 of 3');
    const historyLength = window.history.length;

    await user.click(screen.getByRole('button', { name: 'Locations' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(await within(dialog).findByText('Drybox 1'));

    await waitFor(() => expect(window.location.search).toBe('?location_id=10'));
    expect(screen.getByText('Page 1 of 3')).toBeInTheDocument();
    expect(window.history.length).toBe(historyLength);
  });
});

describe('InventoryPage — location links open the Storage tab', () => {
  it('opens it on the spool from the table column', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);
    const links = await screen.findAllByRole('button', { name: 'Drybox 1' });
    // A spool that only has the legacy text has no location to open: plain text.
    expect(screen.getByText('Old shelf').closest('button')).toBeNull();

    await user.click(links[0]);

    await screen.findByTestId('storage-box-10');
    expect(window.location.search).toBe('?tab=storage');
    expect(window.location.hash).toMatch(/^#location-10-spool-\d+$/);
    await waitFor(() => expect(screen.getByTestId('storage-box-10')).toHaveAttribute('data-highlighted', 'true'));
    const spoolId = window.location.hash.split('-').pop();
    expect(document.getElementById(`storage-spool-${spoolId}`)).toHaveAttribute('data-highlighted', 'true');
    expect(window.HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();
  });

  it('opens it from the cards view', async () => {
    const user = userEvent.setup();
    render(<InventoryPageRouter />);
    await screen.findAllByRole('button', { name: 'Drybox 1' });
    await user.click(screen.getByRole('button', { name: /cards/i }));
    await waitFor(() => expect(screen.queryAllByRole('columnheader')).toHaveLength(0));
    await user.click((await screen.findAllByRole('button', { name: /Drybox 1/ }))[0]);
    await screen.findByTestId('storage-box-10');
  });
});
