/**
 * Tests for the colour catalog admin (ColorCatalogSettings).
 *
 * Pin the #1154 wiring contract:
 * - The Add form sends `extra_colors` + `effect_type` alongside the legacy
 *   manufacturer / color_name / hex_color / material fields.
 * - Inline-edit hydrates the new fields from the existing entry and sends
 *   them back through `updateColorEntry`.
 * - Effect dropdown lists the full unified vocabulary (surface effects
 *   + sheen variants + structural variants), not just the original 5.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { api } from '../../api/client';
import { ColorCatalogSettings } from '../../components/ColorCatalogSettings';

vi.mock('../../api/client', async () => {
  // Preserve every other method on `api` (ThemeContext / AuthContext call
  // some on mount) and override only the catalog ones the component touches.
  const actual: typeof import('../../api/client') = await vi.importActual('../../api/client');
  return {
    ...actual,
    api: {
      ...actual.api,
      getColorCatalog: vi.fn(),
      addColorEntry: vi.fn(),
      updateColorEntry: vi.fn(),
      deleteColorEntry: vi.fn(),
      bulkDeleteColorEntries: vi.fn(),
      resetColorCatalog: vi.fn(),
      getColorSyncManufacturers: vi.fn(),
    },
    getAuthToken: vi.fn(() => null),
  };
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe('ColorCatalogSettings — Add form (#1154)', () => {
  it('sends extra_colors and effect_type when adding an entry', async () => {
    vi.mocked(api.getColorCatalog).mockResolvedValueOnce([]);
    vi.mocked(api.addColorEntry).mockResolvedValueOnce({
      id: 1,
      manufacturer: 'Test',
      color_name: 'Aurora',
      hex_color: '#EC984C',
      material: null,
      is_default: false,
      extra_colors: 'ec984c,6cd4bc,a66eb9,d87694',
      effect_type: 'sparkle',
    });

    render(<ColorCatalogSettings />);
    // Wait for initial load to settle so the Add button is rendered.
    await waitFor(() => expect(api.getColorCatalog).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.queryByText(/loading/i)).not.toBeInTheDocument(),
    );

    // Open the Add form via the toolbar's "Add" button — there's only one
    // before the form opens, so this is unambiguous.
    fireEvent.click(screen.getByRole('button', { name: /Add$/i }));

    // The form now renders with manufacturer, color name, hex, material,
    // extra_colors, and effect_type inputs.
    fireEvent.change(screen.getByPlaceholderText('Manufacturer'), {
      target: { value: 'Test' },
    });
    fireEvent.change(screen.getByPlaceholderText('Color Name'), {
      target: { value: 'Aurora' },
    });
    // Hex has both a <input type="color"> and a <input type="text"
    // placeholder="#FFFFFF">. Pick the text variant by placeholder.
    fireEvent.change(screen.getByPlaceholderText('#FFFFFF'), {
      target: { value: '#EC984C' },
    });
    fireEvent.change(screen.getByPlaceholderText('EC984C,#6CD4BC,A66EB9,D87694'), {
      target: { value: 'EC984C,#6CD4BC,A66EB9,D87694' },
    });
    // Pick "Sparkle" from the effect-type combobox (the manufacturer filter
    // is also a <select>, so disambiguate by looking for the one whose
    // options include 'sparkle').
    const effectSelectAdd = (
      screen.getAllByRole('combobox') as HTMLSelectElement[]
    ).find((s) => Array.from(s.options).some((o) => o.value === 'sparkle'));
    expect(effectSelectAdd).toBeDefined();
    fireEvent.change(effectSelectAdd!, { target: { value: 'sparkle' } });

    // Submit. The form's submit "Add" button is now the second button with
    // that label (toolbar Add still exists), so query inside the form
    // container by clicking the last matching button.
    const allAddButtons = screen.getAllByRole('button', { name: /Add$/i });
    fireEvent.click(allAddButtons[allAddButtons.length - 1]);

    await waitFor(() => expect(api.addColorEntry).toHaveBeenCalledTimes(1));
    expect(api.addColorEntry).toHaveBeenCalledWith({
      manufacturer: 'Test',
      color_name: 'Aurora',
      hex_color: '#EC984C',
      material: null,
      extra_colors: 'EC984C,#6CD4BC,A66EB9,D87694',
      effect_type: 'sparkle',
    });
  });

  it('lists every variant in the effect dropdown (not just the original 5)', async () => {
    vi.mocked(api.getColorCatalog).mockResolvedValueOnce([]);
    render(<ColorCatalogSettings />);
    await waitFor(() => expect(api.getColorCatalog).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.queryByText(/loading/i)).not.toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole('button', { name: /Add$/i }));
    // Disambiguate from the toolbar's manufacturer-filter <select>.
    const effectSelect = (
      screen.getAllByRole('combobox') as HTMLSelectElement[]
    ).find((s) => Array.from(s.options).some((o) => o.value === 'sparkle'));
    expect(effectSelect).toBeDefined();
    const options = Array.from(effectSelect!.options).map((o) => o.value);

    // Surface effects (V1).
    expect(options).toContain('sparkle');
    expect(options).toContain('wood');
    expect(options).toContain('marble');
    expect(options).toContain('glow');
    expect(options).toContain('matte');
    // Structural variants added in #1154 follow-up.
    expect(options).toContain('gradient');
    expect(options).toContain('dual-color');
    expect(options).toContain('tri-color');
    expect(options).toContain('multicolor');
    // Sheen / finish variants.
    expect(options).toContain('silk');
    expect(options).toContain('galaxy');
    expect(options).toContain('rainbow');
    expect(options).toContain('metal');
    expect(options).toContain('translucent');
    // None / no-effect option.
    expect(options).toContain('');
  });
});

describe('ColorCatalogSettings — inline edit (#1154)', () => {
  it('hydrates extra_colors and effect_type when entering edit mode', async () => {
    const seed = {
      id: 42,
      manufacturer: 'Bambu Lab',
      color_name: 'Galaxy',
      hex_color: '#1A2B3C',
      material: 'PLA',
      is_default: true,
      extra_colors: 'aabbcc,ddeeff',
      effect_type: 'galaxy',
    };
    vi.mocked(api.getColorCatalog).mockResolvedValueOnce([seed]);

    render(<ColorCatalogSettings />);
    await waitFor(() => expect(screen.getByText('Galaxy')).toBeInTheDocument());

    // Click the Edit button on the seeded row.
    // The row's edit button has no accessible label so query by SVG-bearing
    // button containing the Pencil icon — there's only one in the rendered tree.
    const buttons = screen.getAllByRole('button');
    const editButton = buttons.find((b) => b.querySelector('svg.lucide-pencil'));
    expect(editButton).toBeDefined();
    fireEvent.click(editButton!);

    // The extra-colors input should now be populated with the seeded value.
    const extraColorsInputs = screen.getAllByPlaceholderText(
      'EC984C,#6CD4BC,A66EB9,D87694',
    ) as HTMLInputElement[];
    expect(extraColorsInputs[0].value).toBe('aabbcc,ddeeff');

    // The effect dropdown reflects the seeded effect. The manufacturer
    // filter is also a <select> at the toolbar level, so query all and
    // pick the one whose value matches what we expect — the last one,
    // since the filter never has 'galaxy' in its options.
    const selects = screen.getAllByRole('combobox') as HTMLSelectElement[];
    const effectSelect = selects.find((s) => s.value === 'galaxy');
    expect(effectSelect).toBeDefined();
  });
});

describe('ColorCatalogSettings — sync manufacturer selection', () => {
  const MANUFACTURERS = [
    { id: 1, name: 'Bambu Lab', in_catalog: true },
    { id: 2, name: 'Polymaker', in_catalog: false },
    { id: 3, name: 'Sunlu', in_catalog: true },
  ];
  const SYNC_URL = '/api/v1/inventory/colors/sync';
  const syncCalls = (fetchMock: ReturnType<typeof vi.fn>) =>
    fetchMock.mock.calls.filter(([url]) => url === SYNC_URL);
  const COMPLETE =
    'data: {"type":"complete","added":2,"skipped":0,"total_fetched":2,"total_available":2}\n\n';

  afterEach(() => {
    vi.mocked(localStorage.getItem).mockReset();
  });

  // Other parts of the page read localStorage too (theme, ...): answer only for the sync dialog's key.
  const remember = (value: string) =>
    vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
      key === 'colorSyncManufacturers' ? value : null,
    );

  async function openSyncDialog() {
    vi.mocked(api.getColorCatalog).mockResolvedValue([]);
    vi.mocked(api.getColorSyncManufacturers).mockResolvedValue(MANUFACTURERS);
    // Only the sync request streams; the providers' own requests get an empty JSON object.
    const fetchMock = vi.fn().mockImplementation((url: string) =>
      Promise.resolve(url === SYNC_URL ? new Response(COMPLETE) : Response.json({})),
    );
    vi.stubGlobal('fetch', fetchMock);

    render(<ColorCatalogSettings />);
    await waitFor(() => expect(screen.queryByText(/loading/i)).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /^Sync$/ }));
    await screen.findByText('Polymaker');
    return fetchMock;
  }

  it('opens the dialog instead of syncing right away', async () => {
    const fetchMock = await openSyncDialog();

    expect(api.getColorSyncManufacturers).toHaveBeenCalledTimes(1);
    expect(syncCalls(fetchMock)).toHaveLength(0);
  });

  it('preselects the manufacturers the catalog already has', async () => {
    await openSyncDialog();

    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Sunlu' })).toBeChecked();
    expect(screen.getByText('2 manufacturers selected')).toBeInTheDocument();
  });

  it('sends the chosen manufacturer ids as the request body', async () => {
    const fetchMock = await openSyncDialog();

    fireEvent.click(screen.getByRole('checkbox', { name: 'Bambu Lab' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Polymaker' }));
    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));

    await waitFor(() => expect(syncCalls(fetchMock)).toHaveLength(1));
    const [url, init] = syncCalls(fetchMock)[0];
    expect(url).toBe('/api/v1/inventory/colors/sync');
    expect(init.method).toBe('POST');
    expect(init.headers['Content-Type']).toBe('application/json');
    expect(JSON.parse(init.body)).toEqual({ manufacturer_ids: [3, 2] });
    // The dialog is gone once the sync runs; the catalog is reloaded afterwards.
    await waitFor(() => expect(screen.queryByText('Polymaker')).not.toBeInTheDocument());
    await waitFor(() => expect(api.getColorCatalog).toHaveBeenCalledTimes(2));
  });

  it('syncs every manufacturer without a request body when "all" is ticked', async () => {
    const fetchMock = await openSyncDialog();

    fireEvent.click(screen.getByRole('checkbox', { name: /Sync all manufacturers/ }));
    // The per-manufacturer count would contradict "all".
    expect(screen.queryByText(/manufacturers selected/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));

    await waitFor(() => expect(syncCalls(fetchMock)).toHaveLength(1));
    const [, init] = syncCalls(fetchMock)[0];
    expect(init.body).toBeUndefined();
    expect(init.headers['Content-Type']).toBeUndefined();
  });

  it('cannot start without a manufacturer', async () => {
    const fetchMock = await openSyncDialog();

    fireEvent.click(screen.getByRole('button', { name: 'Deselect All' }));

    expect(screen.getByRole('button', { name: /Start sync/ })).toBeDisabled();
    expect(syncCalls(fetchMock)).toHaveLength(0);
  });

  it('narrows the list with the search box, and select all only touches what is shown', async () => {
    await openSyncDialog();

    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: 'poly' } });
    expect(screen.queryByRole('checkbox', { name: 'Bambu Lab' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Select All' }));
    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: '' } });

    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).toBeChecked();
    expect(screen.getByText('3 manufacturers selected')).toBeInTheDocument();
  });

  it('select all on a filtered list leaves the hidden manufacturers unselected', async () => {
    const fetchMock = await openSyncDialog();

    // Start from nothing, so anything select all touches beyond "poly" would show.
    fireEvent.click(screen.getByRole('button', { name: 'Deselect All' }));
    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: 'poly' } });
    fireEvent.click(screen.getByRole('button', { name: 'Select All' }));
    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: '' } });

    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Sunlu' })).not.toBeChecked();
    expect(screen.getByText('1 manufacturers selected')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));
    await waitFor(() => expect(syncCalls(fetchMock)).toHaveLength(1));
    expect(JSON.parse(syncCalls(fetchMock)[0][1].body)).toEqual({ manufacturer_ids: [2] });
  });

  it('deselect all on a filtered list leaves the hidden manufacturers selected', async () => {
    await openSyncDialog();

    fireEvent.click(screen.getByRole('button', { name: 'Select All' }));
    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: 'sun' } });
    fireEvent.click(screen.getByRole('button', { name: 'Deselect All' }));
    fireEvent.change(screen.getByPlaceholderText('Search manufacturers...'), { target: { value: '' } });

    expect(screen.getByRole('checkbox', { name: 'Sunlu' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).toBeChecked();
  });

  it('keeps the manufacturers of the last sync for the next time', async () => {
    const fetchMock = await openSyncDialog();

    fireEvent.click(screen.getByRole('checkbox', { name: 'Bambu Lab' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Polymaker' }));
    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));

    await waitFor(() => expect(syncCalls(fetchMock)).toHaveLength(1));
    expect(localStorage.setItem).toHaveBeenCalledWith('colorSyncManufacturers', '[3,2]');
  });

  it('does not keep anything when "all" is synced', async () => {
    await openSyncDialog();

    fireEvent.click(screen.getByRole('checkbox', { name: /Sync all manufacturers/ }));
    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));

    await waitFor(() => expect(screen.queryByText('Polymaker')).not.toBeInTheDocument());
    expect(localStorage.setItem).not.toHaveBeenCalledWith('colorSyncManufacturers', expect.anything());
  });

  it('preselects the remembered manufacturers instead of the ones already in the catalog', async () => {
    // 99 is a manufacturer FilamentColors.xyz no longer lists: it is dropped.
    remember('[2,99]');
    await openSyncDialog();

    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Sunlu' })).not.toBeChecked();
    expect(screen.getByText('1 manufacturers selected')).toBeInTheDocument();
  });

  it('falls back to the catalog preselection when nothing remembered exists any more', async () => {
    remember('[98,99]');
    await openSyncDialog();

    expect(screen.getByRole('checkbox', { name: 'Bambu Lab' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Sunlu' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Polymaker' })).not.toBeChecked();
  });

  it('ignores a remembered value it cannot read', async () => {
    remember('not json');
    await openSyncDialog();

    expect(screen.getByText('2 manufacturers selected')).toBeInTheDocument();
  });

  it('closes without syncing on Cancel', async () => {
    const fetchMock = await openSyncDialog();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByText('Polymaker')).not.toBeInTheDocument();
    expect(syncCalls(fetchMock)).toHaveLength(0);
  });

  it('says so when the manufacturer list cannot be loaded', async () => {
    vi.mocked(api.getColorCatalog).mockResolvedValue([]);
    vi.mocked(api.getColorSyncManufacturers).mockRejectedValue(new Error('502'));

    render(<ColorCatalogSettings />);
    await waitFor(() => expect(screen.queryByText(/loading/i)).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /^Sync$/ }));

    expect(await screen.findByText(/Failed to load the manufacturer list/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Start sync/ })).toBeDisabled();
  });

  it('still syncs every manufacturer when the manufacturer list cannot be loaded', async () => {
    vi.mocked(api.getColorCatalog).mockResolvedValue([]);
    vi.mocked(api.getColorSyncManufacturers).mockRejectedValue(new Error('502'));
    const fetchMock = vi.fn().mockImplementation((url: string) =>
      Promise.resolve(url === SYNC_URL ? new Response(COMPLETE) : Response.json({})),
    );
    vi.stubGlobal('fetch', fetchMock);

    render(<ColorCatalogSettings />);
    await waitFor(() => expect(screen.queryByText(/loading/i)).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /^Sync$/ }));
    await screen.findByText(/Failed to load the manufacturer list/);

    fireEvent.click(screen.getByRole('checkbox', { name: /Sync all manufacturers/ }));
    const start = screen.getByRole('button', { name: /Start sync/ });
    expect(start).toBeEnabled();
    fireEvent.click(start);

    await waitFor(() => expect(syncCalls(fetchMock)).toHaveLength(1));
    expect(syncCalls(fetchMock)[0][1].body).toBeUndefined();
  });

  it('ignores the keepalive comment lines of the sync stream', async () => {
    vi.mocked(api.getColorCatalog).mockResolvedValue([]);
    vi.mocked(api.getColorSyncManufacturers).mockResolvedValue(MANUFACTURERS);
    const stream =
      ': keepalive\n\n' +
      ': keepalive\n\n' +
      'data: {"type":"complete","added":0,"skipped":3,"total_fetched":90,"total_available":90}\n\n';
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) =>
        Promise.resolve(url === SYNC_URL ? new Response(stream) : Response.json({})),
      ),
    );

    render(<ColorCatalogSettings />);
    await waitFor(() => expect(screen.queryByText(/loading/i)).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /^Sync$/ }));
    await screen.findByText('Polymaker');
    fireEvent.click(screen.getByRole('button', { name: /Start sync/ }));

    // A big selection reads all 90 swatches but checks only the 3 of the selected manufacturers.
    expect(await screen.findByText('Already up to date (3 colors checked)')).toBeInTheDocument();
  });
});
