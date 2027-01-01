/**
 * Tests for the QueuePage component.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { QueuePage } from '../../pages/QueuePage';
import { formatRelativeTime } from '../../utils/date';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';
import i18n from '../../i18n';
import { setColorCatalog, __resetColorCatalogForTests } from '../../utils/colors';

// Mock queue data
const mockQueueItems = [
  {
    id: 1,
    printer_id: 1,
    archive_id: 1,
    position: 1,
    status: 'pending',
    scheduled_time: null,
    require_previous_success: false,
    auto_off_after: false,
    manual_start: false,
    ams_mapping: null,
    plate_id: null,
    bed_levelling: 'on',
    flow_cali: 'off',
    vibration_cali: true,
    layer_inspect: false,
    timelapse: false,
    use_ams: true,
    started_at: null,
    completed_at: null,
    error_message: null,
    created_at: '2024-01-01T00:00:00Z',
    archive_name: 'Test Print 1',
    archive_thumbnail: '/thumb1.png',
    printer_name: 'Test Printer',
    print_time_seconds: 3600,
  },
  {
    id: 2,
    printer_id: 1,
    archive_id: 2,
    position: 2,
    status: 'printing',
    scheduled_time: null,
    require_previous_success: false,
    auto_off_after: true,
    manual_start: false,
    ams_mapping: null,
    plate_id: null,
    bed_levelling: 'on',
    flow_cali: 'off',
    vibration_cali: true,
    layer_inspect: false,
    timelapse: false,
    use_ams: true,
    started_at: '2024-01-01T10:00:00Z',
    completed_at: null,
    error_message: null,
    created_at: '2024-01-01T00:00:00Z',
    archive_name: 'Active Print',
    archive_thumbnail: '/thumb2.png',
    printer_name: 'Test Printer',
    print_time_seconds: 7200,
  },
  {
    id: 3,
    printer_id: 1,
    archive_id: 3,
    position: 3,
    status: 'completed',
    scheduled_time: null,
    require_previous_success: false,
    auto_off_after: false,
    manual_start: false,
    ams_mapping: null,
    plate_id: null,
    bed_levelling: 'on',
    flow_cali: 'off',
    vibration_cali: true,
    layer_inspect: false,
    timelapse: false,
    use_ams: true,
    started_at: '2024-01-01T08:00:00Z',
    completed_at: '2024-01-01T09:00:00Z',
    error_message: null,
    created_at: '2024-01-01T00:00:00Z',
    archive_name: 'Completed Print',
    archive_thumbnail: '/thumb3.png',
    printer_name: 'Test Printer',
    print_time_seconds: 1800,
  },
];

const mockPrinters = [
  {
    id: 1,
    name: 'Test Printer',
    ip_address: '192.168.1.100',
    serial_number: 'TESTSERIAL0001',
    access_code: '12345678',
    model: 'X1C',
    enabled: true,
    created_at: '2024-01-01T00:00:00Z',
  },
];

const HISTORY_STATUSES = ['completed', 'failed', 'skipped', 'cancelled'];

type MockItem = { id: number; status: string; completed_at?: string | null; created_at?: string | null };

// Serves one list of items the way the backend splits it: the active list on
// /queue/ (by its status filter) and the paged, newest-first history on
// /queue/history.
function serveQueue(items: MockItem[]) {
  return [
    http.get('/api/v1/queue/', ({ request }) => {
      const status = new URL(request.url).searchParams.get('status');
      const wanted = status ? status.split(',') : null;
      return HttpResponse.json(wanted ? items.filter((i) => wanted.includes(i.status)) : items);
    }),
    http.get('/api/v1/queue/history', ({ request }) => {
      const params = new URL(request.url).searchParams;
      const limit = Number(params.get('limit') ?? 50);
      const when = (i: MockItem) => Date.parse(i.completed_at || i.created_at || '') || 0;
      const history = items
        .filter((i) => HISTORY_STATUSES.includes(i.status))
        .sort((a, b) => when(b) - when(a));
      return HttpResponse.json({ items: history.slice(0, limit), total: history.length, locations: [] });
    }),
  ];
}

describe('QueuePage', () => {
  beforeEach(() => {
    // Mock localStorage.getItem to return expected defaults for queue page
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => {
      if (key === 'queue.historyCollapsed') return 'false'; // expanded
      if (key === 'queue.viewMode') return 'list';
      return null;
    });

    // Setup MSW handlers for this test
    server.use(
      ...serveQueue(mockQueueItems),
      http.get('/api/v1/printers/', () => {
        return HttpResponse.json(mockPrinters);
      }),
      http.delete('/api/v1/queue/:id', () => {
        return HttpResponse.json({ success: true });
      }),
      http.post('/api/v1/queue/:id/cancel', () => {
        return HttpResponse.json({ success: true });
      }),
      http.post('/api/v1/queue/:id/start', () => {
        return HttpResponse.json({ success: true });
      }),
      http.post('/api/v1/queue/:id/stop', () => {
        return HttpResponse.json({ success: true });
      }),
      http.post('/api/v1/queue/reorder', () => {
        return HttpResponse.json({ success: true });
      })
    );
  });

  describe('rendering', () => {
    it('renders the page title', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Print Queue')).toBeInTheDocument();
      });
    });

    it('renders the page description', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Schedule and manage your print jobs')).toBeInTheDocument();
      });
    });

    it('shows summary cards', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        // Check for the page title (Print Queue is the h1)
        expect(screen.getByText('Print Queue')).toBeInTheDocument();
      });
    });

    it('shows filter dropdowns', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('All Printers')).toBeInTheDocument();
        expect(screen.getByText('All Status')).toBeInTheDocument();
      });
    });
  });

  describe('queue items display', () => {
    it('shows pending queue items', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Test Print 1')).toBeInTheDocument();
      });
    });

    it('shows active printing items', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Active Print')).toBeInTheDocument();
        expect(screen.getByText('Currently Printing')).toBeInTheDocument();
      });
    });

    it('says when a slot printed in another colour than the file asks for (#3279)', async () => {
      const printing = {
        ...mockQueueItems[1],
        id: 91,
        color_substitutions: [{ slot_id: 1, type: 'PLA', wanted: '#A4AAAC', got: '#000000', tray: 1 }],
      };
      const done = {
        ...mockQueueItems[0],
        id: 92,
        status: 'completed',
        completed_at: '2024-01-02T00:00:00Z',
        color_substitutions: [{ slot_id: 2, type: 'PLA', wanted: '#FFFFFF', got: '#FF0000', tray: 3 }],
      };
      server.use(...serveQueue([printing, done] as MockItem[]));

      render(<QueuePage />);

      const badge = await screen.findByText(/^Slot 1 printed in .*\(#000000\), the file asks for .*\(#A4AAAC\)$/);
      expect(badge.closest('p')).toHaveAttribute(
        'title',
        expect.stringContaining('different colour than the one in the file'),
      );

      // The History tab draws finished jobs with the compact row.
      await userEvent.setup().click(await screen.findByRole('button', { name: /^History/ }));
      expect(await screen.findByText(/^Slot 2 printed in .*\(#FF0000\), the file asks for .*\(#FFFFFF\)$/)).toBeInTheDocument();
    });

    it('shows no colour note for a job that printed in its colours', async () => {
      render(<QueuePage />);
      await screen.findByText('Test Print 1');
      expect(screen.queryByText(/printed in .*, the file asks for/)).not.toBeInTheDocument();
    });

    it('links a File Manager job to the File Manager, pointing at the file (#3336)', async () => {
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([
            { ...mockQueueItems[0], id: 90, archive_id: null, archive_name: null, library_file_id: 13, library_file_name: 'From the library' },
          ]),
        ),
      );

      render(<QueuePage />);
      await screen.findByText('From the library');

      // /library is no route at all: the page came up empty.
      expect(screen.getByTitle('View in File Manager')).toHaveAttribute('href', '/files?highlight=13');
    });

    it('links an archive job to its archive', async () => {
      render(<QueuePage />);
      await screen.findByText('Test Print 1');

      expect(screen.getAllByTitle('View archive').map((a) => a.getAttribute('href'))).toContain('/archives?highlight=1');
    });

    describe('larger thumbnail on hover (#3313)', () => {
      const realMatchMedia = window.matchMedia;
      beforeEach(() => {
        window.matchMedia = ((query: string) => ({ ...realMatchMedia(query), matches: true })) as typeof window.matchMedia;
      });
      afterEach(() => {
        window.matchMedia = realMatchMedia;
      });

      function hoverThumbnail(archiveId: number) {
        const thumb = document.querySelector(`img[src*="/archives/${archiveId}/thumbnail"]`) as HTMLElement;
        fireEvent.mouseEnter(thumb.parentElement as HTMLElement);
      }

      it('shows on a queue card', async () => {
        render(<QueuePage />);
        await screen.findByText('Test Print 1');

        hoverThumbnail(1);

        expect(screen.getByTestId('thumbnail-hover-preview').getAttribute('src')).toContain('/archives/1/thumbnail');
      });

      it('shows on a history row', async () => {
        render(<QueuePage />);
        await userEvent.setup().click(await screen.findByRole('button', { name: /^History/ }));
        await screen.findByText('Completed Print');

        hoverThumbnail(3);

        expect(screen.getByTestId('thumbnail-hover-preview').getAttribute('src')).toContain('/archives/3/thumbnail');
      });
    });

    it('shows the queue override colour instead of the original 3MF colour (#3132)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 82,
        printer_id: null,
        target_model: 'P2S',
        archive_id: null,
        library_file_id: 13,
        archive_name: null,
        library_file_name: 'Override colour test',
        plate_id: 1,
        filament_used_grams: 23.66,
        filament_type: 'PLA',
        filament_color: '#7C4B00',
        filament_overrides: [
          {
            slot_id: 1,
            type: 'PLA',
            color: '#C2BAA7FF',
            color_name: 'Bone White',
            force_color_match: false,
          },
        ],
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/13/plates', () =>
          HttpResponse.json({
            file_id: 13,
            filename: 'override-colour.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3095,
                filament_used_grams: 23.66,
                filaments: [
                  {
                    slot_id: 1,
                    type: 'PLA',
                    color: '#7C4B00',
                    used_grams: 23.7,
                    used_meters: 7.93,
                  },
                ],
              },
            ],
            is_multi_plate: false,
          }),
        ),
      );

      render(<QueuePage />);

      const colourName = await screen.findByText('PLA · Bone White');
      const row = colourName.closest('.group');

      expect(row).not.toBeNull();
      expect(within(row as HTMLElement).getByTestId('filament-swatch')).toHaveAttribute(
        'title',
        '#C2BAA7',
      );
    });

    it('names the material in front of the colour of an unmapped slot (#3742)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 89,
        printer_id: null,
        target_model: 'P2S',
        archive_id: null,
        library_file_id: 20,
        archive_name: null,
        library_file_name: 'Material type test',
        plate_id: 1,
        filament_overrides: [
          { slot_id: 1, type: 'PLA', color: '#C2BAA7FF', color_name: 'Bone White', force_color_match: false },
          { slot_id: 2, type: 'PETG', color: '#8E351BFF', color_name: 'Caramel', force_color_match: false },
        ],
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/20/plates', () => HttpResponse.json({ detail: 'Not found' }, { status: 404 })),
      );

      render(<QueuePage />);

      const row = (await screen.findByText('Material type test')).closest('.group') as HTMLElement;
      // Two jobs in the same colour can need different spools; the material
      // tells the user which one to load before the job starts.
      expect(await within(row).findByText('PLA · Bone White')).toBeInTheDocument();
      expect(within(row).getByText('PETG · Caramel')).toBeInTheDocument();
    });

    it('shows the resolved AMS slot and bound spool when a physical mapping is stored (#3132)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 85,
        printer_id: 1,
        printer_name: 'Test Printer',
        archive_id: null,
        library_file_id: 16,
        archive_name: null,
        library_file_name: 'Resolved AMS mapping test',
        plate_id: 1,
        ams_mapping: [1],
        filament_overrides: [
          {
            slot_id: 1,
            type: 'PLA',
            color: '#8E351BFF',
            color_name: 'Caramel',
            force_color_match: false,
          },
        ],
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/16/plates', () =>
          HttpResponse.json({
            file_id: 16,
            filename: 'resolved-mapping.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3600,
                filament_used_grams: 20,
                filaments: [
                  {
                    slot_id: 1,
                    type: 'PLA',
                    color: '#7C4B00',
                    used_grams: 20,
                    used_meters: 6.7,
                  },
                ],
              },
            ],
            is_multi_plate: false,
          }),
        ),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({
            id: 1,
            name: 'Test Printer',
            connected: true,
            state: 'IDLE',
            ams: [
              {
                id: 0,
                // Regular AMS units expose four tray records. Keeping all four
                // here matters because buildLoadedFilaments distinguishes a
                // regular AMS from a single-slot AMS-HT by tray count.
                tray: [
                  { id: 0, tray_type: null },
                  {
                    id: 1,
                    tray_type: 'PLA',
                    tray_color: 'C2BAA7FF',
                    tray_sub_brands: 'PLA Basic',
                    tray_info_idx: 'GFA00',
                    remain: 80,
                  },
                  { id: 2, tray_type: null },
                  { id: 3, tray_type: null },
                ],
              },
            ],
            vt_tray: [],
            nozzles: [],
            ams_extruder_map: {},
          }),
        ),
        http.get('/api/v1/printers/:id/inventory-remain', () =>
          HttpResponse.json({
            inventory_remain_g: { '1': 800 },
            slot_materials: [
              {
                ams_id: 0,
                tray_id: 1,
                global_tray_id: 1,
                material_key: 'PLA|basic|bone-white',
                remaining_g: 800,
                extruder: 0,
                spool: {
                  brand: 'eSUN',
                  material: 'PLA',
                  subtype: 'Basic',
                  color_name: 'Bone White',
                  rgba: 'C2BAA7FF',
                },
              },
            ],
          }),
        ),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Resolved AMS mapping test');
      const row = name.closest('.group');
      expect(row).not.toBeNull();

      await waitFor(() => {
        expect(
          within(row as HTMLElement).getByText('A2 · eSUN PLA Basic · Bone White'),
        ).toBeInTheDocument();
      });
      expect(within(row as HTMLElement).queryByText(/Caramel/)).not.toBeInTheDocument();
    });

    it('resolves a mapped tray on a second regular AMS unit (#3132)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 86,
        printer_id: 1,
        printer_name: 'Test Printer',
        archive_id: null,
        library_file_id: 17,
        archive_name: null,
        library_file_name: 'Second AMS mapping test',
        plate_id: 1,
        ams_mapping: [5],
        filament_overrides: null,
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/17/plates', () =>
          HttpResponse.json({
            file_id: 17,
            filename: 'second-ams.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3600,
                filament_used_grams: 20,
                filaments: [
                  {
                    slot_id: 1,
                    type: 'PLA',
                    color: '#111111',
                    used_grams: 20,
                    used_meters: 6.7,
                  },
                ],
              },
            ],
            is_multi_plate: false,
          }),
        ),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({
            id: 1,
            name: 'Test Printer',
            connected: true,
            state: 'IDLE',
            ams: [
              {
                id: 1,
                tray: [
                  { id: 0, tray_type: null },
                  {
                    id: 1,
                    tray_type: 'PLA',
                    tray_color: 'C2BAA7FF',
                    tray_sub_brands: 'PLA Basic',
                    tray_info_idx: 'GFA00',
                    remain: 80,
                  },
                  { id: 2, tray_type: null },
                  { id: 3, tray_type: null },
                ],
              },
            ],
            vt_tray: [],
            nozzles: [],
            ams_extruder_map: {},
          }),
        ),
        http.get('/api/v1/printers/:id/inventory-remain', () =>
          HttpResponse.json({
            inventory_remain_g: { '5': 800 },
            slot_materials: [
              {
                ams_id: 1,
                tray_id: 1,
                global_tray_id: 5,
                material_key: 'PLA|basic|bone-white',
                remaining_g: 800,
                extruder: 0,
                spool: {
                  brand: 'eSUN',
                  material: 'PLA',
                  subtype: 'Basic',
                  color_name: 'Bone White',
                  rgba: 'C2BAA7FF',
                },
              },
            ],
          }),
        ),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Second AMS mapping test');
      const row = name.closest('.group');
      expect(row).not.toBeNull();

      await waitFor(() => {
        expect(
          within(row as HTMLElement).getByText('B2 · eSUN PLA Basic · Bone White'),
        ).toBeInTheDocument();
      });
    });

    it('falls back to the selected plate 3MF colour when there is no override (#3132)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 83,
        printer_id: null,
        target_model: 'P2S',
        archive_id: null,
        library_file_id: 14,
        archive_name: null,
        library_file_name: 'Original colour test',
        plate_id: 1,
        filament_color: '#FFFFFF',
        filament_overrides: null,
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/14/plates', () =>
          HttpResponse.json({
            file_id: 14,
            filename: 'original-colour.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3600,
                filament_used_grams: 20,
                filaments: [
                  {
                    slot_id: 1,
                    type: 'PLA',
                    color: '#7C4B00',
                    used_grams: 20,
                    used_meters: 6.7,
                  },
                ],
              },
            ],
            is_multi_plate: false,
          }),
        ),
      );

      render(<QueuePage />);

      await screen.findByText('Original colour test');
      const row = screen.getByText('Original colour test').closest('.group');

      expect(row).not.toBeNull();
      await waitFor(() => {
        expect(within(row as HTMLElement).getByTestId('filament-swatch')).toHaveAttribute(
          'title',
          '#7C4B00',
        );
      });
    });

    describe('a job with alternatives (#3846)', () => {
      const plates = (fileId: number) =>
        HttpResponse.json({
          file_id: fileId,
          filename: `file-${fileId}.3mf`,
          is_multi_plate: true,
          plates: [1, 2].map((index) => ({
            index,
            name: null,
            objects: ['Part'],
            has_thumbnail: false,
            thumbnail_url: null,
            print_time_seconds: 3600,
            filament_used_grams: 20,
            filaments: [{ slot_id: 1, type: 'PLA', color: '#FFFFFF', used_grams: 20, used_meters: 6.7 }],
          })),
        });
      const red = { slot_id: 1, type: 'PLA', color: '#FF0000', color_name: 'Red' };
      const item = (p2sOverride: typeof red) => ({
        ...mockQueueItems[0],
        id: 90,
        printer_id: null,
        printer_name: null,
        target_model: 'P1S',
        archive_id: null,
        library_file_id: null,
        archive_name: null,
        library_file_name: null,
        filament_overrides: null,
        variants: [
          { library_file_id: 31, filename: 'cube-p1s.3mf', target_model: 'P1S', position: 0, clears_plate: false, plate_id: 2, filament_overrides: [red] },
          { library_file_id: 32, filename: 'cube-p2s.3mf', target_model: 'P2S', position: 1, clears_plate: false, plate_id: 2, filament_overrides: [p2sOverride] },
        ],
      });
      const serve = (queued: Record<string, unknown>) =>
        server.use(
          http.get('/api/v1/queue/', () => HttpResponse.json([queued])),
          http.get('/api/v1/library/files/31/plates', () => plates(31)),
          http.get('/api/v1/library/files/32/plates', () => plates(32)),
        );
      const rowOf = async () => {
        await screen.findByText(/cube-p1s\.3mf/);
        return screen.getByText(/cube-p1s\.3mf/).closest('.group') as HTMLElement;
      };

      it('shows the colour of a job left with one version', async () => {
        const queued = item(red);
        serve({ ...queued, variants: queued.variants.slice(0, 1) });
        render(<QueuePage />);
        const row = await rowOf();

        await waitFor(() => {
          expect(within(row).getByText('PLA · Red')).toBeInTheDocument();
        });
      });

      it('shows the chosen colour and plate once when every version agrees', async () => {
        serve(item(red));
        render(<QueuePage />);
        const row = await rowOf();

        await waitFor(() => {
          expect(within(row).getByText('PLA · Red')).toBeInTheDocument();
        });
        expect(within(row).getByText(/cube-p1s\.3mf.*• Plate 2/)).toBeInTheDocument();
        expect(within(row).queryByTestId('queue-variant-filaments')).toBeNull();
      });

      it('shows each model its own colour when the versions differ', async () => {
        // Held after the P1S was offered it: the row keeps that version's file and plate.
        const queued = { ...item({ slot_id: 1, type: 'PETG', color: '#0000FF', color_name: 'Blue' }), library_file_id: 31, plate_id: 1, library_file_name: 'cube-p1s.3mf' };
        serve(queued);
        render(<QueuePage />);
        const row = await rowOf();

        await waitFor(() => {
          expect(within(row).getAllByTestId('queue-variant-filaments')).toHaveLength(2);
        });
        const [p1s, p2s] = within(row).getAllByTestId('queue-variant-filaments');
        expect(p1s).toHaveTextContent('P1S · Plate 2:');
        expect(p1s).toHaveTextContent('PLA · Red');
        expect(p2s).toHaveTextContent('P2S · Plate 2:');
        expect(p2s).toHaveTextContent('PETG · Blue');
        // The plate is named per model, not in the title.
        expect(within(row).queryByText(/• Plate/)).toBeNull();
      });
    });

    it('shows all used plate colours and only overrides the matching slot (#3132)', async () => {
      const item = {
        ...mockQueueItems[0],
        id: 84,
        printer_id: null,
        target_model: 'P2S',
        archive_id: null,
        library_file_id: 15,
        archive_name: null,
        library_file_name: 'Multi colour test',
        plate_id: 1,
        filament_overrides: [
          {
            slot_id: 2,
            type: 'PLA',
            color: '#C2BAA7FF',
            color_name: 'Bone White',
            force_color_match: false,
          },
        ],
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/15/plates', () =>
          HttpResponse.json({
            file_id: 15,
            filename: 'multi-colour.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3600,
                filament_used_grams: 30,
                filaments: [
                  {
                    slot_id: 1,
                    type: 'PLA',
                    color: '#000000',
                    used_grams: 20,
                    used_meters: 6.7,
                  },
                  {
                    slot_id: 2,
                    type: 'PLA',
                    color: '#7C4B00',
                    used_grams: 10,
                    used_meters: 3.35,
                  },
                ],
              },
            ],
            is_multi_plate: false,
          }),
        ),
      );

      render(<QueuePage />);

      const overrideName = await screen.findByText('PLA · Bone White');
      const row = overrideName.closest('.group');

      expect(row).not.toBeNull();
      await waitFor(() => {
        const swatches = within(row as HTMLElement).getAllByTestId('filament-swatch');
        expect(swatches).toHaveLength(2);
        expect(swatches.map((swatch) => swatch.getAttribute('title'))).toEqual([
          '#000000',
          '#C2BAA7',
        ]);
      });
    });

    // The colour catalogue is keyed by product line: the same black is
    // "Charcoal" in PLA Matte and "Black" in PLA Basic. The plate's type is
    // only "PLA"; its slicer preset (tray_info_idx) names the line (SN-C9).
    describe('colour names by product line', () => {
      const plateWith = (filament: Record<string, unknown>) =>
        HttpResponse.json({
          file_id: 16,
          filename: 'matte.3mf',
          plates: [
            {
              index: 1,
              name: 'Plate 1',
              objects: ['Part'],
              has_thumbnail: false,
              thumbnail_url: null,
              print_time_seconds: 3600,
              filament_used_grams: 20,
              filaments: [{ slot_id: 1, type: 'PLA', color: '#000000', used_grams: 20, used_meters: 6.7, ...filament }],
            },
          ],
          is_multi_plate: false,
        });

      const show = async (plateFilament: Record<string, unknown> | null, overrides: unknown = null) => {
        const item = {
          ...mockQueueItems[0],
          id: 85,
          printer_id: null,
          target_model: 'P2S',
          archive_id: null,
          library_file_id: 16,
          archive_name: null,
          library_file_name: 'Product line test',
          plate_id: 1,
          filament_overrides: overrides,
        };
        server.use(
          http.get('/api/v1/queue/', () => HttpResponse.json([item])),
          http.get('/api/v1/library/files/16/plates', () =>
            plateFilament ? plateWith(plateFilament) : HttpResponse.json({ detail: 'Not found' }, { status: 404 }),
          ),
          http.get('/api/v1/cloud/builtin-filaments', () =>
            HttpResponse.json([
              { filament_id: 'GFA01', name: 'Bambu PLA Matte' },
              { filament_id: 'GFA00', name: 'Bambu PLA Basic' },
            ]),
          ),
          http.get('/api/v1/cloud/filament-id-map', () => HttpResponse.json({})),
        );
        render(<QueuePage />);
        await screen.findByText('Product line test');
        return screen.getByText('Product line test').closest('.group') as HTMLElement;
      };

      beforeEach(() => {
        setColorCatalog({ '000000': 'Black' }, { 'PLA Matte|000000': 'Charcoal' });
      });
      afterEach(() => {
        __resetColorCatalogForTests();
      });

      it("names the plate colour within the preset's product line", async () => {
        const row = await show({ tray_info_idx: 'GFA01' });

        expect(await within(row).findByText('PLA · Charcoal')).toBeInTheDocument();
      });

      it("names an override within the override's own preset", async () => {
        const row = await show({ tray_info_idx: 'GFA00' }, [
          { slot_id: 1, type: 'PLA', color: '#000000', tray_info_idx: 'GFA01', force_color_match: false },
        ]);

        expect(await within(row).findByText('PLA · Charcoal')).toBeInTheDocument();
      });

      it('names an override within its preset when the file has no plate listing', async () => {
        const row = await show(null, [
          { slot_id: 1, type: 'PLA', color: '#000000', tray_info_idx: 'GFA01', force_color_match: false },
        ]);

        expect(await within(row).findByText('PLA · Charcoal')).toBeInTheDocument();
      });

      it("does not lend the plate's preset to an override of another filament", async () => {
        const row = await show({ tray_info_idx: 'GFA01' }, [
          { slot_id: 1, type: 'PETG', color: '#000000', force_color_match: false },
        ]);

        expect(await within(row).findByText('PETG · Black')).toBeInTheDocument();
        expect(within(row).queryByText(/Charcoal/)).toBeNull();
      });
    });

    it('keeps an eight-colour job compact and exposes details in the tooltip (#3132)', async () => {
      const colours = [
        '#FF0000',
        '#00FF00',
        '#0000FF',
        '#FFFF00',
        '#FF00FF',
        '#00FFFF',
        '#FFFFFF',
        '#000000',
      ];
      const item = {
        ...mockQueueItems[0],
        id: 87,
        printer_id: null,
        target_model: 'P2S',
        archive_id: null,
        library_file_id: 18,
        archive_name: null,
        library_file_name: 'Eight colour test',
        plate_id: 1,
        filament_overrides: colours.map((color, index) => ({
          slot_id: index + 1,
          type: 'PLA',
          color,
          color_name: `Colour ${index + 1}`,
          force_color_match: false,
        })),
      };

      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([item])),
        http.get('/api/v1/library/files/18/plates', () =>
          HttpResponse.json({
            file_id: 18,
            filename: 'eight-colour.3mf',
            plates: [
              {
                index: 1,
                name: 'Plate 1',
                objects: ['Part'],
                has_thumbnail: false,
                thumbnail_url: null,
                print_time_seconds: 3600,
                filament_used_grams: 40,
                filaments: colours.map((color, index) => ({
                  slot_id: index + 1,
                  type: 'PLA',
                  color,
                  used_grams: 5,
                  used_meters: 1.7,
                })),
              },
            ],
            is_multi_plate: false,
          }),
        ),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Eight colour test');
      const row = name.closest('.group');
      expect(row).not.toBeNull();

      await waitFor(() => {
        const compact = within(row as HTMLElement).getByTestId('queue-filament-compact');
        expect(compact).toHaveAttribute(
          'title',
          colours.map((_, index) => `PLA · Colour ${index + 1}`).join('\n'),
        );
        expect(within(compact).getAllByTestId('filament-swatch')).toHaveLength(8);
      });
      // Touch screens never show the tooltip; the same lines are the group's
      // accessible name.
      expect(screen.getByRole('img', { name: /^PLA · Colour 1, PLA · Colour 2, .*PLA · Colour 8$/ })).toBe(
        within(row as HTMLElement).getByTestId('queue-filament-compact'),
      );

      // Compact mode keeps the long labels out of the metadata row itself.
      expect(within(row as HTMLElement).queryByText(/Colour 1/)).not.toBeInTheDocument();
      expect(within(row as HTMLElement).queryByText(/Colour 8/)).not.toBeInTheDocument();
    });

    describe('stored mapping on the live printer (#3132)', () => {
      const mappedItem = (amsMapping: number[], extra: Record<string, unknown> = {}) => ({
        ...mockQueueItems[0],
        id: 88,
        printer_id: 1,
        printer_name: 'Test Printer',
        archive_id: null,
        library_file_id: 19,
        archive_name: null,
        library_file_name: 'Mapped slot test',
        plate_id: 1,
        ams_mapping: amsMapping,
        filament_overrides: [
          {
            slot_id: 1,
            type: 'PLA',
            color: '#8E351BFF',
            color_name: 'Caramel',
            force_color_match: false,
          },
        ],
        ...extra,
      });

      const useMappedPrinter = (
        amsMapping: number[],
        status: Record<string, unknown>,
        item: Record<string, unknown> = {},
      ) => {
        server.use(
          http.get('/api/v1/queue/', () => HttpResponse.json([mappedItem(amsMapping, item)])),
          http.get('/api/v1/library/files/19/plates', () =>
            HttpResponse.json({
              file_id: 19,
              filename: 'mapped-slot.3mf',
              plates: [
                {
                  index: 1,
                  name: 'Plate 1',
                  objects: ['Part'],
                  has_thumbnail: false,
                  thumbnail_url: null,
                  print_time_seconds: 3600,
                  filament_used_grams: 20,
                  filaments: [
                    { slot_id: 1, type: 'PLA', color: '#7C4B00', used_grams: 20, used_meters: 6.7 },
                  ],
                },
              ],
              is_multi_plate: false,
            }),
          ),
          http.get('/api/v1/printers/:id/status', () =>
            HttpResponse.json({
              id: 1,
              name: 'Test Printer',
              state: 'IDLE',
              nozzles: [],
              ams_extruder_map: {},
              ...status,
            }),
          ),
          http.get('/api/v1/printers/:id/inventory-remain', () =>
            HttpResponse.json({ inventory_remain_g: {}, slot_materials: [] }),
          ),
        );
      };

      // Regular AMS units expose four tray records; slot A3 (global 2) is empty.
      const amsWithEmptyA3 = [
        {
          id: 0,
          tray: [
            { id: 0, tray_type: 'PLA', tray_color: 'FFFFFFFF', remain: 50 },
            { id: 1, tray_type: 'PLA', tray_color: 'C2BAA7FF', remain: 80 },
            // Firmware confirms A3 has no spool (tray_exist_bits bit clear).
            { id: 2, tray_type: null, exists: false, state: 9 },
            { id: 3, tray_type: null },
          ],
        },
      ];

      const mappedRow = async () => {
        render(<QueuePage />);
        const name = await screen.findByText('Mapped slot test');
        const row = name.closest('.group');
        expect(row).not.toBeNull();
        return row as HTMLElement;
      };

      it('resolves a mapping to the external spool', async () => {
        useMappedPrinter([254], {
          connected: true,
          ams: [],
          vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: 'C2BAA7FF', remain: 60 }],
        });
        const row = await mappedRow();

        await waitFor(() => {
          expect(within(row).getByText(/^External · PETG · /)).toBeInTheDocument();
        });
        expect(within(row).queryByText(/Caramel/)).not.toBeInTheDocument();
      });

      it('says the mapped slot is empty, keeping the intended colour', async () => {
        useMappedPrinter([2], { connected: true, ams: amsWithEmptyA3, vt_tray: [] });
        const row = await mappedRow();

        await waitFor(() => {
          expect(within(row).getByText('A3 · Empty · Caramel')).toBeInTheDocument();
        });
        expect(within(row).getByTestId('filament-swatch')).toHaveAttribute('title', '#8E351B');
      });

      describe('AMS Filament Backup during the print', () => {
        const printing = { status: 'printing', started_at: '2024-01-01T10:00:00Z' };

        it('shows the backup spool the printer switched to', async () => {
          // A3 ran out at layer 350 and the printer carried on from A2.
          useMappedPrinter(
            [2],
            { connected: true, state: 'RUNNING', ams: amsWithEmptyA3, vt_tray: [], tray_change_log: [[2, 0], [1, 350]] },
            printing,
          );
          const row = await mappedRow();

          await waitFor(() => {
            expect(within(row).getByText(/^A2 · PLA · /)).toBeInTheDocument();
          });
          expect(within(row).queryByText(/Empty/)).not.toBeInTheDocument();
        });

        it('follows a backup that ran out in turn', async () => {
          useMappedPrinter(
            [2],
            {
              connected: true,
              state: 'RUNNING',
              ams: amsWithEmptyA3,
              vt_tray: [],
              tray_change_log: [[2, 0], [1, 120], [0, 400]],
            },
            printing,
          );
          const row = await mappedRow();

          await waitFor(() => {
            expect(within(row).getByText(/^A1 · PLA · /)).toBeInTheDocument();
          });
          expect(within(row).queryByText(/^A2 · /)).not.toBeInTheDocument();
        });

        it('does not take a change to another mapped slot for a backup', async () => {
          // Slot 2 of the job feeds from A2: switching there is a colour change.
          useMappedPrinter(
            [2, 1],
            { connected: true, state: 'RUNNING', ams: amsWithEmptyA3, vt_tray: [], tray_change_log: [[2, 0], [1, 30]] },
            printing,
          );
          const row = await mappedRow();

          await waitFor(() => {
            expect(within(row).getByText('A3 · Empty · Caramel')).toBeInTheDocument();
          });
        });

        it('leaves a queued job pointed at its mapped slot', async () => {
          // The log belongs to whatever the printer prints now, not this job.
          useMappedPrinter([2], {
            connected: true,
            ams: amsWithEmptyA3,
            vt_tray: [],
            tray_change_log: [[2, 0], [1, 350]],
          });
          const row = await mappedRow();

          await waitFor(() => {
            expect(within(row).getByText('A3 · Empty · Caramel')).toBeInTheDocument();
          });
        });
      });

      it('never calls the external spool empty, having no presence signal', async () => {
        // Shape the status route really sends: an external tray carries no
        // state / exists, so an unconfigured spool and no spool look the same.
        let statusServed = false;
        useMappedPrinter([254], { connected: true, ams: [], vt_tray: [] });
        server.use(
          http.get('/api/v1/printers/:id/status', () => {
            statusServed = true;
            return HttpResponse.json({ id: 1, name: 'Test Printer', state: 'IDLE', connected: true, ams: [], vt_tray: [{ id: 254, tray_type: '' }], nozzles: [], ams_extruder_map: {} });
          }),
        );
        const row = await mappedRow();

        await waitFor(() => expect(statusServed).toBe(true));
        expect(await within(row).findByText('PLA · Caramel')).toBeInTheDocument();
        expect(within(row).queryByText(/Empty/)).not.toBeInTheDocument();
      });

      it('does not call a loaded but unconfigured spool empty (#2527)', async () => {
        // A non-RFID spool the firmware can't identify has no tray_type but is
        // physically present; the Printers page draws it as "?", not "Empty".
        const ams = [
          {
            id: 0,
            tray: [
              { id: 0, tray_type: 'PLA', tray_color: 'FFFFFFFF', remain: 50 },
              { id: 1, tray_type: 'PLA', tray_color: 'C2BAA7FF', remain: 80 },
              { id: 2, tray_type: '', exists: true, state: 3 },
              { id: 3, tray_type: null },
            ],
          },
        ];
        let statusServed = false;
        useMappedPrinter([2], { connected: true, ams, vt_tray: [] });
        server.use(
          http.get('/api/v1/printers/:id/status', () => {
            statusServed = true;
            return HttpResponse.json({ id: 1, name: 'Test Printer', state: 'IDLE', connected: true, ams, vt_tray: [], nozzles: [], ams_extruder_map: {} });
          }),
        );
        const row = await mappedRow();

        await waitFor(() => expect(statusServed).toBe(true));
        expect(await within(row).findByText('PLA · Caramel')).toBeInTheDocument();
        expect(within(row).queryByText(/Empty/)).not.toBeInTheDocument();
      });

      it('does not call a slot empty while the printer is offline', async () => {
        useMappedPrinter([2], { connected: false, ams: amsWithEmptyA3, vt_tray: [] });
        const row = await mappedRow();

        expect(await within(row).findByText('PLA · Caramel')).toBeInTheDocument();
        expect(within(row).queryByText(/Empty/)).not.toBeInTheDocument();
      });

      // The H3C: its AMS 3H is unit 32 (type 6), slot k is global tray 28 + k,
      // and it has one external input per hotend, 247-255.
      const h3cAms = [
        {
          id: 32,
          ams_type: 6,
          tray: Array.from({ length: 9 }, (_, k) =>
            k === 6 ? { id: k, tray_type: null, exists: false, state: 160 } : { id: k, tray_type: 'PLA', tray_color: 'DE4343FF', remain: -1 },
          ),
        },
      ];
      const h3cInputs = Array.from({ length: 9 }, (_, k) => ({ id: 247 + k, tray_type: '' }));

      it('says a mapped AMS 3H slot (28 + slot) is empty, as 3H-n', async () => {
        useMappedPrinter([34], { connected: true, ams: h3cAms, vt_tray: h3cInputs });
        const row = await mappedRow();

        await waitFor(() => {
          expect(within(row).getByText('3H-7 · Empty · Caramel')).toBeInTheDocument();
        });
      });

      it('resolves a mapping to a loaded AMS 3H slot', async () => {
        useMappedPrinter([28], { connected: true, ams: h3cAms, vt_tray: h3cInputs });
        const row = await mappedRow();

        await waitFor(() => {
          expect(within(row).getByText(/^3H-1 · PLA · /)).toBeInTheDocument();
        });
      });

      it('never calls a rack printer\'s external input empty', async () => {
        let statusServed = false;
        useMappedPrinter([250], { connected: true, ams: h3cAms, vt_tray: h3cInputs });
        server.use(
          http.get('/api/v1/printers/:id/status', () => {
            statusServed = true;
            return HttpResponse.json({ id: 1, name: 'Test Printer', state: 'IDLE', connected: true, ams: h3cAms, vt_tray: h3cInputs, nozzles: [], ams_extruder_map: {} });
          }),
        );
        const row = await mappedRow();

        await waitFor(() => expect(statusServed).toBe(true));
        expect(await within(row).findByText('PLA · Caramel')).toBeInTheDocument();
        expect(within(row).queryByText(/Empty/)).not.toBeInTheDocument();
      });
    });

    it('shows one if-started-now ETA for an eligible pending item', async () => {
      // Printer 1 is free: nothing is printing on it and nothing is queued ahead.
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([mockQueueItems[0]]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Test Print 1');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      const etaEl = within(row as HTMLElement).getAllByTestId('queue-item-eta');
      expect(etaEl).toHaveLength(1);
      // The tooltip must say what the number actually means, not reuse the
      // printers-page "Estimated completion time" wording (which this is not).
      expect(etaEl[0]).toHaveAttribute(
        'title',
        'Completion time if this job started now',
      );
    });

    // The scheduler only writes waiting_reason on the model-based assignment
    // path, so an item pinned to a specific printer carries no marker at all
    // while it sits behind a running job. Without the printer-busy check every
    // one of these quoted the same wrong "starts now" time.
    it('does not show an ETA for an item pinned behind a running print', async () => {
      render(<QueuePage />);

      // mockQueueItems[1] ("Active Print") is printing on printer 1, and
      // "Test Print 1" is pending on the same printer with waiting_reason null.
      const name = await screen.findByText('Test Print 1');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
    });

    it('shows the ETA only on the next item up when several share an idle printer', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            { ...mockQueueItems[0], id: 10, position: 1, archive_name: 'First up' },
            { ...mockQueueItems[0], id: 11, position: 2, archive_name: 'Second up' },
            { ...mockQueueItems[0], id: 12, position: 3, archive_name: 'Third up' },
          ]);
        }),
      );

      render(<QueuePage />);

      await screen.findByText('Third up');

      const etaRowNames = screen
        .queryAllByTestId('queue-item-eta')
        .map((el) => el.closest('.group')?.textContent);

      expect(etaRowNames).toHaveLength(1);
      expect(etaRowNames[0]).toContain('First up');
    });

    it('gives the ETA to the job behind one skipped for filament, but not behind one with priority', async () => {
      const mk = (reason: string) => [
        { ...mockQueueItems[0], id: 10, position: 1, archive_name: 'Skipped first', waiting_reason: reason },
        { ...mockQueueItems[0], id: 11, position: 2, archive_name: 'Runs instead' },
      ];
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(mk('Waiting for filament: PLA · priority in 3 h'))));
      const first = render(<QueuePage />);
      await screen.findByText('Runs instead');
      const names = screen.queryAllByTestId('queue-item-eta').map((el) => el.closest('.group')?.textContent);
      expect(names).toHaveLength(1);
      expect(names[0]).toContain('Runs instead');
      first.unmount();

      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(mk('Waiting for filament: PLA · has priority'))));
      render(<QueuePage />);
      await screen.findByText('Runs instead');
      expect(screen.queryAllByTestId('queue-item-eta')).toHaveLength(0);
    });

    it('shows an ETA for a staged item queued behind others on an idle printer', async () => {
      // The scheduler skips manual-start items without claiming the printer, so
      // a staged job is startable whenever its printer is free — queue order
      // does not gate it.
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            { ...mockQueueItems[0], id: 20, position: 1, archive_name: 'Auto first' },
            {
              ...mockQueueItems[0],
              id: 21,
              position: 2,
              archive_name: 'Staged second',
              manual_start: true,
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Staged second');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).getAllByTestId('queue-item-eta'),
      ).toHaveLength(1);
    });

    it('does not show an ETA for an item conditional on a previous print', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Conditional Print',
              require_previous_success: true,
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Conditional Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
    });

    it('advances the ETA as time passes', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.setSystemTime(new Date('2026-08-02T10:00:00Z'));

      try {
        server.use(
          http.get('/api/v1/queue/', () => {
            return HttpResponse.json([mockQueueItems[0]]);
          }),
        );

        render(<QueuePage />);

        const name = await screen.findByText('Test Print 1');
        const row = name.closest('.group') as HTMLElement;
        const before = within(row).getByTestId('queue-item-eta').textContent;

        // The queue payload never changes, so react-query hands back the same
        // object and nothing here re-renders on its own. Only the page's own
        // clock can move this value.
        await vi.advanceTimersByTimeAsync(45 * 60 * 1000);

        await waitFor(() => {
          expect(
            within(row).getByTestId('queue-item-eta').textContent,
          ).not.toBe(before);
        });
      } finally {
        vi.useRealTimers();
      }
    });

    it('shows one if-started-now ETA for a staged item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Staged Print',
              manual_start: true,
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Staged Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).getAllByTestId('queue-item-eta'),
      ).toHaveLength(1);
    });

    it('shows exactly one live ETA for a printing item', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          return HttpResponse.json({
            id: Number(params.id),
            name: 'Test Printer',
            connected: true,
            state: 'RUNNING',
            progress: 50,
            remaining_time: 60,
            layer_num: 50,
            total_layers: 100,
            filename: 'active.3mf',
          });
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Active Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();

      await waitFor(() => {
        expect(
          within(row as HTMLElement).getAllByText(/^ETA\s/),
        ).toHaveLength(1);
      });

      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
    });

    it('renders a translated waiting reason with its priority suffix (#3587)', async () => {
      await i18n.changeLanguage('de');
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Skipped Print',
              waiting_reason: 'Waiting for filament: PLA Earth Brown · priority in 5 h',
            },
          ]),
        ),
      );

      render(<QueuePage />);

      try {
        expect(
          await screen.findByText('Warten auf Filament: PLA Earth Brown · Vorrang in 5 Std.'),
        ).toBeInTheDocument();
      } finally {
        await i18n.changeLanguage('en');
      }
    });

    it('does not show an ETA for a waiting item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Waiting Print',
              waiting_reason: 'Waiting for matching printer',
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Waiting Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
    });

    it('does not show an if-started-now ETA for a scheduled item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Scheduled Print',
              scheduled_time: new Date(
                Date.now() + 5 * 60 * 60 * 1000,
              ).toISOString(),
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Scheduled Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
    });

    it('shows a staged job its scheduled time too (#3819)', async () => {
      // It waits for that time, then for Play; the row used to show neither.
      const inTwoHours = new Date(Date.now() + 2 * 3600 * 1000).toISOString();
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([
            { ...mockQueueItems[0], archive_name: 'Staged Scheduled', manual_start: true, scheduled_time: inTwoHours },
            { ...mockQueueItems[0], id: 77, archive_name: 'Staged Only', manual_start: true, scheduled_time: null },
          ]),
        ),
      );

      render(<QueuePage />);

      const row = (await screen.findByText('Staged Scheduled')).closest('.group') as HTMLElement;
      expect(within(row).getByText(formatRelativeTime(inTwoHours, 'system', i18n.t.bind(i18n)))).toBeInTheDocument();
      // Without a time it waits for Play alone, as before.
      const staged = screen.getByText('Staged Only').closest('.group') as HTMLElement;
      expect(within(staged).queryByText('When a printer is free')).not.toBeInTheDocument();
    });

    it('tells an unscheduled item when it runs, without naming a dispatch mode', async () => {
      // ASAP and Queue differ only in where the item is inserted; neither is
      // stored on it, so this column cannot tell them apart. Labelling every
      // unscheduled item "ASAP" made a Queue choice look overridden, which is
      // what both #2557 and #3018 opened on.
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            { ...mockQueueItems[0], archive_name: 'Queued Print', scheduled_time: null },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Queued Print');
      const row = name.closest('.group') as HTMLElement;

      expect(row).not.toBeNull();
      expect(within(row).getByText('When a printer is free')).toBeInTheDocument();
      expect(within(row).queryByText('ASAP')).not.toBeInTheDocument();
    });

    it('does not render a dangling ETA for an invalid duration', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              archive_name: 'Invalid Duration Print',
              print_time_seconds: -60,
            },
          ]);
        }),
      );

      render(<QueuePage />);

      const name = await screen.findByText('Invalid Duration Print');
      const row = name.closest('.group');

      expect(row).not.toBeNull();
      expect(
        within(row as HTMLElement).queryByTestId('queue-item-eta'),
      ).not.toBeInTheDocument();
      expect(
        within(row as HTMLElement).queryByText(/^ETA(?:\s|$)/),
      ).not.toBeInTheDocument();
    });

    it('shows completed items in history', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      // The History tab now owns the completed/cancelled/failed list.
      await user.click(await screen.findByRole('button', { name: /^History/ }));

      await waitFor(() => {
        expect(screen.getByText('Completed Print')).toBeInTheDocument();
      });
    });

    it('shows status badges', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        // Queue items should be visible with status indicators
        expect(screen.getByText('Test Print 1')).toBeInTheDocument();
      });
    });

    it('shows printer names', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        const printerElements = screen.getAllByText('Test Printer');
        expect(printerElements.length).toBeGreaterThan(0);
      });
    });

    it('renders queue items with plate_id correctly', async () => {
      // Override with queue items that have plate_id set
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              plate_id: 2,
              archive_name: 'Multi-plate Print',
            },
          ]);
        })
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Multi-plate Print')).toBeInTheDocument();
      });
    });
  });

  describe('history pagination', () => {
    // #2682: History rendered the full count in the header but only ever drew
    // the first 50 rows, with no way to reach the rest. It now paginates with
    // a "Show more" control.
    const manyHistory = Array.from({ length: 60 }, (_, i) => ({
      ...mockQueueItems[2],
      id: 100 + i,
      batch_id: null,
      archive_name: `History Item ${String(i).padStart(2, '0')}`,
      // Descending completed_at so index 0 is newest and sorts first; the
      // default History sort is by date, newest first.
      completed_at: new Date(Date.UTC(2024, 0, 1, 0, 0, 0) - i * 60000).toISOString(),
    }));

    beforeEach(() => {
      server.use(...serveQueue(manyHistory));
    });

    it('caps the History list at one page and reveals the rest on Show more', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));

      // First page is drawn; an item past the 50-row cap is not.
      await waitFor(() => {
        expect(screen.getByText('History Item 00')).toBeInTheDocument();
      });
      expect(screen.queryByText('History Item 59')).not.toBeInTheDocument();
      expect(screen.getByText('Showing 50 of 60')).toBeInTheDocument();

      // Show more reveals the remainder and then disappears (nothing left).
      await user.click(screen.getByRole('button', { name: /show more/i }));

      await waitFor(() => {
        expect(screen.getByText('History Item 59')).toBeInTheDocument();
      });
      expect(screen.queryByRole('button', { name: /show more/i })).not.toBeInTheDocument();
    });
  });

  describe('empty state', () => {
    it('shows empty state when no queue items', async () => {
      server.use(...serveQueue([]));

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('No prints scheduled')).toBeInTheDocument();
      });
    });
  });

  describe('filtering', () => {
    it('has printer filter options', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('All Printers')).toBeInTheDocument();
      });

      const printerSelect = screen.getByDisplayValue('All Printers');
      await user.click(printerSelect);

      expect(screen.getByText('Unassigned')).toBeInTheDocument();
    });

    it('has status filter options', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('All Status')).toBeInTheDocument();
      });

      const statusSelect = screen.getByDisplayValue('All Status');
      await user.click(statusSelect);

      expect(screen.getByRole('option', { name: 'Pending' })).toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Printing' })).toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Completed' })).toBeInTheDocument();
    });
  });

  describe('Timeline filters (#4120)', () => {
    const now = new Date('2026-12-26T12:00:00Z');
    const activeStatusRequests: (string | null)[] = [];
    const items = [
      { ...mockQueueItems[1], archive_name: 'Running job', label: 'other', target_location: 'Storage', started_at: new Date(now.getTime() - 60 * 60_000).toISOString() },
      { ...mockQueueItems[0], archive_name: 'First queued job', label: 'other', target_location: 'Storage', print_time_seconds: 40 * 60, filament_used_grams: 12 },
      { ...mockQueueItems[0], id: 4, position: 4, archive_name: 'Second queued job', label: 'Voorraad', print_time_seconds: 30 * 60, filament_used_grams: 23 },
    ];

    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'] });
      vi.setSystemTime(now);
      activeStatusRequests.length = 0;
      vi.mocked(localStorage.getItem).mockImplementation(key => key === 'queue.activeTab' ? 'timeline' : null);
      server.use(
        http.get('/api/v1/queue/', ({ request }) => {
          const status = new URL(request.url).searchParams.get('status');
          activeStatusRequests.push(status);
          return HttpResponse.json(items.filter(item => !status || status.split(',').includes(item.status)));
        }),
        http.get('/api/v1/printers/', () => HttpResponse.json([{ ...mockPrinters[0], location: 'Workshop' }])),
        http.get('/api/v1/printers/:id/status', ({ params }) => HttpResponse.json({
          id: Number(params.id), state: 'RUNNING', progress: 77, remaining_time: 20,
        })),
        http.get('/api/v1/queue/history', () => HttpResponse.json({ items: [], total: 0, locations: [] })),
      );
    });

    afterEach(() => vi.useRealTimers());

    const bar = (name: string) => screen.getByTitle(new RegExp(`^${name} · `));
    const hasBar = (name: string) => screen.queryByTitle(new RegExp(`^${name} · `));
    const selectStatus = (value: string) => fireEvent.change(
      screen.getByRole('option', { name: 'All Status' }).closest('select')!,
      { target: { value } },
    );
    const setLabel = (value: string) => fireEvent.change(
      screen.getByLabelText('Filter by label'), { target: { value } },
    );
    const time = (minutes: number) => new Date(now.getTime() + minutes * 60_000)
      .toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });

    const allDoneTime = (minutes: number) => new Date(now.getTime() + minutes * 60_000)
      .toLocaleString(undefined, { weekday: 'short', hour: '2-digit', minute: '2-digit' });

    async function renderForecast() {
      render(<QueuePage />);
      await waitFor(() => {
        expect(bar('Running job')).toHaveAttribute('title', expect.stringContaining('77%'));
        expect(bar('First queued job')).toHaveAttribute('title', expect.stringContaining(`${time(20)} → ${time(60)}`));
        expect(bar('Second queued job')).toHaveAttribute('title', expect.stringContaining(`${time(60)} → ${time(90)}`));
      });
      return {
        running: bar('Running job').title,
        first: bar('First queued job').title,
        second: bar('Second queued job').title,
      };
    }

    it('keeps pending jobs anchored to the hidden running print when Pending is selected', async () => {
      const baseline = await renderForecast();
      selectStatus('pending');
      expect(hasBar('Running job')).not.toBeInTheDocument();
      expect(bar('First queued job').title).toBe(baseline.first);
      expect(bar('Second queued job').title).toBe(baseline.second);
      expect(activeStatusRequests.every(status => status === 'pending,printing,skipped')).toBe(true);
      // The active queue tab must still use its usual server-side status filter.
      await userEvent.click(screen.getByRole('button', { name: /^Queue/ }));
      await waitFor(() => expect(activeStatusRequests).toContain('pending'));
    });

    it('filters Timeline summary counts, queued time and weight by status', async () => {
      await renderForecast();
      const summary = (label: string) => screen.getByText(label, { selector: 'span' }).parentElement;
      const expectSummary = (printing: number, pending: number, duration: string, weight: string) => {
        expect(summary('Printing')).toHaveTextContent(`${printing}Printing`);
        expect(summary('Queued')).toHaveTextContent(`${pending}Queued`);
        expect(summary('Total Queue Time')).toHaveTextContent(`${duration}Total Queue Time`);
        expect(summary('Total Queue Weight')).toHaveTextContent(`${weight}Total Queue Weight`);
      };
      expectSummary(1, 2, '1h 10m', '35g');
      selectStatus('pending');
      expectSummary(0, 2, '1h 10m', '35g');
      selectStatus('printing');
      expectSummary(1, 0, '0m', '0g');
      selectStatus('');
      expectSummary(1, 2, '1h 10m', '35g');
    });

    it('keeps locations from all active jobs available when filtering Timeline by status', async () => {
      // Neither of these target locations is advertised by the printer or
      // history endpoint. Each comes from a different active queue status.
      const locatedItems = [
        { ...items[0], target_location: 'Running location' },
        { ...items[1], target_location: 'Queued location' },
        items[2],
      ];
      server.use(...serveQueue(locatedItems));
      await renderForecast();
      const expectLocations = () => {
        expect(screen.getByRole('option', { name: 'Running location' })).toBeInTheDocument();
        expect(screen.getByRole('option', { name: 'Queued location' })).toBeInTheDocument();
        const locationSelect = screen.getByRole('option', { name: 'All Locations' }).closest('select')!;
        expect(within(locationSelect).getByRole('option', { name: 'Workshop' })).toBeInTheDocument();
      };
      expectLocations();
      selectStatus('pending');
      expectLocations();
      selectStatus('printing');
      expectLocations();
      selectStatus('');
      expectLocations();
    });

    it('keeps the Timeline visible for an empty queue, while the Queue tab retains its empty card', async () => {
      server.use(...serveQueue([]));
      render(<QueuePage />);
      await waitFor(() => {
        expect(screen.getByText(/No committed schedules/)).toBeInTheDocument();
        expect(screen.getByText('Test Printer', { selector: 'span' })).toBeInTheDocument();
      });
      expect(screen.queryByText('No prints scheduled')).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole('button', { name: 'Queue' }));
      expect(await screen.findByText('No prints scheduled')).toBeInTheDocument();
      expect(screen.queryByText(/No committed schedules/)).not.toBeInTheDocument();
    });

    it('matches labels case-insensitively and keeps a hidden earlier queued job in the forecast', async () => {
      const baseline = await renderForecast();
      setLabel('  vOOrRaAD  ');
      expect(hasBar('Running job')).not.toBeInTheDocument();
      expect(hasBar('First queued job')).not.toBeInTheDocument();
      expect(bar('Second queued job').title).toBe(baseline.second);
      expect(screen.getByText('Printing', { selector: 'span' }).parentElement).toHaveTextContent('0Printing');
      expect(screen.getByText('Queued', { selector: 'span' }).parentElement).toHaveTextContent('1Queued');
      // Combining filters does not change the estimate either.
      selectStatus('pending');
      expect(bar('Second queued job').title).toBe(baseline.second);
      selectStatus('');
      setLabel('');
      expect(bar('Running job').title).toBe(baseline.running);
      expect(bar('First queued job').title).toBe(baseline.first);
      expect(bar('Second queued job').title).toBe(baseline.second);
    });

    it('shows no bars or misleading no-committed-schedules notice for an unmatched label', async () => {
      await renderForecast();
      expect(screen.getByText(`All prints estimated done by ${allDoneTime(90)}`)).toBeInTheDocument();
      setLabel('nonexistent');
      for (const name of ['Running job', 'First queued job', 'Second queued job']) {
        expect(hasBar(name)).not.toBeInTheDocument();
      }
      expect(screen.getByText('No scheduled prints match the current filters.')).toBeInTheDocument();
      expect(screen.queryByText(/No committed schedules/)).not.toBeInTheDocument();
      expect(screen.getByText(`All prints (including hidden jobs) estimated done by ${allDoneTime(90)}`)).toBeInTheDocument();
      setLabel('');
      expect(screen.getByText(`All prints estimated done by ${allDoneTime(90)}`)).toBeInTheDocument();
    });

    it('retains the live remaining time when only queued jobs match a label', async () => {
      // Start on Timeline with a filter that hides the running job before
      // its live status has been fetched.
      let releaseQueue!: () => void;
      const queueReady = new Promise<void>(resolve => { releaseQueue = resolve; });
      server.use(http.get('/api/v1/queue/', async () => {
        await queueReady;
        return HttpResponse.json(items);
      }));
      render(<QueuePage />);
      try {
        setLabel('Voorraad');
      } finally {
        releaseQueue();
      }
      await waitFor(() => {
        expect(hasBar('Running job')).not.toBeInTheDocument();
        expect(bar('Second queued job')).toHaveAttribute('title', expect.stringContaining(`${time(60)} → ${time(90)}`));
      });
      setLabel('');
      expect(bar('Running job')).toHaveAttribute('title', expect.stringContaining('77%'));
    });

    it('filters locations after the forecast, retaining a hidden running job and hidden queued job', async () => {
      const baseline = await renderForecast();
      fireEvent.change(screen.getByRole('option', { name: 'All Locations' }).closest('select')!, {
        target: { value: 'Workshop' },
      });
      expect(hasBar('Running job')).not.toBeInTheDocument();
      expect(hasBar('First queued job')).not.toBeInTheDocument();
      expect(bar('Second queued job').title).toBe(baseline.second);
    });

    it('preserves plate-confirmation forecasts and both printers’ live status when jobs are hidden', async () => {
      const queued = {
        ...mockQueueItems[0],
        id: 5,
        printer_id: 2,
        printer_name: 'Plate Printer',
        archive_name: 'Hidden plate waiting job',
        label: 'other',
        print_time_seconds: 40 * 60,
        waiting_reason: 'Waiting for plate confirmation: Plate Printer',
      };
      const next = {
        ...mockQueueItems[0],
        id: 6,
        position: 2,
        printer_id: 2,
        printer_name: 'Plate Printer',
        archive_name: 'Matching plate job',
        label: 'Voorraad',
        print_time_seconds: 30 * 60,
      };
      const requestedStatus = vi.fn();
      server.use(
        ...serveQueue([...items, queued, next]),
        http.get('/api/v1/printers/', () => HttpResponse.json([
          ...mockPrinters,
          { ...mockPrinters[0], id: 2, name: 'Plate Printer' },
        ])),
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          const id = Number(params.id);
          requestedStatus(id);
          return HttpResponse.json({ id, connected: true, state: 'RUNNING', progress: 77, remaining_time: id === 1 ? 20 : 60 });
        }),
      );
      render(<QueuePage />);
      // Hide the active print and the first plate-waiting job before the
      // forecast has finished loading; both printers must still be queried.
      selectStatus('pending');
      setLabel('Voorraad');
      await waitFor(() => {
        expect(bar('Second queued job').title).toContain(`${time(60)} → ${time(90)}`);
        expect(bar('Matching plate job').title).toContain(`${time(100)} → ${time(130)}`);
      });
      expect(requestedStatus).toHaveBeenCalledWith(1);
      expect(requestedStatus).toHaveBeenCalledWith(2);
      expect(hasBar('Running job')).not.toBeInTheDocument();
      expect(hasBar('Hidden plate waiting job')).not.toBeInTheDocument();
      expect(screen.getByText('Waiting for plate confirmation')).toBeInTheDocument();
      expect(screen.getByText(`All prints (including hidden jobs) estimated done by ${allDoneTime(130)}`)).toBeInTheDocument();
      selectStatus('');
      setLabel('');
      expect(bar('Running job').title).toContain('77%');
      expect(bar('Hidden plate waiting job').title).toContain(`${time(60)} → ${time(100)}`);
      expect(bar('Matching plate job').title).toContain(`${time(100)} → ${time(130)}`);
      expect(screen.getByText(`All prints estimated done by ${allDoneTime(130)}`)).toBeInTheDocument();
    });

    it('shows only printing jobs for Printing without changing their progress', async () => {
      const baseline = await renderForecast();
      selectStatus('printing');
      expect(bar('Running job').title).toBe(baseline.running);
      expect(hasBar('First queued job')).not.toBeInTheDocument();
      expect(hasBar('Second queued job')).not.toBeInTheDocument();
    });

    it.each(['completed', 'failed', 'skipped', 'cancelled'])('shows an active-only notice for %s', async (status) => {
      await renderForecast();
      selectStatus(status);
      expect(screen.getByText('The Timeline only shows pending and printing jobs.')).toBeInTheDocument();
      expect(hasBar('Running job')).not.toBeInTheDocument();
      expect(hasBar('Second queued job')).not.toBeInTheDocument();
    });
  });

  describe('Timeline plate confirmation (#4104)', () => {
    it('loads live status for a plate-waiting printer without a printing queue item', async () => {
      const queued = {
        ...mockQueueItems[0],
        archive_name: 'Plate waiting job',
        waiting_reason: 'Waiting for plate confirmation: Test Printer',
      };
      const requestedStatus = vi.fn();
      server.use(
        ...serveQueue([queued]),
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          requestedStatus(Number(params.id));
          return HttpResponse.json({
            id: Number(params.id),
            connected: true,
            state: 'RUNNING',
            remaining_time: 60,
          });
        }),
      );

      render(<QueuePage />);
      await screen.findByText('Plate waiting job');
      fireEvent.click(screen.getByRole('button', { name: 'Timeline' }));

      await waitFor(() => {
        expect(requestedStatus).toHaveBeenCalledWith(1);
        const bar = screen.getByTitle(/^Plate waiting job ·/);
        const now = Date.now();
        const tickMs = 2 * 60 * 60 * 1000;
        const windowStart = Math.floor(now / tickMs) * tickMs;
        const expected = (now + 60 * 60 * 1000 - windowStart) / (24 * 60 * 60 * 1000) * 100;
        // The printer's external print adds one hour to the forecast.
        expect(parseFloat(bar.style.left)).toBeCloseTo(expected, 1);
      });
      expect(screen.getByText('Waiting for plate confirmation')).toBeInTheDocument();
    });

    it('does not fetch printer status for a staged plate-waiting job', async () => {
      const queued = {
        ...mockQueueItems[0],
        archive_name: 'Plate waiting job',
        waiting_reason: 'Waiting for plate confirmation: Test Printer',
      };
      const staged = {
        ...queued,
        id: 2,
        printer_id: 2,
        position: 2,
        printer_name: 'Staged Printer',
        archive_name: 'Staged plate waiting job',
        waiting_reason: 'Waiting for plate confirmation: Staged Printer',
        manual_start: true,
      };
      const requestedStatus = vi.fn();
      server.use(
        ...serveQueue([queued, staged]),
        http.get('/api/v1/printers/', () => HttpResponse.json([
          ...mockPrinters,
          { ...mockPrinters[0], id: 2, name: 'Staged Printer' },
        ])),
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          requestedStatus(Number(params.id));
          return HttpResponse.json({ id: Number(params.id), connected: true, state: 'IDLE' });
        }),
      );

      // Open Timeline directly: queue cards fetch status for pending jobs
      // independently of the Timeline's own status queries.
      vi.mocked(localStorage.getItem).mockImplementation(key =>
        key === 'queue.activeTab' ? 'timeline' : null,
      );
      render(<QueuePage />);

      // The eligible printer is a positive control: wait for its status and bar
      // before asserting that the staged printer was not queried.
      expect(await screen.findByTitle(/^Plate waiting job ·/)).toBeInTheDocument();
      expect(requestedStatus).toHaveBeenCalledWith(1);
      expect(requestedStatus).not.toHaveBeenCalledWith(2);
      expect(screen.queryByTitle(/^Staged plate waiting job ·/)).not.toBeInTheDocument();
    });
  });

  describe('queue actions', () => {
    it('shows edit button for pending items', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Test Print 1')).toBeInTheDocument();
      });

      // Find the edit button (Pencil icon)
      const editButtons = screen.getAllByTitle('Edit');
      expect(editButtons.length).toBeGreaterThan(0);
    });

    it('shows cancel button for pending items', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Test Print 1')).toBeInTheDocument();
      });

      const cancelButtons = screen.getAllByTitle('Cancel');
      expect(cancelButtons.length).toBeGreaterThan(0);
    });

    it('shows stop button for printing items', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Active Print')).toBeInTheDocument();
      });

      const stopButtons = screen.getAllByTitle('Stop Print');
      expect(stopButtons.length).toBeGreaterThan(0);
    });

    it('shows re-queue button for history items', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));

      await waitFor(() => {
        expect(screen.getByText('Completed Print')).toBeInTheDocument();
      });

      const requeueButtons = screen.getAllByTitle('Re-queue');
      expect(requeueButtons.length).toBeGreaterThan(0);
    });

    it('re-queues the job as a copy with its own settings, without a dialog (#4018)', async () => {
      const requests: number[][] = [];
      server.use(
        http.post('/api/v1/queue/duplicate', async ({ request }) => {
          requests.push(((await request.json()) as { item_ids: number[] }).item_ids);
          return HttpResponse.json({ created_ids: [100], skipped_count: 0 });
        }),
      );
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));
      await screen.findByText('Completed Print');
      await user.click(screen.getAllByTitle('Re-queue')[0]);

      await waitFor(() => expect(requests).toEqual([[3]]));
      expect(await screen.findByText('Re-queued with its original settings')).toBeInTheDocument();
      expect(screen.queryByTestId('selected-plates-summary')).not.toBeInTheDocument();
    });

    it('says when a job cannot be re-queued (#4018)', async () => {
      server.use(
        http.post('/api/v1/queue/duplicate', () => HttpResponse.json({ created_ids: [], skipped_count: 1 })),
      );
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));
      await screen.findByText('Completed Print');
      await user.click(screen.getAllByTitle('Re-queue')[0]);

      expect(
        await screen.findByText("This job can't be re-queued: its file is gone or you may not queue it"),
      ).toBeInTheDocument();
    });
  });

  describe('clear history', () => {
    it('shows clear history button when history exists', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      // Clear History only renders inside the History tab now.
      await user.click(await screen.findByRole('button', { name: /^History/ }));

      await waitFor(() => {
        expect(screen.getByText('Clear History')).toBeInTheDocument();
      });
    });

    it('opens confirm modal when clicking clear history', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));

      await waitFor(() => {
        expect(screen.getByText('Clear History')).toBeInTheDocument();
      });

      const clearButton = screen.getByRole('button', { name: /clear history/i });
      await user.click(clearButton);

      await waitFor(() => {
        expect(screen.getByText(/Are you sure you want to remove all/i)).toBeInTheDocument();
      });
    });
  });

  it.each([
    [[true, true], true, 'External spool'],
    [[true, false], false, 'External spool (some printers)'],
    [[false, false], false, null],
  ])('external-spool badge for alternatives %j (#4128)', async (flags, itemFlag, badge) => {
    const variants = flags.map((external_spool_only, position) => ({
      library_file_id: position + 1, filename: `f${position}.3mf`, target_model: ['A1', 'P1S'][position], position,
      clears_plate: false, external_spool_only,
    }));
    server.use(...serveQueue([
      { ...mockQueueItems[0], printer_id: null, external_spool_only: itemFlag, variants },
    ] as MockItem[]));
    render(<QueuePage />);
    await screen.findByText('Test Print 1');
    if (badge) expect(await screen.findByText(badge)).toBeInTheDocument();
    else expect(screen.queryByText(/^External spool/)).not.toBeInTheDocument();
  });

  describe('clears-plate badge on alternatives (#3576)', () => {
    const variant = (id: number, model: string, clears: boolean, position: number) => ({
      library_file_id: id, filename: `${model}.gcode.3mf`, target_model: model, position, clears_plate: clears,
    });
    const alt = (clears: boolean[], itemClears = false) => ({
      ...mockQueueItems[0],
      printer_id: null,
      clears_plate: itemClears,
      variants: [variant(1, 'A1', clears[0], 0), variant(2, 'P1S', clears[1], 1)],
    });

    it('shows the plain badge when every alternative clears its plate', async () => {
      server.use(...serveQueue([alt([true, true], true)] as MockItem[]));
      render(<QueuePage />);
      expect(await screen.findByText('Clears plate')).toBeInTheDocument();
      expect(screen.queryByText('Clears plate (some printers)')).not.toBeInTheDocument();
    });

    it('shows the partial badge, listing the flagged models, when only some do', async () => {
      server.use(...serveQueue([alt([true, false])] as MockItem[]));
      render(<QueuePage />);
      const badge = await screen.findByText('Clears plate (some printers)');
      expect(badge.closest('span[title]')).toHaveAttribute(
        'title',
        'Only these alternatives clear their own plate: A1',
      );
    });

    it('shows no badge when none do', async () => {
      server.use(...serveQueue([alt([false, false])] as MockItem[]));
      render(<QueuePage />);
      await screen.findByText('Test Print 1');
      expect(screen.queryByText(/^Clears plate/)).not.toBeInTheDocument();
    });
  });

  describe('staged items', () => {
    it('shows staged badge for manual_start items', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              manual_start: true,
            },
          ]);
        })
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Staged')).toBeInTheDocument();
      });
    });

    it('shows start button for staged items', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([
            {
              ...mockQueueItems[0],
              manual_start: true,
            },
          ]);
        })
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByTitle('Start Print')).toBeInTheDocument();
      });
    });

    // Without queue:start_unreviewed their jobs wait for staff to start them (#1620)
    describe('waiting for review', () => {
      const signInWith = (permissions: string[]) => {
        setAuthToken('test-token', 'session');
        server.use(
          http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
          http.get('*/api/v1/auth/me', () =>
            HttpResponse.json({ id: 7, username: 'student', is_admin: false, permissions }),
          ),
          http.get('/api/v1/queue/', () =>
            HttpResponse.json([{ ...mockQueueItems[0], manual_start: true, created_by_id: 7 }]),
          ),
        );
      };

      afterEach(() => {
        setAuthToken(null);
      });

      it('tells a student their job waits for review and offers no start', async () => {
        signInWith(['queue:read_own', 'queue:update_own', 'queue:delete_own']);
        render(<QueuePage />);

        expect(await screen.findByText('Waiting for review')).toBeInTheDocument();
        const start = screen.getByTitle('Waiting for review: someone who manages the queue starts this job');
        expect(start).toBeDisabled();
      });

      it('keeps the start button for users who may print without review', async () => {
        signInWith(['queue:read_own', 'queue:update_own', 'queue:start_unreviewed']);
        render(<QueuePage />);

        expect(await screen.findByText('Staged')).toBeInTheDocument();
        expect(screen.getByTitle('Start Print')).not.toBeDisabled();
      });
    });
  });

  describe('auto power off badge', () => {
    it('shows power off badge when auto_off_after is true', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Auto power off')).toBeInTheDocument();
      });
    });
  });

  describe('gcode injection badge', () => {
    it('shows G-code badge when gcode_injection is true', async () => {
      const itemsWithGcode = mockQueueItems.map((item, i) =>
        i === 0 ? { ...item, gcode_injection: true } : item
      );
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json(itemsWithGcode)),
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('G-code')).toBeInTheDocument();
      });
    });

    it('does not show G-code badge when gcode_injection is false', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('Test Print 1')).toBeInTheDocument();
      });

      expect(screen.queryByText('G-code')).not.toBeInTheDocument();
    });
  });

  describe('clears-plate badge (#3576)', () => {
    it('shows the badge only on items that clear their own plate', async () => {
      const items = mockQueueItems.map((item, i) =>
        i === 0 ? { ...item, clears_plate: true } : { ...item, clears_plate: false }
      );
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(items)));

      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      const badges = screen.getAllByText('Clears plate');
      expect(badges).toHaveLength(1);
      expect(badges[0].closest('span')).toHaveAttribute(
        'title',
        'Clears its own plate: no plate confirmation after a successful print, unless plate-clear confirmation is switched on for that printer'
      );
    });

    it('renders nothing when no item clears its plate', async () => {
      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      expect(screen.queryByText('Clears plate')).not.toBeInTheDocument();
    });
  });

  describe('outcome prompt badge (#1898)', () => {
    it('shows the badge only on items with confirm_outcome set', async () => {
      const items = mockQueueItems.map((item, i) =>
        i === 0 ? { ...item, confirm_outcome: true } : { ...item, confirm_outcome: false }
      );
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(items)));

      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      const badges = screen.getAllByText('Outcome prompt');
      expect(badges).toHaveLength(1);
      expect(badges[0].closest('span')).toHaveAttribute('title', 'Asks how the print came out after it completes');
    });

    it('renders nothing when no item asks for an outcome', async () => {
      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      expect(screen.queryByText('Outcome prompt')).not.toBeInTheDocument();
    });
  });

  describe('filament-short ▶ flow (#1496)', () => {
    /**
     * The dispatch pre-flight flags a queue item as filament_short. The user
     * clicks ▶, the backend re-checks live and either dispatches (no deficit
     * anymore — clear flag) or returns 409 with the per-slot deficit so the
     * frontend can render the "Print Anyway" confirm modal.
     */
    const shortItem = {
      ...mockQueueItems[0],
      manual_start: true,
      filament_short: true,
    };

    it('renders the filament-short badge on a flagged pending row', async () => {
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([shortItem])),
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText(/Insufficient filament for the assigned spool/i)).toBeInTheDocument();
      });
    });

    it('opens the Print Anyway modal when ▶ returns 409 and retries with skip_filament_check', async () => {
      let secondCallSkippedCheck: boolean | null = null;
      let attempts = 0;
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([shortItem])),
        http.post('/api/v1/queue/:id/start', ({ request }) => {
          attempts += 1;
          const url = new URL(request.url);
          const skip = url.searchParams.get('skip_filament_check') === 'true';
          if (attempts === 1) {
            return HttpResponse.json(
              {
                detail: {
                  code: 'insufficient_filament',
                  deficit: [
                    {
                      slot_id: 1,
                      ams_id: 0,
                      tray_id: 0,
                      filament_type: 'PLA',
                      required_grams: 270,
                      remaining_grams: 200,
                    },
                  ],
                },
              },
              { status: 409 },
            );
          }
          secondCallSkippedCheck = skip;
          return HttpResponse.json({ ...shortItem, manual_start: false, filament_short: false });
        }),
      );

      render(<QueuePage />);

      const playButton = await screen.findByTitle(/Start Print|do not have permission to start prints/i);
      await userEvent.click(playButton);

      // Wait for the start endpoint to be hit (the 409 path returns to onError).
      await waitFor(() => expect(attempts).toBe(1));
      // Modal shows the deficit detail
      await screen.findByRole('button', { name: /Print Anyway/i });
      expect(
        screen.getByText(/Slot 1: needs 270 g, 200 g remaining/i),
      ).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: /Print Anyway/i }));

      await waitFor(() => expect(secondCallSkippedCheck).toBe(true));
      expect(attempts).toBe(2);
    });
  });

  describe('Print Anyway on a job waiting for a short spool (#3659)', () => {
    // Loaded filament first (#3587): the job waits instead of being staged.
    const waitingItem = {
      ...mockQueueItems[0],
      printer_id: null,
      target_model: 'P1S',
      manual_start: false,
      waiting_reason: 'Waiting for filament: P1S right: PLA Red in A3 (196 g left, needs 505 g) · priority in 60 h',
    };

    it('asks per printer and retries with skip_filament_check', async () => {
      const calls: boolean[] = [];
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([waitingItem])),
        http.post('/api/v1/queue/:id/start', ({ request }) => {
          const skip = new URL(request.url).searchParams.get('skip_filament_check') === 'true';
          calls.push(skip);
          if (!skip) {
            return HttpResponse.json(
              {
                detail: {
                  code: 'insufficient_filament',
                  deficit: [
                    {
                      slot_id: 1,
                      ams_id: 0,
                      tray_id: 2,
                      filament_type: 'PLA',
                      required_grams: 505,
                      remaining_grams: 196,
                      printer_name: 'P1S right',
                    },
                  ],
                },
              },
              { status: 409 },
            );
          }
          return HttpResponse.json({ ...waitingItem, skip_filament_check: true });
        }),
      );

      render(<QueuePage />);

      await userEvent.click(await screen.findByTitle('Print Anyway'));
      await screen.findByText(/P1S right: Slot 1: needs 505 g, 196 g remaining/i);
      // The modal's button; the row's own is an icon with the same label.
      await userEvent.click(screen.getByText('Print Anyway'));

      await waitFor(() => expect(calls).toEqual([false, true]));
    });

    it('is not offered when the filament is not loaded at all', async () => {
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([{ ...waitingItem, waiting_reason: 'Waiting for filament: P1S right (needs PLA (Red))' }]),
        ),
      );

      render(<QueuePage />);

      await screen.findByText(/needs PLA \(Red\)/);
      expect(screen.queryByTitle('Print Anyway')).not.toBeInTheDocument();
    });

    // A job on its own printer names a missing filament next to its short
    // spool; "Print Anyway" would print without it (#3966).
    it('is not offered on a pinned job that also lacks a filament', async () => {
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([
            {
              ...waitingItem,
              printer_id: 1,
              target_model: null,
              waiting_reason: 'Waiting for filament: PETG #2850E0, PLA (196 g left, needs 505 g)',
            },
          ]),
        ),
      );

      render(<QueuePage />);

      await screen.findByText(/PETG #2850E0/);
      expect(screen.queryByTitle('Print Anyway')).not.toBeInTheDocument();
    });

    it('is offered on a pinned job whose spools are only short', async () => {
      server.use(
        http.get('/api/v1/queue/', () =>
          HttpResponse.json([
            {
              ...waitingItem,
              printer_id: 1,
              target_model: null,
              waiting_reason: 'Waiting for filament: PLA (196 g left, needs 505 g)',
            },
          ]),
        ),
      );

      render(<QueuePage />);

      expect(await screen.findByTitle('Print Anyway')).toBeInTheDocument();
    });
  });

  describe('filament-not-loaded ▶ flow (#2799)', () => {
    /**
     * The scheduler held the item because a filament it prints has no tray on
     * the printer. ▶ asks the backend first: still missing is a 409 with the
     * missing filaments, and "Print Anyway" retries with skip_filament_check.
     */
    const heldItem = {
      ...mockQueueItems[0],
      manual_start: true,
      waiting_reason: 'Needs PETG #2850E0',
    };

    it('shows the missing filament and retries with skip_filament_check', async () => {
      let secondCallSkippedCheck: boolean | null = null;
      let attempts = 0;
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([heldItem])),
        http.post('/api/v1/queue/:id/start', ({ request }) => {
          attempts += 1;
          if (attempts === 1) {
            return HttpResponse.json(
              { detail: { code: 'unmatched_filament', missing: ['PETG #2850E0'] } },
              { status: 409 },
            );
          }
          secondCallSkippedCheck = new URL(request.url).searchParams.get('skip_filament_check') === 'true';
          return HttpResponse.json({ ...heldItem, manual_start: false });
        }),
      );

      render(<QueuePage />);

      const playButton = await screen.findByTitle(/Start Print|do not have permission to start prints/i);
      await userEvent.click(playButton);

      await waitFor(() => expect(attempts).toBe(1));
      await screen.findByText('Filament not loaded');
      // The dialog's message names what to load; the row says it too.
      expect(screen.getByText(/no tray with this filament[\s\S]*PETG #2850E0/)).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: /Print Anyway/i }));

      await waitFor(() => expect(secondCallSkippedCheck).toBe(true));
      expect(attempts).toBe(2);
    });

    // "Print Anyway" skips both checks, so one question names both (#3966).
    it('names the short spools in the same question', async () => {
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([heldItem])),
        http.post('/api/v1/queue/:id/start', () =>
          HttpResponse.json(
            {
              detail: {
                code: 'unmatched_filament',
                missing: ['PETG #2850E0'],
                deficit: [{ slot_id: 1, required_grams: 270, remaining_grams: 200, filament_type: 'PLA' }],
              },
            },
            { status: 409 },
          ),
        ),
      );

      render(<QueuePage />);

      await userEvent.click(await screen.findByTitle(/Start Print|do not have permission to start prints/i));

      await screen.findByText('Filament not loaded');
      expect(
        screen.getByText(/no tray with this filament[\s\S]*PETG #2850E0[\s\S]*Slot 1: needs 270 g, 200 g remaining/),
      ).toBeInTheDocument();
    });
  });

  // #2667: mobile can't drag-reorder the queue, so pending rows get up/down
  // arrows. They persist via the same POST /queue/reorder as drag. The
  // buttons live in the DOM at every width (Tailwind `sm:hidden` is CSS-only),
  // so they're clickable in jsdom.
  describe('mobile reorder arrows (#2667)', () => {
    const threePending = [1, 2, 3].map((n) => ({
      ...mockQueueItems[0],
      id: n,
      archive_id: n,
      position: n,
      status: 'pending',
      archive_name: `Pending ${n}`,
    }));

    it('renders Move Up / Move Down controls for pending items', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(threePending)));
      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Pending 1')).toBeInTheDocument());

      // One pair per pending row.
      expect(screen.getAllByTitle('Move Up')).toHaveLength(3);
      expect(screen.getAllByTitle('Move Down')).toHaveLength(3);
    });

    it('moving the first item down persists the swapped order', async () => {
      let reorderBody: { items: { id: number; position: number }[] } | null = null;
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json(threePending)),
        http.post('/api/v1/queue/reorder', async ({ request }) => {
          reorderBody = (await request.json()) as typeof reorderBody;
          return HttpResponse.json({ message: 'ok' });
        }),
      );
      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Pending 1')).toBeInTheDocument());

      // First row's "Move Down": item 1 drops below item 2 → [2, 1, 3].
      await userEvent.click(screen.getAllByTitle('Move Down')[0]);

      await waitFor(() => expect(reorderBody).not.toBeNull());
      expect(reorderBody!.items).toEqual([
        { id: 2, position: 1 },
        { id: 1, position: 2 },
        { id: 3, position: 3 },
      ]);
    });

    it('disables Move Up on the first row and Move Down on the last', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(threePending)));
      render(<QueuePage />);

      await waitFor(() => expect(screen.getByText('Pending 1')).toBeInTheDocument());

      // Rows render top-to-bottom in position order.
      expect(screen.getAllByTitle('Move Up')[0]).toBeDisabled();
      expect(screen.getAllByTitle('Move Down')[2]).toBeDisabled();
    });
  });
  describe('bulk edit G-code injection (#3058)', () => {
    /**
     * gcode_injection is a per-item column the single-item edit modal has
     * always exposed, and PATCH /queue/bulk has always accepted — only the
     * bulk dialog left it out, so turning injection on for a whole queue
     * meant opening every item.
     */
    const settingsWithSnippets = {
      auto_archive: true,
      gcode_snippets: '{"X1C":{"start_gcode":"","end_gcode":"M400"}}',
    };

    /** Select the one pending row and open the bulk edit dialog. */
    const openBulkEdit = async () => {
      render(<QueuePage />);
      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      await userEvent.click(screen.getByText('Select All'));
      await userEvent.click(await screen.findByTitle('Edit Selected'));
      return screen.getByText('Edit 1 Item').closest('div')!.parentElement!;
    };

    it('offers the toggle when a G-code snippet is configured', async () => {
      server.use(http.get('/api/v1/settings/', () => HttpResponse.json(settingsWithSnippets)));

      await openBulkEdit();

      expect(await screen.findByText('Inject G-code')).toBeInTheDocument();
    });

    it('hides the toggle when no snippet is configured', async () => {
      await openBulkEdit();

      // The dialog is open — other queue options are there, injection is not.
      expect(screen.getByText('Staged (manual start)')).toBeInTheDocument();
      expect(screen.queryByText('Inject G-code')).not.toBeInTheDocument();
    });

    it('sends gcode_injection with the bulk PATCH once toggled on', async () => {
      let patchBody: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json(settingsWithSnippets)),
        http.patch('/api/v1/queue/bulk', async ({ request }) => {
          patchBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ updated_count: 1, skipped_count: 0, message: 'Updated 1 items' });
        }),
      );

      const dialog = await openBulkEdit();

      const row = (await screen.findByText('Inject G-code')).closest('div')!;
      await userEvent.click(within(row).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(patchBody).not.toBeNull());
      expect(patchBody!.item_ids).toEqual([1]);
      expect(patchBody!.gcode_injection).toBe(true);
    });

    it('leaves gcode_injection out of the PATCH while it stays on "no change"', async () => {
      let patchBody: Record<string, unknown> | null = null;
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json(settingsWithSnippets)),
        http.patch('/api/v1/queue/bulk', async ({ request }) => {
          patchBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ updated_count: 1, skipped_count: 0, message: 'Updated 1 items' });
        }),
      );

      const dialog = await openBulkEdit();

      // Change something else entirely; injection must not ride along as false.
      const stagedRow = screen.getByText('Staged (manual start)').closest('div')!;
      await userEvent.click(within(stagedRow).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(patchBody).not.toBeNull());
      expect(patchBody!.manual_start).toBe(true);
      expect('gcode_injection' in patchBody!).toBe(false);
    });

    it("shows the server's reason when the edit is refused (#4026)", async () => {
      const reason = "owner created this job and can't print on that cost center";
      server.use(http.patch('/api/v1/queue/bulk', () => HttpResponse.json({ detail: reason }, { status: 403 })));

      const dialog = await openBulkEdit();
      const stagedRow = screen.getByText('Staged (manual start)').closest('div')!;
      await userEvent.click(within(stagedRow).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      expect(await screen.findByText(reason)).toBeInTheDocument();
    });
  });

  describe("a job's own label (#3847)", () => {
    const labelled = (id: number, name: string, label: string | null) => ({
      ...mockQueueItems[0],
      id,
      archive_name: name,
      label,
    });

    it('shows the label on the card', async () => {
      server.use(...serveQueue([labelled(1, 'Benchy', 'Order #7652')] as MockItem[]));
      render(<QueuePage />);

      const chip = await screen.findByTestId('queue-item-label');
      expect(chip).toHaveTextContent('Order #7652');
    });

    it('filters the queue and asks the history for the same label', async () => {
      const historyLabels: (string | null)[] = [];
      server.use(
        // Ahead of serveQueue's own history handler: the first match answers.
        http.get('/api/v1/queue/history', ({ request }) => {
          historyLabels.push(new URL(request.url).searchParams.get('label'));
          return HttpResponse.json({ items: [], total: 0, locations: [] });
        }),
        ...serveQueue([labelled(1, 'Benchy', 'Order #7652'), labelled(2, 'Cube', 'Order #11')] as MockItem[]),
      );
      render(<QueuePage />);
      await screen.findByText('Cube');

      await userEvent.type(screen.getByLabelText('Filter by label'), '7652');

      await waitFor(() => expect(screen.queryByText('Cube')).toBeNull());
      expect(screen.getByText('Benchy')).toBeInTheDocument();
      await waitFor(() => expect(historyLabels).toContain('7652'));
    });

    const fivePending = [1, 2, 3, 4, 5].map((n) => ({
      ...labelled(n, `Pending ${n}`, n >= 4 ? 'Order #7652' : null),
      archive_id: n,
      position: n,
      status: 'pending',
    }));

    it('reorders the filtered jobs among their own places, not ahead of the hidden ones', async () => {
      let reorderBody: { items: { id: number; position: number }[] } | null = null;
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json(fivePending)),
        http.post('/api/v1/queue/reorder', async ({ request }) => {
          reorderBody = (await request.json()) as typeof reorderBody;
          return HttpResponse.json({ message: 'ok' });
        }),
      );
      render(<QueuePage />);
      await screen.findByText('Pending 1');

      await userEvent.type(screen.getByLabelText('Filter by label'), '7652');
      await waitFor(() => expect(screen.queryByText('Pending 1')).toBeNull());
      await userEvent.click(screen.getAllByTitle('Move Down')[0]);

      await waitFor(() => expect(reorderBody).not.toBeNull());
      expect(reorderBody!.items).toEqual([
        { id: 5, position: 4 },
        { id: 4, position: 5 },
      ]);
    });

    it('drops a selected job the filter hides from the selection', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json(fivePending)));
      render(<QueuePage />);
      await screen.findByText('Pending 1');
      await userEvent.click(screen.getByText('Select All'));

      await userEvent.type(screen.getByLabelText('Filter by label'), '7652');
      await waitFor(() => expect(screen.queryByText('Pending 1')).toBeNull());
      await userEvent.click(await screen.findByTitle('Edit Selected'));

      expect(screen.getByText(/^Edit 2 Item/)).toBeInTheDocument();
    });

    it('sets and removes the label in bulk', async () => {
      const bodies: Record<string, unknown>[] = [];
      server.use(
        http.patch('/api/v1/queue/bulk', async ({ request }) => {
          bodies.push((await request.json()) as Record<string, unknown>);
          return HttpResponse.json({ updated_count: 1, skipped_count: 0, message: 'Updated 1 items' });
        }),
      );
      render(<QueuePage />);
      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      await userEvent.click(screen.getByText('Select All'));
      await userEvent.click(await screen.findByTitle('Edit Selected'));
      let dialog = screen.getByText('Edit 1 Item').closest('div')!.parentElement!;

      await userEvent.selectOptions(within(dialog).getByLabelText('Label', { selector: 'select' }), 'set');
      // "Set to" with nothing typed is no change, not a removal.
      expect(within(dialog).getByText('Apply Changes').closest('button')).toBeDisabled();
      await userEvent.type(within(dialog).getByLabelText('Label', { selector: 'input' }), 'Order #3');
      await userEvent.click(within(dialog).getByText('Apply Changes'));
      await waitFor(() => expect(bodies).toHaveLength(1));
      expect(bodies[0].label).toBe('Order #3');

      await userEvent.click(screen.getByText('Select All'));
      await userEvent.click(await screen.findByTitle('Edit Selected'));
      dialog = screen.getByText('Edit 1 Item').closest('div')!.parentElement!;
      await userEvent.selectOptions(within(dialog).getByLabelText('Label', { selector: 'select' }), 'clear');
      await userEvent.click(within(dialog).getByText('Apply Changes'));
      await waitFor(() => expect(bodies).toHaveLength(2));
      expect(bodies[1]).toHaveProperty('label', null);
    });
  });

  describe('bulk edit ask-for-outcome (#1898)', () => {
    const openBulkEdit = async () => {
      render(<QueuePage />);
      await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
      await userEvent.click(screen.getByText('Select All'));
      await userEvent.click(await screen.findByTitle('Edit Selected'));
      return screen.getByText('Edit 1 Item').closest('div')!.parentElement!;
    };

    const captureBulkPatch = () => {
      const captured: { body: Record<string, unknown> | null } = { body: null };
      server.use(
        http.patch('/api/v1/queue/bulk', async ({ request }) => {
          captured.body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ updated_count: 1, skipped_count: 0, message: 'Updated 1 items' });
        }),
      );
      return captured;
    };

    it('sends confirm_outcome with the bulk PATCH once toggled', async () => {
      const captured = captureBulkPatch();
      const dialog = await openBulkEdit();

      const row = within(dialog).getByText('Ask for outcome').closest('div')!;
      await userEvent.click(within(row).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(captured.body).not.toBeNull());
      expect(captured.body!.item_ids).toEqual([1]);
      expect(captured.body!.confirm_outcome).toBe(true);
    });

    it('sends clears_plate with the bulk PATCH once toggled (#3576)', async () => {
      const captured = captureBulkPatch();
      const dialog = await openBulkEdit();

      const row = within(dialog).getByText('Clears plate automatically').closest('div')!;
      await userEvent.click(within(row).getByText('Off'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(captured.body).not.toBeNull());
      expect(captured.body!.clears_plate).toBe(false);
    });

    it('cannot switch clears_plate on without printers:clear_plate (#3576)', async () => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({
            id: 7,
            username: 'helper',
            is_admin: false,
            permissions: ['queue:read_all', 'queue:update_all', 'queue:create', 'printers:read', 'printers:control'],
          }),
        ),
      );
      try {
        const dialog = await openBulkEdit();

        const row = within(dialog).getByText('Clears plate automatically').closest('div')!;
        const on = within(row).getByText('On');
        await waitFor(() => expect(on).toBeDisabled());
        expect(on).toHaveAttribute('title', 'You do not have permission to control printers');
        expect(within(row).getByText('Off')).toBeEnabled();
        // Other options are not affected.
        const timelapseRow = within(dialog).getByText('Timelapse').closest('div')!;
        expect(within(timelapseRow).getByText('On')).toBeEnabled();
      } finally {
        setAuthToken(null);
      }
    });

    it('leaves clears_plate out of the PATCH while it stays on "no change" (#3576)', async () => {
      const captured = captureBulkPatch();
      const dialog = await openBulkEdit();

      const timelapseRow = within(dialog).getByText('Timelapse').closest('div')!;
      await userEvent.click(within(timelapseRow).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(captured.body).not.toBeNull());
      expect('clears_plate' in captured.body!).toBe(false);
    });

    it('leaves confirm_outcome out of the PATCH while it stays on "no change"', async () => {
      const captured = captureBulkPatch();
      const dialog = await openBulkEdit();

      const timelapseRow = within(dialog).getByText('Timelapse').closest('div')!;
      await userEvent.click(within(timelapseRow).getByText('On'));
      await userEvent.click(within(dialog).getByText('Apply Changes'));

      await waitFor(() => expect(captured.body).not.toBeNull());
      expect(captured.body!.timelapse).toBe(true);
      expect('confirm_outcome' in captured.body!).toBe(false);
    });
  });

  // The page used to load the whole queue, history included, every five
  // seconds; on a farm that stalled the server for over a minute.
  describe('history from the server', () => {
    it('asks /queue/ for active work only', async () => {
      const statuses: (string | null)[] = [];
      server.use(
        http.get('/api/v1/queue/', ({ request }) => {
          statuses.push(new URL(request.url).searchParams.get('status'));
          return HttpResponse.json([mockQueueItems[0]]);
        }),
      );
      render(<QueuePage />);

      await screen.findByText('Test Print 1');
      expect(statuses.length).toBeGreaterThan(0);
      expect(statuses.every((s) => s === 'pending,printing,skipped')).toBe(true);
    });

    it('does not ask /queue/ at all while a finished status is selected', async () => {
      const user = userEvent.setup();
      const activeCalls: string[] = [];
      server.use(
        http.get('/api/v1/queue/', ({ request }) => {
          activeCalls.push(new URL(request.url).searchParams.get('status') ?? '');
          return HttpResponse.json([]);
        }),
      );
      render(<QueuePage />);
      await waitFor(() => expect(activeCalls.length).toBeGreaterThan(0));

      await user.selectOptions(screen.getByDisplayValue('All Status'), 'completed');
      activeCalls.length = 0;
      await user.click(await screen.findByRole('button', { name: /^History/ }));

      expect(await screen.findByText('Completed Print')).toBeInTheDocument();
      expect(activeCalls).toEqual([]);
    });

    it('sends the sort to the server', async () => {
      const user = userEvent.setup();
      const requests: URLSearchParams[] = [];
      server.use(
        http.get('/api/v1/queue/history', ({ request }) => {
          requests.push(new URL(request.url).searchParams);
          return HttpResponse.json({ items: [mockQueueItems[2]], total: 1, locations: [] });
        }),
      );
      render(<QueuePage />);
      await user.click(await screen.findByRole('button', { name: /^History/ }));
      await screen.findByText('Completed Print');

      await user.selectOptions(screen.getByDisplayValue('Sort by Date'), 'name');
      await waitFor(() => expect(requests.at(-1)?.get('sort_by')).toBe('name'));
      expect(requests.at(-1)?.get('reverse')).toBeNull();

      await user.click(screen.getByTitle('Descending (newest first)'));
      await waitFor(() => expect(requests.at(-1)?.get('reverse')).toBe('true'));
    });

    it('offers the target locations found only in history', async () => {
      server.use(
        http.get('/api/v1/queue/history', () =>
          HttpResponse.json({ items: [mockQueueItems[2]], total: 1, locations: ['Annex'] }),
        ),
      );
      render(<QueuePage />);

      expect(await screen.findByRole('option', { name: 'Annex' })).toBeInTheDocument();
    });

    it('counts every run of a batch, including those past the page', async () => {
      const user = userEvent.setup();
      const run = (id: number, status: string) => ({
        ...mockQueueItems[2],
        id,
        status,
        batch_id: 7,
        batch_name: 'Order 7',
      });
      server.use(
        http.get('/api/v1/queue/history', () =>
          // One row on the page; the second run of its batch rides along after it
          HttpResponse.json({ items: [run(70, 'completed'), run(71, 'failed')], total: 1, locations: [] }),
        ),
      );
      render(<QueuePage />);
      await user.click(await screen.findByRole('button', { name: /^History/ }));

      // The failed run is past the page, yet the batch row counts it
      const batchRow = (await screen.findByText('Order 7')).closest('button') as HTMLElement;
      const failedCount = batchRow.querySelector('span.text-red-700');
      expect(failedCount?.textContent).toBe('1');
    });

    it('clears history with one request carrying the filters', async () => {
      const user = userEvent.setup();
      let clearUrl: URL | null = null;
      let deletes = 0;
      server.use(
        http.post('/api/v1/queue/history/clear', ({ request }) => {
          clearUrl = new URL(request.url);
          return HttpResponse.json({ cleared: 4, kept: 1 });
        }),
        http.delete('/api/v1/queue/:id', () => {
          deletes += 1;
          return HttpResponse.json({ deleted: true });
        }),
      );
      render(<QueuePage />);
      await user.click(await screen.findByRole('button', { name: /^History/ }));
      await user.selectOptions(await screen.findByDisplayValue('All Status'), 'completed');

      await user.click(await screen.findByRole('button', { name: /clear history/i }));
      await screen.findByText(/Are you sure you want to remove all 1 item/i);
      // The modal's confirm button is the second "Clear History"
      await user.click(screen.getAllByRole('button', { name: /clear history/i }).at(-1)!);

      await waitFor(() => expect(clearUrl).not.toBeNull());
      expect(clearUrl!.searchParams.get('status')).toBe('completed');
      expect(deletes).toBe(0);
      expect(
        await screen.findByText('Cleared 4 history item(s) Kept 1 that batch orders still need.'),
      ).toBeInTheDocument();
    });
  });
});

