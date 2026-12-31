import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { LocationsModal } from '../../components/LocationsModal';
import { api, ApiError } from '../../api/client';

const mockShowToast = vi.fn();
const mockOnClose = vi.fn();
const mockOnPickLocation = vi.fn();

vi.mock('../../api/client', () => ({
  api: {
    getLocations: vi.fn(),
    createLocation: vi.fn(),
    updateLocation: vi.fn(),
    deleteLocation: vi.fn(),
    testWledSpoolConnection: vi.fn(),
  },
  ApiError: class ApiError extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.status = status;
    }
  },
}));

vi.mock('../../contexts/ToastContext', () => ({
  useToast: () => ({ showToast: mockShowToast }),
}));

const locations = [
  { id: 1, name: 'Shelf A', identifier: null, max_spools: 6, spool_count: 2, created_at: '2026-01-01', updated_at: '2026-01-01' },
  { id: 2, name: 'Drawer 1', identifier: null, max_spools: null, spool_count: 0, created_at: '2026-01-01', updated_at: '2026-01-01' },
];

function renderModal(open = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <LocationsModal open={open} onClose={mockOnClose} onPickLocation={mockOnPickLocation} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('LocationsModal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLocations).mockResolvedValue(locations);
  });

  it('renders nothing when open=false', () => {
    const { container } = renderModal(false);
    expect(container.firstChild).toBeNull();
    expect(api.getLocations).not.toHaveBeenCalled();
  });

  it('renders locations from API when open', async () => {
    renderModal();
    expect(await screen.findByText('Shelf A')).toBeInTheDocument();
    expect(screen.getByText('Drawer 1')).toBeInTheDocument();
    expect(screen.getByText('2 / 6')).toBeInTheDocument();
  });

  it('renders empty state when API returns no locations', async () => {
    vi.mocked(api.getLocations).mockResolvedValue([]);
    renderModal();
    expect(await screen.findByText(/locations\.empty|no storage locations/i)).toBeInTheDocument();
  });

  it('opens create editor and calls createLocation on submit', async () => {
    vi.mocked(api.createLocation).mockResolvedValue({
      id: 3,
      name: 'Garage',
      identifier: null,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));
    const input = screen.getByLabelText(/name|locations\.name/i);
    await user.type(input, 'Garage');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(api.createLocation).toHaveBeenCalledWith({ name: 'Garage', max_spools: null });
    });
    expect(mockShowToast).toHaveBeenCalledWith(expect.stringMatching(/created|locations\.created/i), 'success');
  });

  it('submits create form on Enter key', async () => {
    vi.mocked(api.createLocation).mockResolvedValue({
      id: 3,
      name: 'Garage',
      identifier: null,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));
    const input = screen.getByLabelText(/name|locations\.name/i);
    await user.type(input, 'Garage{Enter}');
    await waitFor(() => {
      expect(api.createLocation).toHaveBeenCalledWith({ name: 'Garage', max_spools: null });
    });
  });

  it('sends the slot count when one is entered and shows used / capacity in the list', async () => {
    vi.mocked(api.createLocation).mockResolvedValue({
      id: 3,
      name: 'Drybox',
      identifier: null,
      max_spools: 8,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    expect(screen.getByText('2 / 6')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));
    await user.type(screen.getByLabelText(/name|locations\.name/i), 'Drybox');
    await user.type(screen.getByLabelText(/max\. spools|locations\.maxSpools/i), '8');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(api.createLocation).toHaveBeenCalledWith({ name: 'Drybox', max_spools: 8 });
    });
  });

  it('clears the slot count of an existing location with an explicit null', async () => {
    vi.mocked(api.updateLocation).mockResolvedValue({ ...locations[0], max_spools: null });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    await user.click(screen.getAllByTitle(/edit|common\.edit/i)[0]);
    const max = screen.getByLabelText(/max\. spools|locations\.maxSpools/i);
    expect(max).toHaveValue(6);
    await user.clear(max);
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(api.updateLocation).toHaveBeenCalledWith(1, { name: 'Shelf A', max_spools: null });
    });
  });

  it('Escape closes the inner editor first, then the outer modal', async () => {
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    // Open the inner editor; both dialogs are now in the DOM.
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));
    expect(screen.getAllByRole('dialog')).toHaveLength(2);
    // First Escape closes the editor only.
    await user.keyboard('{Escape}');
    await waitFor(() => {
      expect(screen.getAllByRole('dialog')).toHaveLength(1);
    });
    expect(mockOnClose).not.toHaveBeenCalled();
    // Second Escape closes the outer modal.
    await user.keyboard('{Escape}');
    await waitFor(() => {
      expect(mockOnClose).toHaveBeenCalledTimes(1);
    });
  });

  it('edits a location and calls updateLocation', async () => {
    vi.mocked(api.updateLocation).mockResolvedValue({
      id: 2,
      name: 'Drawer 2',
      identifier: null,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Drawer 1');
    const editButtons = screen.getAllByTitle(/edit|common\.edit/i);
    await user.click(editButtons[1]);
    const input = screen.getByLabelText(/name|locations\.name/i);
    await user.clear(input);
    await user.type(input, 'Drawer 2');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(api.updateLocation).toHaveBeenCalledWith(2, { name: 'Drawer 2', max_spools: null });
    });
    expect(mockShowToast).toHaveBeenCalledWith(expect.stringMatching(/updated|locations\.updated/i), 'success');
  });

  it('deletes an empty location after confirmation', async () => {
    vi.mocked(api.deleteLocation).mockResolvedValue({ status: 'deleted' });
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Drawer 1');
    const row = screen.getByText('Drawer 1').closest('tr');
    expect(row).not.toBeNull();
    await user.click(within(row!).getByTitle(/^Delete$/i));
    await user.click(screen.getAllByRole('button', { name: /^Delete$/i }).pop()!);
    await waitFor(() => {
      expect(api.deleteLocation).toHaveBeenCalledWith(2);
    });
    expect(mockShowToast).toHaveBeenCalledWith(expect.stringMatching(/deleted|locations\.deleted/i), 'success');
  });

  it('blocks delete when spool_count > 0', async () => {
    renderModal();
    await screen.findByText('Shelf A');
    const blockedDelete = screen.getByTitle(/Remove all spools from this location before deleting/i);
    expect(blockedDelete).toBeDisabled();
  });

  it('shows error toast when create returns 409 duplicate name', async () => {
    vi.mocked(api.createLocation).mockRejectedValue(
      new ApiError('A location with this name already exists', 409),
    );
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));
    await user.type(screen.getByLabelText(/name|locations\.name/i), 'Shelf A');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(mockShowToast).toHaveBeenCalledWith('A location with this name already exists', 'error');
    });
  });

  it('shows error toast when delete fails', async () => {
    vi.mocked(api.deleteLocation).mockRejectedValue(new Error('Delete failed'));
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Drawer 1');
    const row = screen.getByText('Drawer 1').closest('tr');
    expect(row).not.toBeNull();
    await user.click(within(row!).getByTitle(/^Delete$/i));
    await user.click(screen.getAllByRole('button', { name: /^Delete$/i }).pop()!);
    await waitFor(() => {
      expect(mockShowToast).toHaveBeenCalledWith('Delete failed', 'error');
    });
  });

  it('row click calls onPickLocation and onClose', async () => {
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    const row = screen.getByText('Shelf A').closest('tr')!;
    await user.click(row);
    expect(mockOnPickLocation).toHaveBeenCalledWith(1);
    expect(mockOnClose).toHaveBeenCalledTimes(1);
  });

  it('shows error toast when rename returns 409 collision', async () => {
    vi.mocked(api.updateLocation).mockRejectedValue(
      new ApiError('A location with this name already exists', 409),
    );
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Drawer 1');

    const editButtons = screen.getAllByTitle(/edit|common\.edit/i);
    await user.click(editButtons[1]);
    const input = screen.getByLabelText(/name|locations\.name/i);
    await user.clear(input);
    await user.type(input, 'Shelf A');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => {
      expect(mockShowToast).toHaveBeenCalledWith(
        'A location with this name already exists',
        'error',
      );
    });
  });
});

