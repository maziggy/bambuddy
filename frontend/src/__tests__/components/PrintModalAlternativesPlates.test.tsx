/**
 * Several plates of an alternatives job (#3812).
 *
 * A version group (one print sliced for several printer models) whose
 * versions hold the same plates gets the single-file plate grid instead of a
 * plate dropdown per version. Each ticked plate becomes its own alternatives
 * job, carrying the matching plate of every version and that plate's own
 * quantity.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintModal } from '../../components/PrintModal';
import { matchingPlates, sharedPlateLayout } from '../../components/PrintModal/alternativesPlates';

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

describe('sharedPlateLayout', () => {
  it('matches versions with the same plate count and names', () => {
    const layout = sharedPlateLayout([list([plate(1), plate(2)]), list([plate(1), plate(2)])]);
    expect(layout?.map((plates) => plates.map((p) => p.index))).toEqual([[1, 2], [1, 2]]);
  });

  it('compares plates in index order, whatever order they arrive in', () => {
    const layout = sharedPlateLayout([list([plate(2), plate(1)]), list([plate(1), plate(2)])]);
    expect(layout?.[0].map((p) => p.index)).toEqual([1, 2]);
  });

  it('treats two unnamed plates as the same plate', () => {
    expect(sharedPlateLayout([list([plate(1, null), plate(2, null)]), list([plate(1, null), plate(2, null)])])).not.toBeNull();
  });

  it('keeps the dropdowns when the versions differ', () => {
    // Another plate count.
    expect(sharedPlateLayout([list([plate(1), plate(2)]), list([plate(1), plate(2), plate(3)])])).toBeNull();
    // Another name on one plate.
    expect(sharedPlateLayout([list([plate(1), plate(2)]), list([plate(1), plate(2, 'Brim')])])).toBeNull();
    // A named plate against an unnamed one.
    expect(sharedPlateLayout([list([plate(1), plate(2)]), list([plate(1), plate(2, null)])])).toBeNull();
    // A single-plate version.
    expect(sharedPlateLayout([list([plate(1), plate(2)]), list([plate(1)])])).toBeNull();
  });

  it('waits for every version and needs at least two', () => {
    expect(sharedPlateLayout([list([plate(1), plate(2)]), undefined])).toBeNull();
    expect(sharedPlateLayout([list([plate(1), plate(2)])])).toBeNull();
  });
});

describe('matchingPlates', () => {
  it('picks the plate in the same position of every version', () => {
    const layout = { 11: [plate(1), plate(2)], 12: [plate(4), plate(5)] };
    expect(matchingPlates(layout, 11, 2)).toEqual({ 11: 2, 12: 5 });
  });

  it('matches nothing for a plate the reference version does not have', () => {
    expect(matchingPlates({ 11: [plate(1), plate(2)] }, 11, 9)).toEqual({});
  });
});

describe('PrintModal alternatives with the same plates', () => {
  const PLATES = [1, 2, 3].map((i) => plate(i));
  type Posted = {
    quantity: number;
    filament_overrides?: unknown;
    variants: Array<{ library_file_id: number; plate_id: number | null; filament_overrides?: unknown }>;
  };
  let posted: Posted[];
  let failNextPost: boolean;

  beforeEach(() => {
    posted = [];
    failNextPost = false;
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
          { type: 'PLA', color: '#00FF00', tray_info_idx: 'GFA01', tray_sub_brands: 'PLA Matte', extruder_id: null },
        ]),
      ),
      http.get('/api/v1/library/files/:id', ({ params }) =>
        HttpResponse.json({ id: Number(params.id), filename: 'x1c.gcode.3mf', file_type: 'gcode.3mf', sliced_for_model: 'X1C' }),
      ),
      http.get('/api/v1/library/files/:id/plates', ({ params }) =>
        HttpResponse.json({ file_id: Number(params.id), filename: 'x', plates: PLATES, is_multi_plate: true }),
      ),
      http.get('/api/v1/library/files/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ slot_id: 1, type: 'PLA', color: '#FFFFFF', used_grams: 15, used_meters: 5 }] }),
      ),
      http.post('/api/v1/queue/', async ({ request }) => {
        if (failNextPost) {
          failNextPost = false;
          return HttpResponse.json({ detail: 'Queue refused' }, { status: 400 });
        }
        posted.push((await request.json()) as Posted);
        return HttpResponse.json({ id: posted.length, status: 'pending', variants: [] });
      }),
    );
  });

  function renderAlternatives() {
    render(
      <PrintModal
        mode="create"
        libraryFileId={CANDIDATES[0].id}
        variantFiles={CANDIDATES}
        archiveName="bracket"
        onClose={() => {}}
      />,
    );
  }

  /** The grid's card button for a plate (the card also holds its stepper). */
  const plateCard = (name: string) => screen.getByText(name).closest('button') as HTMLElement;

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

  it('queues one job per ticked plate, with every version on that plate and its own quantity', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');
    await screen.findByText('Filament Override');

    await user.click(plateCard('Plate 3'));
    // Several plates: no filament override, as for several plates of one file.
    await waitFor(() => expect(screen.queryByText('Filament Override')).toBeNull());
    fireEvent.change(screen.getByLabelText('Runs of Plate 3'), { target: { value: '2' } });

    await user.click(screen.getByRole('button', { name: /^Print$/i }));

    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted.map((p) => p.variants.map((v) => [v.library_file_id, v.plate_id]))).toEqual([
      [[11, 1], [12, 1]],
      [[11, 3], [12, 3]],
    ]);
    expect(posted.map((p) => p.quantity)).toEqual([1, 2]);
    for (const job of posted) {
      for (const variant of job.variants) expect(variant.filament_overrides).toBeUndefined();
    }
  });

  it('queues one job on the matching plate of every version when one plate is ticked', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');

    await user.click(plateCard('Plate 1'));
    await user.click(plateCard('Plate 2'));
    // One plate keeps the filament override panel.
    expect(await screen.findByText('Filament Override')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /^Print$/i }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].variants.map((v) => v.plate_id)).toEqual([2, 2]);
  });

  it('cannot print with no plate ticked', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');

    await user.click(plateCard('Plate 1'));
    expect(screen.getByRole('button', { name: /^Print$/i })).toBeDisabled();
  });

  it('keeps the plates a refusal left unqueued, so a second Print queues only those', async () => {
    const user = userEvent.setup();
    renderAlternatives();
    await screen.findByText('Select Plates to Print');
    await user.click(screen.getByRole('button', { name: 'Select All 3 Plates' }));

    // Plate 1 goes in, plate 2 is refused, plate 3 is never sent.
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        const body = (await request.json()) as Posted;
        if (body.variants[0].plate_id === 2 && !posted.some((p) => p.variants[0].plate_id === 2) && !failNextPost) {
          failNextPost = true;
          return HttpResponse.json({ detail: 'Queue refused' }, { status: 400 });
        }
        posted.push(body);
        return HttpResponse.json({ id: posted.length, status: 'pending', variants: [] });
      }),
    );
    await user.click(screen.getByRole('button', { name: /^Print$/i }));
    await waitFor(() => expect(posted).toHaveLength(1));
    await waitFor(() => expect(screen.getByRole('button', { name: /^Print$/i })).toBeEnabled());

    await user.click(screen.getByRole('button', { name: /^Print$/i }));
    await waitFor(() => expect(posted).toHaveLength(3));
    expect(posted.map((p) => p.variants[0].plate_id)).toEqual([1, 2, 3]);
  });
});