describe('QueuePage: jobs held by failed prints on printers of their model', () => {
  it('offers Resume for the model the scheduler names', async () => {
    let resumed: string | null = null;
    server.use(
      http.get('/api/v1/queue/', () =>
        HttpResponse.json([
          {
            ...mockQueueItems[0],
            printer_id: null,
            printer_name: null,
            // The version checked last, not the one whose printer failed (#3965).
            target_model: 'P1S',
            require_previous_success: true,
            waiting_reason: 'X1C: Last print failed: X1C-1; P1S: Busy: P1S-1',
            gate_failed_models: ['X1C'],
          },
        ]),
      ),
      http.post('/api/v1/queue/model/:model/resume', ({ params }) => {
        resumed = params.model as string;
        return HttpResponse.json({ acknowledged: 2, printers: 2 });
      }),
    );
    const user = userEvent.setup();
    render(<QueuePage />);

    await user.click(await screen.findByRole('button', { name: /resume after failure/i }));
    // The confirm dialog's own button carries the same label.
    await waitFor(() => expect(screen.getAllByRole('button', { name: /resume after failure/i })).toHaveLength(2));
    await user.click(screen.getAllByRole('button', { name: /resume after failure/i })[1]);

    await waitFor(() => expect(resumed).toBe('X1C'));
  });

  it('offers nothing for a job no failed printer holds', async () => {
    server.use(
      http.get('/api/v1/queue/', () =>
        HttpResponse.json([
          {
            ...mockQueueItems[0],
            printer_id: null,
            printer_name: null,
            target_model: 'X1C',
            require_previous_success: true,
            waiting_reason: 'Busy: X1C-1',
            gate_failed_models: [],
          },
        ]),
      ),
    );
    render(<QueuePage />);

    expect(await screen.findByText('Busy: X1C-1')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /resume after failure/i })).toBeNull();
  });
});