describe('LocationsModal — startCreating', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLocations).mockResolvedValue(locations);
    vi.mocked(api.createLocation).mockResolvedValue({
      id: 3,
      name: 'Garage',
      identifier: null,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
  });

  function renderCreatingModal(withPickLocation: boolean) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <LocationsModal
            open
            onClose={mockOnClose}
            onPickLocation={withPickLocation ? mockOnPickLocation : undefined}
            startCreating
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it('calls onPickLocation and onClose on a successful create', async () => {
    const user = userEvent.setup();
    renderCreatingModal(true);

    const input = await screen.findByLabelText(/name|locations\.name/i);
    await user.type(input, 'Garage');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => expect(mockOnPickLocation).toHaveBeenCalledWith(3));
    expect(mockOnClose).toHaveBeenCalledTimes(1);
  });

  it('still closes on a successful create when onPickLocation is not provided', async () => {
    // Regression: gating the close on onPickLocation being set left editorOpen
    // false with open still true — nothing left to render (startCreating has
    // no location-list view to fall back to), but the caller never told to
    // close, so the modal effectively vanished stuck "open".
    const user = userEvent.setup();
    renderCreatingModal(false);

    const input = await screen.findByLabelText(/name|locations\.name/i);
    await user.type(input, 'Garage');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => expect(api.createLocation).toHaveBeenCalledWith({ name: 'Garage', max_spools: null }));
    await waitFor(() => expect(mockOnClose).toHaveBeenCalledTimes(1));
    expect(mockOnPickLocation).not.toHaveBeenCalled();
  });
});

