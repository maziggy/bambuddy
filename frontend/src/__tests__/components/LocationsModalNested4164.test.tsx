/** #4164: the Locations dialog sets where a location sits. */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { LocationsModal } from '../../components/LocationsModal';
import { api } from '../../api/client';
import { locationBranchIds, locationLabelWithFreeSlots } from '../../utils/locationLabels';

vi.mock('../../api/client', () => ({
  api: {
    getLocations: vi.fn(),
    createLocation: vi.fn(),
    updateLocation: vi.fn(),
    deleteLocation: vi.fn(),
    getLocationHASensors: vi.fn(),
  },
}));

vi.mock('../../contexts/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

const loc = (id: number, name: string, path: string, parent_id: number | null) => ({
  id, name, path, parent_id, identifier: null, max_spools: null, spool_count: 0, created_at: '', updated_at: '',
});

const LOCATIONS = [
  loc(10, 'Garage', 'Garage', null),
  loc(11, 'Rack 1', 'Garage / Rack 1', 10),
  loc(12, 'Shelf 2', 'Garage / Rack 1 / Shelf 2', 11),
  loc(13, 'Office', 'Office', null),
];

function renderModal(props: Partial<Parameters<typeof LocationsModal>[0]> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <LocationsModal open onClose={vi.fn()} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function parentSelect() {
  return screen.getByLabelText(/locations\.parent|^Inside$/i) as HTMLSelectElement;
}

describe('LocationsModal — nested locations', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLocations).mockResolvedValue(LOCATIONS);
    vi.mocked(api.getLocationHASensors).mockResolvedValue([]);
  });

  it('lists the locations by path', async () => {
    renderModal();
    expect(await screen.findByText('Garage / Rack 1 / Shelf 2')).toBeInTheDocument();
  });

  it('creates a location inside another one', async () => {
    const user = userEvent.setup();
    vi.mocked(api.createLocation).mockResolvedValue(loc(14, 'Shelf 3', 'Garage / Rack 1 / Shelf 3', 11));
    renderModal({ startCreating: true });
    await user.type(screen.getByLabelText(/name|locations\.name/i), 'Shelf 3');
    await waitFor(() => expect(within(parentSelect()).getByRole('option', { name: 'Garage / Rack 1' })).toBeInTheDocument());
    await user.selectOptions(parentSelect(), '11');
    await user.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(api.createLocation).toHaveBeenCalledWith({ name: 'Shelf 3', max_spools: null, parent_id: 11 }));
  });

  it('offers neither the location itself nor anything inside it as its parent', async () => {
    renderModal({ editLocation: LOCATIONS[1] });
    await waitFor(() => expect(within(parentSelect()).getByRole('option', { name: 'Office' })).toBeInTheDocument());
    const names = within(parentSelect()).getAllByRole('option').map((o) => o.textContent);
    expect(names).not.toContain('Garage / Rack 1');
    expect(names).not.toContain('Garage / Rack 1 / Shelf 2');
    expect(names).toContain('Garage');
    expect(parentSelect().value).toBe('10');
  });

  it('shows where a location sits when it is edited from the list', async () => {
    const user = userEvent.setup();
    renderModal();
    const row = (await screen.findByText('Garage / Rack 1')).closest('tr');
    await user.click(within(row!).getByTitle(/edit|common\.edit/i));
    await waitFor(() => expect(parentSelect().value).toBe('10'));
  });

  it('moves a location to the top level with an explicit null', async () => {
    const user = userEvent.setup();
    vi.mocked(api.updateLocation).mockResolvedValue(loc(11, 'Rack 1', 'Rack 1', null));
    renderModal({ editLocation: LOCATIONS[1] });
    await waitFor(() => expect(parentSelect().value).toBe('10'));
    await user.selectOptions(parentSelect(), '');
    await user.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() =>
      expect(api.updateLocation).toHaveBeenCalledWith(11, { name: 'Rack 1', max_spools: null, parent_id: null }),
    );
  });

  it('leaves the parent out when it was not changed', async () => {
    const user = userEvent.setup();
    vi.mocked(api.updateLocation).mockResolvedValue(LOCATIONS[1]);
    renderModal({ editLocation: LOCATIONS[1] });
    await waitFor(() => expect(parentSelect().value).toBe('10'));
    await user.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(api.updateLocation).toHaveBeenCalledWith(11, { name: 'Rack 1', max_spools: null }));
  });
});

describe('location helpers', () => {
  it('takes a location and everything below it', () => {
    expect(locationBranchIds(LOCATIONS, 10)).toEqual(new Set([10, 11, 12]));
    expect(locationBranchIds(LOCATIONS, 11)).toEqual(new Set([11, 12]));
    expect(locationBranchIds(LOCATIONS, 13)).toEqual(new Set([13]));
  });

  it('labels a nested location by its path', () => {
    const t = (key: string) => key;
    expect(locationLabelWithFreeSlots(LOCATIONS[2], null, t)).toBe('Garage / Rack 1 / Shelf 2');
    expect(locationLabelWithFreeSlots({ id: 1, name: 'Bin' }, null, t)).toBe('Bin');
  });
});