describe('QueuePage duplicate', () => {
  let requests: number[][];
  let skippedByServer: number;
  let release: (() => void) | null;
  let queueGets: number;
  const DUP = 'Duplicate (add another copy to the queue)';
  const printerJob = { ...mockQueueItems[0], id: 11, archive_id: 11, archive_name: 'Printer Job' };
  const modelJob = { ...mockQueueItems[0], id: 12, archive_id: 12, archive_name: 'Model Job', printer_id: null, target_model: 'A1' };

  const setup = (items: MockItem[], { hold = false } = {}) => {
    server.use(
      // Counts queue fetches, then falls through to the regular queue handler.
      http.get('/api/v1/queue/', () => { queueGets += 1; }),
      ...serveQueue(items),
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.post('/api/v1/queue/duplicate', async ({ request }) => {
        const { item_ids } = (await request.json()) as { item_ids: number[] };
        requests.push(item_ids);
        if (hold) await new Promise<void>((resolve) => { release = resolve; });
        const copied = item_ids.slice(0, item_ids.length - skippedByServer);
        return HttpResponse.json({ created_ids: copied.map((id) => 100 + id), skipped_count: skippedByServer });
      })
    );
  };

  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => {
      if (key === 'queue.historyCollapsed') return 'false';
      if (key === 'queue.viewMode') return 'list';
      return null;
    });
    requests = [];
    skippedByServer = 0;
    release = null;
    queueGets = 0;
  });

  it('offers Duplicate on queued and printing jobs, not on history', async () => {
    setup(mockQueueItems);
    render(<QueuePage />);
    await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
    expect(screen.getAllByRole('button', { name: DUP })).toHaveLength(2);
  });

  it('does not offer Duplicate for a printer-card upload whose file is deleted on dispatch (#2819)', async () => {
    setup([{ ...mockQueueItems[0], archive_id: null, library_file_id: 7, cleanup_library_after_dispatch: true }]);
    render(<QueuePage />);
    await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: DUP })).not.toBeInTheDocument();
  });

  it('offers Duplicate for a cross-model job, whose candidates the backend copies', async () => {
    setup([
      {
        ...mockQueueItems[0],
        archive_id: null,
        printer_id: null,
        target_model: 'X1C',
        variants: [
          { library_file_id: 1, filename: 'a.gcode.3mf', target_model: 'X1C', position: 0 },
          { library_file_id: 2, filename: 'b.gcode.3mf', target_model: 'H2D', position: 1 },
        ],
      },
    ]);
    render(<QueuePage />);
    expect(await screen.findByRole('button', { name: DUP })).toBeInTheDocument();
  });

  it('a row copy asks the backend for that job and leaves the selection alone', async () => {
    const user = userEvent.setup();
    setup([printerJob, modelJob]);
    render(<QueuePage />);
    await waitFor(() => expect(screen.getByText('Model Job')).toBeInTheDocument());
    await user.click(screen.getByText('Select All'));
    expect(await screen.findByText('2 selected')).toBeInTheDocument();
    const [first] = screen.getAllByRole('button', { name: DUP });
    await user.click(first);
    expect(await screen.findByText('Added 1 job(s) to the end of the queue')).toBeInTheDocument();
    expect(requests).toHaveLength(1);
    expect(requests[0]).toHaveLength(1);
    expect(screen.getByText('2 selected')).toBeInTheDocument();
  });

  it('disables the row button while a copy is being made', async () => {
    const user = userEvent.setup();
    setup([printerJob], { hold: true });
    render(<QueuePage />);
    const button = await screen.findByRole('button', { name: DUP });
    await user.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    release?.();
    await waitFor(() => expect(button).not.toBeDisabled());
  });

  it('bulk Duplicate copies the selection in one request, says what was skipped and refreshes the queue', async () => {
    const user = userEvent.setup();
    skippedByServer = 1;
    setup([printerJob, modelJob]);
    render(<QueuePage />);
    await waitFor(() => expect(screen.getByText('Model Job')).toBeInTheDocument());
    await user.click(screen.getByText('Select All'));
    const gets = queueGets;
    await user.click(await screen.findByTitle('Duplicate'));
    expect(await screen.findByText("Added 1 job(s); skipped 1 that can't be duplicated")).toBeInTheDocument();
    expect(requests).toEqual([expect.arrayContaining([11, 12])]);
    await waitFor(() => expect(queueGets).toBeGreaterThan(gets));
    expect(screen.queryByText('2 selected')).not.toBeInTheDocument();
  });

  it('disables bulk Duplicate when none of the selected jobs can be duplicated', async () => {
    const user = userEvent.setup();
    setup([{ ...mockQueueItems[0], archive_id: null, library_file_id: 7, cleanup_library_after_dispatch: true }]);
    render(<QueuePage />);
    await waitFor(() => expect(screen.getByText('Test Print 1')).toBeInTheDocument());
    await user.click(screen.getByText('Select All'));
    expect(await screen.findByTitle('None of the selected jobs can be duplicated')).toBeDisabled();
  });
});