describe('LocationsModal — management only', () => {
  const over = [
    { id: 1, name: 'Shelf A', identifier: null, max_spools: 2, spool_count: 3, created_at: '2026-01-01', updated_at: '2026-01-01' },
    { id: 2, name: 'Drybox', identifier: null, max_spools: 2, spool_count: 2, created_at: '2026-01-01', updated_at: '2026-01-01' },
  ];

  function renderEditing(editLocation?: (typeof over)[number]) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <LocationsModal open onClose={mockOnClose} editLocation={editLocation} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLocations).mockResolvedValue(over);
    vi.mocked(api.updateLocation).mockResolvedValue(over[0]);
  });

  it('marks a location over its limit, without spool lists or move pickers', async () => {
    renderEditing();
    const used = await screen.findByText('3 / 2');
    expect(used.closest('span')?.getAttribute('title')).toMatch(/1/);
    expect(screen.getByText('2 / 2').closest('span[title]')).toBeNull();
    expect(screen.queryByRole('button', { name: /Show spools/i })).toBeNull();
    expect(screen.queryByRole('combobox')).toBeNull();
  });

  it('shows only the editor for one location and closes after saving', async () => {
    const user = userEvent.setup();
    renderEditing(over[0]);
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    expect(screen.getByLabelText(/name|locations\.name/i)).toHaveValue('Shelf A');
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => expect(api.updateLocation).toHaveBeenCalledWith(1, { name: 'Shelf A', max_spools: 2 }));
    await waitFor(() => expect(mockOnClose).toHaveBeenCalledTimes(1));
  });

  it('reads Max. spools as a number, not as its leading digits', async () => {
    const user = userEvent.setup();
    renderEditing(over[0]);
    const input = screen.getByLabelText('Max. spools');
    fireEvent.change(input, { target: { value: '1e3' } });
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => expect(api.updateLocation).toHaveBeenCalledWith(1, { name: 'Shelf A', max_spools: 1000 }));
  });

  it('refuses a Max. spools value that is not a whole number', async () => {
    renderEditing(over[0]);
    const input = screen.getByLabelText('Max. spools');
    fireEvent.change(input, { target: { value: '2.5' } });
    // Submitted directly: the browser's own step check would stop a click first.
    fireEvent.submit(input.closest('form') as HTMLFormElement);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(api.updateLocation).not.toHaveBeenCalled();
  });

  it('loads the WLED settings of a location and saves changes', async () => {
    const withWled = {
      ...over[0],
      wled_config: { url: 'http://wled.local', segment: 2, first_led: 10, led_count: 5 },
    };
    vi.mocked(api.updateLocation).mockResolvedValue(withWled);
    const user = userEvent.setup();
    renderEditing(withWled);

    expect(screen.getByLabelText('WLED URL')).toHaveValue('http://wled.local');
    expect(screen.getByLabelText('WLED segment')).toHaveValue(2);
    expect(screen.getByLabelText('First LED')).toHaveValue(10);
    expect(screen.getByLabelText('Number of LEDs')).toHaveValue(5);

    await user.clear(screen.getByLabelText('Number of LEDs'));
    fireEvent.change(screen.getByLabelText('Number of LEDs'), { target: { value: '12' } });
    fireEvent.change(screen.getByLabelText('WLED segment'), { target: { value: '3' } });
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => {
      expect(api.updateLocation).toHaveBeenCalledWith(1, {
        name: 'Shelf A',
        max_spools: 2,
        wled_config: { url: 'http://wled.local', segment: 3, first_led: 10, led_count: 12 },
      });
    });
  });

  it('clears stored WLED settings when the URL is emptied', async () => {
    const withWled = {
      ...over[0],
      wled_config: { url: 'http://wled.local', segment: 0, first_led: 0, led_count: 4 },
    };
    const user = userEvent.setup();
    renderEditing(withWled);

    await user.clear(screen.getByLabelText('WLED URL'));
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));
    await waitFor(() => {
      expect(api.updateLocation).toHaveBeenCalledWith(1, {
        name: 'Shelf A',
        max_spools: 2,
        wled_config: null,
      });
    });
  });

  it('refuses incomplete WLED settings and skips the save', async () => {
    const user = userEvent.setup();
    renderEditing(over[0]);

    await user.type(screen.getByLabelText('WLED URL'), 'http://wled.local');
    // Individually valid inputs, but first LED + number of LEDs exceeds WLED's 1200 limit.
    fireEvent.change(screen.getByLabelText('First LED'), { target: { value: '1198' } });
    fireEvent.change(screen.getByLabelText('Number of LEDs'), { target: { value: '10' } });
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => {
      expect(mockShowToast).toHaveBeenCalledWith(expect.stringMatching(/Check the WLED values/), 'error');
    });
    expect(api.updateLocation).not.toHaveBeenCalled();
  });

  it('tests the WLED connection from the location editor', async () => {
    vi.mocked(api.testWledSpoolConnection).mockResolvedValue({
      name: 'Shelf LEDs', version: '0.15.0', leds: 40, max_segments: 16,
    });
    const user = userEvent.setup();
    renderEditing(over[0]);

    await user.type(screen.getByLabelText('WLED URL'), 'http://wled.local');
    await user.click(screen.getByRole('button', { name: /test connection|wled\.testConnection/i }));

    expect(await screen.findByText('Connected to WLED (Shelf LEDs) · v0.15.0 · 40 LEDs')).toBeInTheDocument();
    expect(api.testWledSpoolConnection).toHaveBeenCalledWith('http://wled.local');
  });
});

