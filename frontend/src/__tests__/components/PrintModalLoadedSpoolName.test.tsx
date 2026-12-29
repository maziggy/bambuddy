/**
 * PrintModal: a loaded filament of an "Any <model>" job goes by the colour name of
 * the inventory spool assigned to its tray, and is saved under it (#4093).
 *
 * A third-party spool reports only a hex, which reads as Bambu's nearest
 * catalogue colour: a PolyTerra Charcoal Black was offered as "Dark Gray".
 */

import { describe, it, expect, afterEach } from 'vitest';
import { screen, waitFor, fireEvent, within, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintModal } from '../../components/PrintModal';

const PRINTERS = [1, 2, 3].map((id) => ({ id, name: `A1 ${id}`, model: 'A1', ip_address: `10.0.0.${id}`, enabled: true, is_active: true }));

const AVAILABLE = [
  { type: 'PLA', color: '#2F2E30FF', tray_info_idx: 'GFL99', tray_sub_brands: '', extruder_id: null, color_name: 'Charcoal Black' },
  { type: 'PLA', color: '#F4EFEBFF', tray_info_idx: 'GFA01', tray_sub_brands: 'PLA Matte', extruder_id: null, color_name: null },
  // A Bambu tag's colour code is not a name.
  { type: 'PLA', color: '#FF0000FF', tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null, color_name: 'A00-R0' },
];

const PLATES = {
  is_multi_plate: true,
  plates: [1, 2, 3].map((index) => ({
    index,
    name: `Plate ${index}`,
    has_thumbnail: false,
    thumbnail_url: null,
    objects: ['A'],
    filaments: [{ type: 'PLA', color: '#000000' }],
    print_time_seconds: 600,
    filament_used_grams: 50,
  })),
};

const REQS = [{ slot_id: 3, type: 'PLA', color: '#000000', tray_info_idx: 'GFA00', used_grams: 20, used_meters: 6 }];

type Body = { filament_overrides?: Array<Record<string, unknown>> | null; plate_id?: number | null };
let patched: Body[];

function mockBackend(available: unknown[] = AVAILABLE) {
  patched = [];
  server.use(
    http.get('/api/v1/settings/', () => HttpResponse.json({ filament_override_inventory: false })),
    http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
    http.get('/api/v1/printers/available-filaments', () => HttpResponse.json(available)),
    http.get('/api/v1/printers/inventory-filaments', () => HttpResponse.json({ inventory_available: true, filaments: [] })),
    http.get('/api/v1/library/files/:id', () =>
      HttpResponse.json({ id: 7, filename: 'Rudolf.3mf', sliced_for_model: 'A1', file_metadata: { sliced_for_model: 'A1' } }),
    ),
    http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json(PLATES)),
    http.get('/api/v1/library/files/:id/filament-requirements', () => HttpResponse.json({ filaments: REQS })),
    http.patch('/api/v1/queue/:id', async ({ request }) => {
      patched.push((await request.json()) as Body);
      return HttpResponse.json({ id: 419, status: 'pending' });
    }),
  );
}

// Plate 3 of a library file, waiting on its forced Black.
const job = (overrides: Array<Record<string, unknown>>) =>
  ({
    id: 419,
    printer_id: null,
    target_model: 'A1',
    status: 'pending',
    archive_id: null,
    library_file_id: 7,
    manual_start: false,
    plate_id: 3,
    ams_mapping: null,
    filament_overrides: overrides,
  }) as never;

const BLACK = { slot_id: 3, type: 'PLA', color: '#000000', color_name: 'Black', force_color_match: true };

const submit = (user: ReturnType<typeof userEvent.setup>) =>
  user.click(document.querySelector('button[type="submit"]') as HTMLElement);

afterEach(() => cleanup());

