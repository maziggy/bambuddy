/**
 * Several plates of an alternatives job (#3812).
 *
 * A version group (one print sliced for several printer models) whose
 * versions hold the same plates gets the single-file plate grid instead of a
 * plate dropdown per version. The grid works as for one file: a filament
 * override panel per ticked plate, every ticked plate's filaments checked,
 * a quantity per plate, and the plates grouped in one batch. Each ticked
 * plate becomes its own alternatives job, carrying that plate of every
 * version.
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';
import { PrintModal } from '../../components/PrintModal';
import { sharedPlates } from '../../components/PrintModal/alternativesPlates';

const CANDIDATES = [
  { id: 11, filename: 'x1c.gcode.3mf', sliced_for_model: 'X1C' },
  { id: 12, filename: 'h2d.gcode.3mf', sliced_for_model: 'H2D' },
];

const plate = (index: number, name: string | null = `Plate ${index}`) => ({
  index,
  name,
  objects: ['bracket'],
  filaments: [{ slot_id: 1, type: 'PLA', color: '#FFFFFF' }],
  has_thumbnail: false,
  thumbnail_url: null,
  bed_type: null,
  print_time_seconds: 3600,
  filament_used_grams: 10,
});

const list = (plates: ReturnType<typeof plate>[]) => ({ is_multi_plate: plates.length > 1, plates });

describe('sharedPlates', () => {
  it('matches versions with the same plates', () => {
    expect(sharedPlates([list([plate(1), plate(2)]), list([plate(1), plate(2)])])?.map((p) => p.index)).toEqual([1, 2]);
  });

  it('compares plates in plate order, whatever order they arrive in', () => {
    expect(sharedPlates([list([plate(2), plate(1)]), list([plate(1), plate(2)])])?.map((p) => p.index)).toEqual([1, 2]);
  });

  it('treats two unnamed plates as the same plate', () => {
    expect(sharedPlates([list([plate(1, null), plate(2, null)]), list([plate(1, null), plate(2, null)])])).not.toBeNull();
  });

  it('keeps the dropdowns when the versions differ', () => {
    // Another plate count.
    expect(sharedPlates([list([plate(1), plate(2)]), list([plate(1), plate(2), plate(3)])])).toBeNull();
    // Another name on one plate.
    expect(sharedPlates([list([plate(1), plate(2)]), list([plate(1), plate(2, 'Brim')])])).toBeNull();
    // A named plate against an unnamed one.
    expect(sharedPlates([list([plate(1), plate(2)]), list([plate(1), plate(2, null)])])).toBeNull();
    // Other plate numbers, under the same names.
    expect(sharedPlates([list([plate(1, 'A'), plate(2, 'B')]), list([plate(1, 'A'), plate(3, 'B')])])).toBeNull();
    // A single-plate version.
    expect(sharedPlates([list([plate(1), plate(2)]), list([plate(1)])])).toBeNull();
  });

  it('waits for every version and needs at least two', () => {
    expect(sharedPlates([list([plate(1), plate(2)]), undefined])).toBeNull();
    expect(sharedPlates([list([plate(1), plate(2)])])).toBeNull();
  });
});

describe('PrintModal alternatives with the same plates', () => {
  const PLATES = [1, 2, 3].map((i) => plate(i));
  // Plate 1 prints slot 1 (white PLA), plate 2 slot 1 too, plate 3 slot 2 (black PETG).
  const SLOT_1 = { slot_id: 1, type: 'PLA', color: '#FFFFFF', used_grams: 15, used_meters: 5 };
  const SLOT_2 = { slot_id: 2, type: 'PETG', color: '#000000', used_grams: 20, used_meters: 7 };
  type Override = { slot_id: number; force_color_match: boolean };
  type Posted = {
    quantity: number;
    plate_id?: number;
    batch_id?: number;
    cost_center_id?: number;
    filament_overrides?: unknown;
    variants: Array<{ library_file_id: number; plate_id: number | null; filament_overrides?: Override[] }>;
  };
  type Batch = {
    name: string;
    plates: Array<{ plate_id: number; plate_name: string | null; quantity_target: number; sort_order: number }>;
  };
  let posted: Posted[];
  let batches: Batch[];
  let requirementUrls: string[];

  beforeEach(() => {
    posted = [];
    batches = [];
    requirementUrls = [];
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([
          { id: 1, name: 'X1C-1', model: 'X1C', ip_address: '10.0.0.1', is_active: true, enabled: true },
          { id: 2, name: 'H2D-1', model: 'H2D', ip_address: '10.0.0.2', is_active: true, enabled: true },
        ]),
      ),
      http.get('/api/v1/printers/available-filaments', () =>
        HttpResponse.json([
          { type: 'PLA', color: '#FFFFFF', tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null },
          { type: 'PETG', color: '#000000', tray_info_idx: 'GFG00', tray_sub_brands: 'PETG Basic', extruder_id: null },
        ]),
      ),
      http.get('/api/v1/library/files/:id', ({ params }) =>
        HttpResponse.json({ id: Number(params.id), filename: 'x1c.gcode.3mf', file_type: 'gcode.3mf', sliced_for_model: 'X1C' }),
      ),
      http.get('/api/v1/library/files/:id/plates', ({ params }) =>
        HttpResponse.json({ file_id: Number(params.id), filename: 'x', plates: PLATES, is_multi_plate: true }),
      ),
      http.get('/api/v1/library/files/:id/filament-requirements', ({ request }) => {
        requirementUrls.push(request.url);
        const plateId = new URL(request.url).searchParams.get('plate_id');
        if (plateId === '3') return HttpResponse.json({ filaments: [SLOT_2] });
        if (plateId) return HttpResponse.json({ filaments: [SLOT_1] });
        return HttpResponse.json({ filaments: [SLOT_1, SLOT_2] });
      }),
      http.post('/api/v1/queue/batches', async ({ request }) => {
        batches.push((await request.json()) as Batch);
        return HttpResponse.json({ id: 70 + batches.length, name: 'batch', status: 'active' });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as Posted);
        return HttpResponse.json({ id: posted.length, status: 'pending', variants: [] });
      }),
    );
  });

  function renderAlternatives(extra: { separateJobsAllowed?: boolean } = {}) {
    render(
      <PrintModal
        mode="create"
        libraryFileId={CANDIDATES[0].id}
        variantFiles={CANDIDATES}
        archiveName="bracket"
        onClose={() => {}}
        {...extra}
      />,
    );
  }

  /** The grid's card button for a plate (the card also holds its stepper). */
  const plateCard = (name: string) => screen.getByText(name).closest('button') as HTMLElement;
  const printButton = () => screen.getByRole('button', { name: /^Print$/i });

  /** Ticks plate 3 next to plate 1 (ticked on opening), and waits for both panels. */
  async function tickPlates1And3(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText('Select Plates to Print');
    await user.click(plateCard('Plate 3'));
    await screen.findByText(/Filament Override — Plate 1/);
    await screen.findByText(/Filament Override — Plate 3/);
  }

  it('shows one plate grid instead of a dropdown per version', async () => {
    renderAlternatives();
    expect(await screen.findByText('Select Plates to Print')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Select All 3 Plates' })).toBeInTheDocument();
    expect(screen.queryByLabelText('Plate for x1c.gcode.3mf')).toBeNull();
    expect(screen.queryByLabelText('Plate for h2d.gcode.3mf')).toBeNull();
    // The per-plate steppers own the quantity, as for one file.
    expect(screen.queryByLabelText('Quantity')).toBeNull();
    expect(screen.getByLabelText('Runs of Plate 1')).toBeInTheDocument();
  });

  it('shows a filament override panel per ticked plate, as for one file', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await waitFor(() => expect(screen.getByText('Filament Override')).toBeInTheDocument());

    await tickPlates1And3(user);
    // Not one shared panel for both plates.
    expect(screen.queryByText('Filament Override')).toBeNull();
    // Each plate's panel describes that plate of the file the dialog opened with.
    const plateQueries = requirementUrls.map((url) => new URL(url)).filter((url) => url.searchParams.has('plate_id'));
    expect(plateQueries.every((url) => url.pathname.includes('/library/files/11/'))).toBe(true);
    expect(plateQueries.map((url) => url.searchParams.get('plate_id'))).toEqual(expect.arrayContaining(['1', '3']));
  });

  it("sends each plate's overrides with its own job", async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await tickPlates1And3(user);

    // Force the colour of plate 3's only slot. Plate 1 does not print slot 2.
    const forceBoxes = screen.getAllByRole('checkbox', { name: /force color match/i });
    expect(forceBoxes).toHaveLength(2); // one slot per plate
    await user.click(forceBoxes[1]);

    await user.click(printButton());

    await waitFor(() => expect(posted).toHaveLength(2));
    const [plate1, plate3] = posted;
    expect(plate1.variants.map((v) => v.plate_id)).toEqual([1, 1]);
    for (const variant of plate1.variants) expect(variant.filament_overrides).toBeUndefined();
    expect(plate3.variants.map((v) => v.plate_id)).toEqual([3, 3]);
    for (const variant of plate3.variants) {
      expect(variant.filament_overrides).toEqual([expect.objectContaining({ slot_id: 2, force_color_match: true })]);
    }
  });

  it('queues one job per ticked plate, named by its plate and grouped in one batch', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await tickPlates1And3(user);
    fireEvent.change(screen.getByLabelText('Runs of Plate 3'), { target: { value: '2' } });

    await user.click(printButton());

    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted.map((p) => p.variants.map((v) => [v.library_file_id, v.plate_id]))).toEqual([
      [[11, 1], [12, 1]],
      [[11, 3], [12, 3]],
    ]);
    // The job names its plate, so the order can count its runs by it.
    expect(posted.map((p) => p.plate_id)).toEqual([1, 3]);
    expect(posted.map((p) => p.quantity)).toEqual([1, 2]);
    // One batch for both plates, with a target per plate, as for one file.
    expect(batches).toEqual([
      {
        name: 'x1c · 2 plates',
        plates: [
          { plate_id: 1, plate_name: 'Plate 1', quantity_target: 1, sort_order: 0 },
          { plate_id: 3, plate_name: 'Plate 3', quantity_target: 2, sort_order: 1 },
        ],
      },
    ]);
    expect(posted.map((p) => p.batch_id)).toEqual([71, 71]);
  });

  it('queues one job, in no batch, when one plate is ticked once', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');

    await user.click(plateCard('Plate 2'));
    await user.click(plateCard('Plate 1'));
    // One plate keeps the one filament override panel.
    await waitFor(() => expect(screen.getByText('Filament Override')).toBeInTheDocument());
    await user.click(printButton());

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].variants.map((v) => v.plate_id)).toEqual([2, 2]);
    expect(posted[0].plate_id).toBe(2);
    expect(posted[0].batch_id).toBeUndefined();
    expect(batches).toHaveLength(0);
  });

  it('keeps the ticked plates when the versions are reordered', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await tickPlates1And3(user);
    await user.click(screen.getAllByRole('checkbox', { name: /force color match/i })[1]);

    // The H2D version first now.
    await user.click(screen.getAllByRole('button', { name: /move down/i })[0]);

    // Still the same two plates and their own panels.
    expect(screen.getByText(/Filament Override — Plate 1/)).toBeInTheDocument();
    expect(screen.getByText(/Filament Override — Plate 3/)).toBeInTheDocument();
    await user.click(printButton());

    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted.map((p) => p.variants.map((v) => [v.library_file_id, v.plate_id]))).toEqual([
      [[12, 1], [11, 1]],
      [[12, 3], [11, 3]],
    ]);
    // Plate 3's override still goes with plate 3, on both versions.
    for (const variant of posted[1].variants) {
      expect(variant.filament_overrides).toEqual([expect.objectContaining({ slot_id: 2, force_color_match: true })]);
    }
    for (const variant of posted[0].variants) expect(variant.filament_overrides).toBeUndefined();
  });

  it('keeps the plates of a refusal unqueued, so a second Print queues only those, into the same batch', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');
    await user.click(screen.getByRole('button', { name: 'Select All 3 Plates' }));
    await screen.findByText(/Filament Override — Plate 3/);

    // Plate 1 goes in, plate 2 is refused once, plate 3 is never sent.
    let refused = false;
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        const body = (await request.json()) as Posted;
        if (body.plate_id === 2 && !refused) {
          refused = true;
          return HttpResponse.json({ detail: 'Queue refused' }, { status: 400 });
        }
        posted.push(body);
        return HttpResponse.json({ id: posted.length, status: 'pending', variants: [] });
      }),
    );
    await user.click(printButton());
    await waitFor(() => expect(posted).toHaveLength(1));
    await waitFor(() => expect(printButton()).toBeEnabled());

    await user.click(printButton());
    await waitFor(() => expect(posted).toHaveLength(3));
    expect(posted.map((p) => p.variants[0].plate_id)).toEqual([1, 2, 3]);
    expect(batches).toHaveLength(1);
    expect(posted.map((p) => p.batch_id)).toEqual([71, 71, 71]);
  });

  it('leaves the plates picked for separate jobs alone', async () => {
    const user = userEvent.setup();
    // A File Manager selection may be queued either way (#3462).
    renderAlternatives({ separateJobsAllowed: true });
    await screen.findByText('Select Plates to Print');

    await user.click(screen.getByRole('radio', { name: 'Separate jobs' }));
    const h2dPlate = await screen.findByLabelText('Plate for h2d.gcode.3mf');
    await user.selectOptions(h2dPlate, '2');

    await user.click(screen.getByRole('radio', { name: 'Alternatives' }));
    await screen.findByText('Select Plates to Print');
    await user.click(plateCard('Plate 3'));
    await screen.findByText(/Filament Override — Plate 3/);

    await user.click(screen.getByRole('radio', { name: 'Separate jobs' }));
    expect(await screen.findByLabelText('Plate for h2d.gcode.3mf')).toHaveValue('2');
    expect(screen.getByLabelText('Plate for x1c.gcode.3mf')).toHaveValue('1');

    // And back again: the grid kept its own choice.
    await user.click(screen.getByRole('radio', { name: 'Alternatives' }));
    await screen.findByText(/Filament Override — Plate 3/);
    expect(screen.getByText(/Filament Override — Plate 1/)).toBeInTheDocument();
  });

  describe('with billing on', () => {
    afterEach(() => setAuthToken(null));

    it('sends the cost center with every job', async () => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/settings/', () =>
          HttpResponse.json({ currency: 'USD', default_filament_cost: 25, billing_enabled: true }),
        ),
        http.get('/api/v1/finance/cost-centers/mine', () =>
          HttpResponse.json([
            { id: 42, name: 'Lab', is_private: false, owner_user_id: null, is_active: true, can_print: true },
          ]),
        ),
      );
      const user = userEvent.setup();
      renderAlternatives();
      await tickPlates1And3(user);

      await waitFor(() => expect(printButton()).toBeEnabled());
      await user.click(printButton());

      await waitFor(() => expect(posted).toHaveLength(2));
      expect(posted.map((p) => p.cost_center_id)).toEqual([42, 42]);
    });
  });

  describe("with a filament the user's group may not print", () => {
    const BANNER = "This file uses a filament your group can't print with: PETG (GFG03)";
    afterEach(() => setAuthToken(null));

    beforeEach(() => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({
            id: 7,
            username: 'student',
            is_admin: false,
            permissions: ['printers:read', 'queue:create', 'library:read'],
            filament_policies: [
              { group: 'Students', mode: 'block', rules: [{ match: 'filament_id', value: 'GFG03' }] },
            ],
          }),
        ),
        // Only plate 3 prints the blocked PETG.
        http.get('/api/v1/library/files/:id/filament-requirements', ({ request }) => {
          const plateId = new URL(request.url).searchParams.get('plate_id');
          if (plateId === '3') return HttpResponse.json({ filaments: [{ ...SLOT_2, tray_info_idx: 'GFG03' }] });
          return HttpResponse.json({ filaments: [SLOT_1] });
        }),
      );
    });

    it('checks every ticked plate, not only the first', async () => {
      const user = userEvent.setup();
      renderAlternatives();
      await screen.findByText('Select Plates to Print');
      await waitFor(() => expect(printButton()).toBeEnabled());

      await user.click(plateCard('Plate 3'));
      expect(await screen.findByRole('alert')).toHaveTextContent(BANNER);
      expect(printButton()).toBeDisabled();

      // Unticking the plate clears it.
      await user.click(plateCard('Plate 3'));
      await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
      await waitFor(() => expect(printButton()).toBeEnabled());
      await user.click(printButton());
      await waitFor(() => expect(posted).toHaveLength(1));
      expect(posted[0].variants.map((v) => v.plate_id)).toEqual([1, 1]);
    });
  });
});