describe('LocationsModal — WLED settings when creating', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getLocations).mockResolvedValue(locations);
    vi.mocked(api.createLocation).mockResolvedValue({
      id: 3,
      name: 'Billy-01 R4C1',
      identifier: null,
      spool_count: 0,
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
    });
  });

  it('creates a location with WLED settings', async () => {
    const user = userEvent.setup();
    renderModal();
    await screen.findByText('Shelf A');
    await user.click(screen.getByRole('button', { name: /add location|locations\.add/i }));

    await user.type(screen.getByLabelText(/name|locations\.name/i), 'Billy-01 R4C1');
    await user.type(screen.getByLabelText('WLED URL'), 'http://wled.local');
    fireEvent.change(screen.getByLabelText('WLED segment'), { target: { value: '2' } });
    fireEvent.change(screen.getByLabelText('First LED'), { target: { value: '10' } });
    fireEvent.change(screen.getByLabelText('Number of LEDs'), { target: { value: '5' } });
    await user.click(screen.getByRole('button', { name: /save|common\.save/i }));

    await waitFor(() => {
      expect(api.createLocation).toHaveBeenCalledWith({
        name: 'Billy-01 R4C1',
        max_spools: null,
        wled_config: { url: 'http://wled.local', segment: 2, first_led: 10, led_count: 5 },
      });
    });
  });
});