describe('PrintModal: a model job changes its colour to a loaded spool', () => {
  it('offers the loaded spool under its own colour name and saves it, forced', async () => {
    mockBackend();
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" libraryFileId={7} archiveName="Rudolf" queueItem={job([BLACK])} onClose={() => {}} />);
    const trigger = await screen.findByRole('combobox', { name: /filament override for/i });
    fireEvent.click(trigger);
    const listbox = await waitFor(() => screen.getByRole('listbox'));
    fireEvent.click(within(listbox).getByText('PLA (Charcoal Black)'));
    expect(trigger.textContent).toMatch(/Charcoal Black/);
    expect((screen.getByRole('checkbox', { name: /force color match/i }) as HTMLInputElement).checked).toBe(true);
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].plate_id).toBe(3);
    expect(patched[0].filament_overrides).toEqual([
      { slot_id: 3, type: 'PLA', color: '#2F2E30FF', color_name: 'Charcoal Black', force_color_match: true },
    ]);
  });

  it('opens a job saved with that spool on its row, named as the spool', async () => {
    mockBackend();
    render(
      <PrintModal
        mode="edit-queue-item"
        libraryFileId={7}
        archiveName="Rudolf"
        queueItem={job([{ ...BLACK, color: '#2F2E30FF', color_name: 'Charcoal Black' }])}
        onClose={() => {}}
      />,
    );
    const trigger = await screen.findByRole('combobox', { name: /filament override for/i });
    await waitFor(() => expect(trigger.textContent).toBe('PLA (Charcoal Black)'));
  });

  describe('two loaded filaments of the same type and colour', () => {
    const SAME_HEX = [
      { type: 'PLA', color: '#FFFFFFFF', tray_info_idx: 'GFL99', tray_sub_brands: '', extruder_id: null, color_name: 'Snow White' },
      { type: 'PLA', color: '#FFFFFFFF', tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null, color_name: 'Jade White' },
      { type: 'PLA', color: '#FFFFFFFF', tray_info_idx: 'GFA01', tray_sub_brands: 'PLA Matte', extruder_id: null, color_name: null },
    ];

    it.each([
      ['PLA (Snow White)', 'Snow White'],
      ['PLA Basic (Jade White)', 'Jade White'],
      ['PLA Matte (White)', 'White'],
    ])('picking %s shows and saves that one', async (label, name) => {
      mockBackend(SAME_HEX);
      const user = userEvent.setup();
      render(<PrintModal mode="edit-queue-item" libraryFileId={7} archiveName="Rudolf" queueItem={job([BLACK])} onClose={() => {}} />);
      const trigger = await screen.findByRole('combobox', { name: /filament override for/i });
      fireEvent.click(trigger);
      const listbox = await waitFor(() => screen.getByRole('listbox'));
      fireEvent.click(within(listbox).getByText(label));
      expect(trigger.textContent).toBe(label);
      await submit(user);

      await waitFor(() => expect(patched).toHaveLength(1));
      expect(patched[0].filament_overrides).toEqual([
        { slot_id: 3, type: 'PLA', color: '#FFFFFFFF', color_name: name, force_color_match: true },
      ]);
    });

    it.each([
      ['Jade White', 'PLA Basic (Jade White)'],
      ['White', 'PLA Matte (White)'],
      ['A name no tray has', 'PLA (Snow White)'],
    ])('a job saved with %s opens on %s', async (name, label) => {
      mockBackend(SAME_HEX);
      const stored = { ...BLACK, color: '#FFFFFFFF', color_name: name };
      render(<PrintModal mode="edit-queue-item" libraryFileId={7} archiveName="Rudolf" queueItem={job([stored])} onClose={() => {}} />);
      const trigger = await screen.findByRole('combobox', { name: /filament override for/i });
      await waitFor(() => expect(trigger.textContent).toBe(label));
    });
  });

  it('names a tray without an assigned spool, or with only a colour code, from its hex', async () => {
    mockBackend();
    render(<PrintModal mode="edit-queue-item" libraryFileId={7} archiveName="Rudolf" queueItem={job([BLACK])} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('combobox', { name: /filament override for/i }));
    const listbox = await waitFor(() => screen.getByRole('listbox'));
    expect(within(listbox).getByText('PLA Matte (White)')).toBeInTheDocument();
    expect(within(listbox).queryByText(/A00-R0/)).not.toBeInTheDocument();
  });
});
