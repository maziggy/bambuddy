/**
 * Tests for the QueuePage component.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { openComboboxOptions, render, selectComboboxOption } from '../utils';
import { QueuePage } from '../../pages/QueuePage';
import { PrintersPage } from '../../pages/PrintersPage';
import { useAuth } from '../../contexts/AuthContext';
import { setAuthToken } from '../../api/client';
import { Route, Routes } from 'react-router';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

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
    bed_levelling: true,
    flow_cali: false,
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
    bed_levelling: true,
    flow_cali: false,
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
    bed_levelling: true,
    flow_cali: false,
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
    is_active: true,
    enabled: true,
    created_at: '2024-01-01T00:00:00Z',
  },
];

function historyHandler(items: Array<(typeof mockQueueItems)[number] & { label?: string }>) {
  return http.get('/api/v1/queue/history', ({ request }) => {
    const params = new URL(request.url).searchParams;
    const status = params.get('status');
    const label = params.get('label')?.toLowerCase();
    const history = items.filter((item) =>
      ['completed', 'failed', 'skipped', 'cancelled'].includes(item.status) &&
      (!status || item.status === status) && (!label || item.label?.toLowerCase().includes(label)));
    const offset = Number(params.get('offset') ?? 0);
    const limit = Number(params.get('limit') ?? 50);
    return HttpResponse.json({
      items: history.slice(offset, offset + limit),
      related_items: [],
      total: history.length,
      locations: [],
    });
  });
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
      http.get('/api/v1/queue/', () => {
        return HttpResponse.json(mockQueueItems.filter((item) => item.status !== 'completed'));
      }),
      historyHandler(mockQueueItems),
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

  it.each([
    [2, 0, 'Updated 2 of the selected items.', 'status'],
    [1, 1, 'Updated 1 of the selected items. Skipped 1.', 'alert'],
    [0, 2, 'No items were updated. Skipped 2.', 'alert'],
  ] as const)('reports a bulk edit with %s updates and %s skips', async (updated, skipped, message, role) => {
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json([
        mockQueueItems[0],
        { ...mockQueueItems[0], id: 22, archive_name: 'Second pending item', position: 2 },
      ])),
      http.patch('/api/v1/queue/bulk', () => HttpResponse.json({
        updated_count: updated, skipped_count: skipped, message: 'Raw API message',
      })),
    );
    const user = userEvent.setup();
    render(<QueuePage />);
    await user.click(await screen.findByRole('button', { name: 'Select All' }));
    await user.click(screen.getByRole('button', { name: 'Edit Selected' }));
    const staged = screen.getByText('Staged (manual start)').parentElement!;
    await user.click(within(staged).getByRole('button', { name: 'On' }));
    await user.click(screen.getByRole('button', { name: 'Apply Changes' }));
    const toast = within(screen.getByTestId('toast-viewport'));
    expect(await toast.findByText(message)).toBeInTheDocument();
    expect(toast.getByRole(role)).toHaveTextContent(message);
    expect(toast.queryByText('Raw API message')).not.toBeInTheDocument();
  });

  it.each([['Test Print 1', 1], ['Active Print', 2]] as const)('duplicates the visible job %s', async (name, id) => {
    const copies: number[] = [];
    server.use(
      http.post('/api/v1/queue/:id/duplicate', ({ params }) => {
        copies.push(Number(params.id));
        return HttpResponse.json({ id: 11 }, { status: 201 });
      }),
    );
    render(<QueuePage />);
    const row = (await screen.findByText(name)).closest<HTMLElement>('.group');
    if (!row) throw new Error('Queue row missing');
    await userEvent.click(within(row).getByRole('button', { name: 'Duplicate' }));
    expect(await screen.findByText('Queue item duplicated')).toBeInTheDocument();
    expect(copies).toEqual([id]);
  });

  it('filters cards and history by order number and can bulk-clear it', async () => {
    let update: Record<string, unknown> | undefined;
    const items = mockQueueItems.map((item) => ({ ...item, label: item.id === 2 ? 'AUF-632' : 'AUF-631' }));
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json(items.filter((item) => item.status !== 'completed'))),
      historyHandler(items),
      http.patch('/api/v1/queue/bulk', async ({ request }) => {
        update = await request.json() as Record<string, unknown>;
        return HttpResponse.json({ updated_count: 1, skipped_count: 0 });
      }),
    );
    const user = userEvent.setup();
    render(<QueuePage />);
    expect(await screen.findByText('Order number · AUF-631')).toBeInTheDocument();
    const filter = screen.getByRole('searchbox', { name: 'Filter by order number' });
    await user.type(filter, 'auf-631');
    expect(screen.queryByText('Active Print')).not.toBeInTheDocument();

    await user.click(await screen.findByRole('button', { name: 'Select All' }));
    await user.click(screen.getByRole('button', { name: 'Edit Selected' }));
    await user.click(screen.getByRole('checkbox', { name: 'Change order number' }));
    await user.click(screen.getByRole('button', { name: 'Apply Changes' }));
    await waitFor(() => expect(update).toEqual({ item_ids: [1], label: null }));

    await user.click(screen.getByRole('button', { name: /^History/ }));
    expect(await screen.findByText('Order number · AUF-631')).toBeInTheDocument();
    await user.clear(filter);
    await user.type(filter, 'auf-632');
    await waitFor(() => expect(screen.queryByText('Completed Print')).not.toBeInTheDocument());
  });

  it('continues the current preheat without issuing a second ordinary queue start', async () => {
    let resumed = 0;
    let ordinaryStarts = 0;
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        manual_start: true,
        queue_preheat: {
          stage: 'soak',
          bed_target: 60,
          chamber_target: 40,
          timed_out: false,
          ends_at: new Date(Date.now() + 120_000).toISOString(),
        },
      }])),
      http.post('/api/v1/queue/1/start-now', () => {
        resumed++;
        return HttpResponse.json({ released: true });
      }),
      http.post('/api/v1/queue/1/start', () => {
        ordinaryStarts++;
        return HttpResponse.json({ id: 1 });
      }),
    );
    const user = userEvent.setup();
    render(<QueuePage />);
    const continueButton = await screen.findByRole('button', { name: 'Start Now' });
    expect(screen.getByText('Heat soak')).toBeInTheDocument();
    await user.click(continueButton);
    await waitFor(() => expect(resumed).toBe(1));
    expect(ordinaryStarts).toBe(0);
  });

  it('groups actionable queue tasks and opens the linked printer card', async () => {
    const activePrinter = mockPrinters[0];
    const otherPrinter = { ...activePrinter, id: 2, name: 'Other Printer', require_plate_clear: true };
    const pending = mockQueueItems[0];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([activePrinter, otherPrinter])),
      http.get('/api/v1/printers/:id/status', ({ params }) => HttpResponse.json({
        connected: true,
        state: 'IDLE',
        awaiting_plate_clear: Number(params.id) === 2,
        temperatures: { nozzle: 25, bed: 25, chamber: 25 },
        vt_tray: [],
      })),
      http.get('/api/v1/settings/ui-preferences', () => HttpResponse.json({ require_plate_clear: false })),
      http.get('/api/v1/queue/', () => HttpResponse.json([
        { ...pending, manual_start: true },
        { ...pending, id: 4, archive_name: 'Interlocked job', waiting_reason: 'Waiting on enclosure door', wait_requires_attention: true },
        { ...pending, id: 5, archive_name: 'Clear bed job', printer_id: 2, printer_name: 'Other Printer' },
        { ...pending, id: 6, archive_name: 'Routing problem', printer_id: null, target_model: 'P1S', waiting_reason: 'No P1S printers', wait_requires_attention: true },
        { ...pending, id: 7, archive_name: 'Busy job', printer_id: null, target_model: 'P1S', waiting_reason: 'Busy: P1S', wait_requires_attention: false },
        { ...pending, id: 8, archive_name: 'Future job', manual_start: true, scheduled_time: '2099-01-01T00:00:00Z' },
        { ...pending, id: 9, archive_name: 'Dispatching job', manual_start: true, dispatching: true },
        mockQueueItems[1],
      ])),
    );
    vi.mocked(localStorage.getItem).mockImplementation((key) => key === 'printerPageView' ? 'camwall' : null);
    window.history.replaceState(null, '', '/queue');
    try {
      render(
        <Routes>
          <Route path="/queue" element={<QueuePage />} />
          <Route path="/printers" element={<PrintersPage />} />
        </Routes>,
      );
      await userEvent.click(screen.getByRole('button', { name: 'Tasks' }));
      const printerGroup = await screen.findByRole('region', { name: 'Test Printer' });
      expect(within(printerGroup).getByText('Test Print 1')).toBeInTheDocument();
      expect(within(printerGroup).getByText('Waiting on enclosure door')).toBeInTheDocument();
      const otherPrinterGroup = await screen.findByRole('region', { name: 'Other Printer' });
      expect(within(otherPrinterGroup).getByText('Clear bed job')).toBeInTheDocument();
      expect(within(otherPrinterGroup).getByText('Clear the print bed and confirm')).toBeInTheDocument();
      const modelGroup = screen.getByRole('region', { name: 'Any P1S' });
      expect(within(modelGroup).getByText('Routing problem')).toBeInTheDocument();
      for (const notATask of ['Busy job', 'Future job', 'Dispatching job', 'Active Print']) {
        expect(screen.queryByText(notATask)).not.toBeInTheDocument();
      }
      const printerLink = within(otherPrinterGroup).getByRole('link', { name: 'Other Printer' });
      expect(printerLink).toHaveAttribute('href', '/printers#printer-card-2');
      await userEvent.click(printerLink);
      await waitFor(() => expect(document.getElementById('printer-card-2')).toBeVisible());
      expect(window.location.pathname).toBe('/printers');
      expect(window.location.hash).toBe('#printer-card-2');
    } finally {
      window.history.replaceState(null, '', '/');
    }
  });

  it('uses the existing start flow for an editable task', async () => {
    const started: number[] = [];
    let staged = true;
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json([{ ...mockQueueItems[0], manual_start: staged }])),
      http.post('/api/v1/queue/:id/start', ({ params }) => {
        started.push(Number(params.id));
        staged = false;
        return HttpResponse.json({ success: true });
      }),
    );
    render(<QueuePage />);
    await userEvent.click(screen.getByRole('button', { name: 'Tasks' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Start Print' }));
    expect(await screen.findByText('No queued jobs need attention.')).toBeInTheDocument();
    expect(started).toEqual([1]);
  });

  it('only offers actions for owned tasks and hides printer links without printer read permission', async () => {
    const pending = mockQueueItems[0];
    setAuthToken('queue-task-fixture');
    try {
      server.use(
        http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('/api/v1/auth/me', () => HttpResponse.json({
          id: 21, username: 'operator', is_active: true, is_admin: false,
          permissions: ['queue:read_all', 'queue:update_own'],
        })),
        http.get('/api/v1/printers/', () => HttpResponse.json({ detail: 'Forbidden' }, { status: 403 })),
        http.get('/api/v1/queue/', () => HttpResponse.json([
          { ...pending, manual_start: true, created_by_id: 21 },
          { ...pending, id: 4, archive_name: 'Other user job', manual_start: true, created_by_id: 22 },
        ])),
      );
      function AuthenticatedQueue() {
        const { user } = useAuth();
        return user ? <QueuePage /> : null;
      }
      render(<AuthenticatedQueue />);
      await userEvent.click(await screen.findByRole('button', { name: 'Tasks' }));
      const printerGroup = await screen.findByRole('region', { name: 'Test Printer' });
      const [own, other] = within(printerGroup).getAllByRole('listitem');
      expect(within(own).getByRole('button', { name: 'Start Print' })).toBeEnabled();
      expect(within(own).getByRole('button', { name: 'Edit' })).toBeEnabled();
      expect(within(other).queryByRole('button')).not.toBeInTheDocument();
      expect(within(printerGroup).queryByRole('link')).not.toBeInTheDocument();
    } finally {
      setAuthToken(null);
    }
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
    it('shows each model alternative with its own plate and materials while keeping the batch', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        archive_id: null, printer_id: null, target_model: 'H2S', batch_name: 'Order fixture',
        variants: [
          { library_file_id: 7, target_model: 'H2S', filename: 'a.3mf', position: 0,
            plate_id: 2, required_filament_types: ['PLA', 'PETG'] },
          { library_file_id: 8, target_model: 'H2C', filename: 'b.3mf', position: 1,
            plate_id: 3, required_filament_types: ['ABS'] },
        ],
      }])));

      render(<QueuePage />);
      expect(await screen.findByText('Order fixture')).toBeInTheDocument();
      expect(screen.getByText('H2S · Plate 2 · PLA / PETG')).toBeInTheDocument();
      expect(screen.getByText('H2C · Plate 3 · ABS')).toBeInTheDocument();
    });

    it('shows a dispatched colour difference and the running job’s backup tray', async () => {
      const substitution = { slot_id: 1, type: 'PLA', wanted: '#FFFFFF', got: '#FF0000', tray: 2 };
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([
          { ...mockQueueItems[0], ams_mapping: [2] },
          { ...mockQueueItems[1], ams_mapping: [2], color_substitutions: [substitution] },
        ])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
          connected: true, state: 'RUNNING', current_archive_id: 2, current_plate_id: 1,
          current_backup_trays: { 2: 1 }, ams: [], vt_tray: [],
        })),
      );
      render(<QueuePage />);
      const active = (await screen.findByText('Active Print')).closest('.group') as HTMLElement;
      expect(await within(active).findByText('Slot 1: #FFFFFF requested, #FF0000 loaded')).toBeInTheDocument();
      expect(await within(active).findByText('AMS backup spool: A3 → A2')).toBeInTheDocument();
      const pending = screen.getByText('Test Print 1').closest('.group') as HTMLElement;
      expect(within(pending).queryByText(/AMS backup spool/)).not.toBeInTheDocument();
    });

    it('links a queued library file to its file manager highlight', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([
        { ...mockQueueItems[0], archive_id: null, archive_name: null, library_file_id: 92, library_file_name: 'linked.gcode.3mf' },
      ])));
      render(<QueuePage />);
      expect(await screen.findByTitle('View in File Manager')).toHaveAttribute('href', '/files?highlight=92');
    });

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

    it('shows an if-started-now ETA for an eligible pending item', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([mockQueueItems[0]])));
      render(<QueuePage />);

      const row = (await screen.findByText('Test Print 1')).closest('.group');
      expect(row).not.toBeNull();
      expect(await within(row as HTMLElement).findByTestId('queue-item-eta')).toHaveAttribute(
        'title',
        'Completion time if this job started now',
      );
    });

    it('does not show an ETA behind a running print on the same printer', async () => {
      render(<QueuePage />);

      const row = (await screen.findByText('Test Print 1')).closest('.group');
      expect(row).not.toBeNull();
      expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
    });

    it('does not show an ETA when the printer is busy outside the queue', async () => {
      server.use(
        http.get('/api/v1/queue/', () => HttpResponse.json([mockQueueItems[0]])),
        http.get('/api/v1/printers/1/status', () => HttpResponse.json({
          connected: true,
          state: 'RUNNING',
          awaiting_plate_clear: false,
        })),
      );
      render(<QueuePage />);

      const row = (await screen.findByText('Test Print 1')).closest('.group');
      expect(row).not.toBeNull();
      await waitFor(() => {
        expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
      });
    });

    it('does not show an ETA for an unassigned job without a matching idle printer', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        printer_id: null,
        printer_name: null,
        target_model: 'A1',
        archive_name: 'Unassigned A1 Print',
      }])));
      render(<QueuePage />);

      const row = (await screen.findByText('Unassigned A1 Print')).closest('.group');
      expect(row).not.toBeNull();
      expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
    });

    it('shows the ETA only on the next queued item for an idle printer', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([
        { ...mockQueueItems[0], id: 10, position: 1, archive_name: 'First up' },
        { ...mockQueueItems[0], id: 11, position: 2, archive_name: 'Second up' },
        { ...mockQueueItems[0], id: 12, position: 3, archive_name: 'Third up' },
      ])));
      render(<QueuePage />);
      await screen.findByText('Third up');

      await waitFor(() => {
        const etaRows = screen.queryAllByTestId('queue-item-eta').map(element => element.closest('.group')?.textContent);
        expect(etaRows).toHaveLength(1);
        expect(etaRows[0]).toContain('First up');
      });
    });

    it('shows an ETA for a staged item on an idle printer', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([
        { ...mockQueueItems[0], id: 20, position: 1, archive_name: 'Auto first' },
        { ...mockQueueItems[0], id: 21, position: 2, archive_name: 'Staged second', manual_start: true },
      ])));
      render(<QueuePage />);

      const row = (await screen.findByText('Staged second')).closest('.group');
      expect(row).not.toBeNull();
      expect(await within(row as HTMLElement).findByTestId('queue-item-eta')).toBeInTheDocument();
    });

    it('shows an ETA for an unassigned job with a matching idle printer', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        printer_id: null,
        printer_name: null,
        target_model: 'X1C',
        archive_name: 'Unassigned X1C Print',
      }])));
      render(<QueuePage />);

      const row = (await screen.findByText('Unassigned X1C Print')).closest('.group');
      expect(row).not.toBeNull();
      expect(await within(row as HTMLElement).findByTestId('queue-item-eta')).toBeInTheDocument();
    });

    it('does not show an ETA for a job conditional on a previous print', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        archive_name: 'Conditional Print',
        require_previous_success: true,
      }])));
      render(<QueuePage />);

      const row = (await screen.findByText('Conditional Print')).closest('.group');
      expect(row).not.toBeNull();
      expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
    });

    it('does not show an ETA for a waiting or future-scheduled job', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([
        { ...mockQueueItems[0], id: 30, archive_name: 'Waiting Print', waiting_reason: 'Waiting for printer' },
        {
          ...mockQueueItems[0],
          id: 31,
          archive_name: 'Scheduled Print',
          scheduled_time: new Date(Date.now() + 5 * 60 * 60 * 1000).toISOString(),
        },
      ])));
      render(<QueuePage />);

      for (const name of ['Waiting Print', 'Scheduled Print']) {
        const row = (await screen.findByText(name)).closest('.group');
        expect(row).not.toBeNull();
        expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
      }
    });

    it('does not render an ETA for an invalid duration', async () => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([{
        ...mockQueueItems[0],
        archive_name: 'Invalid Duration Print',
        print_time_seconds: -60,
      }])));
      render(<QueuePage />);

      const row = (await screen.findByText('Invalid Duration Print')).closest('.group');
      expect(row).not.toBeNull();
      expect(within(row as HTMLElement).queryByTestId('queue-item-eta')).not.toBeInTheDocument();
      expect(within(row as HTMLElement).queryByText(/^ETA(?:\s|$)/)).not.toBeInTheDocument();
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
    const manyHistory = Array.from({ length: 60 }, (_, i) => ({
      ...mockQueueItems[2],
      id: 100 + i,
      batch_id: null,
      archive_name: `History Item ${String(i).padStart(2, '0')}`,
      completed_at: new Date(Date.UTC(2024, 0, 1, 0, 0, 0) - i * 60000).toISOString(),
    }));

    beforeEach(() => {
      server.use(historyHandler(manyHistory));
    });

    it('caps the History list at one page and reveals the rest on Show more', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));

      await waitFor(() => {
        expect(screen.getByText('History Item 00')).toBeInTheDocument();
      });
      expect(screen.queryByText('History Item 59')).not.toBeInTheDocument();
      expect(screen.getByText('Showing 50 of 60')).toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: /show more/i }));

      await waitFor(() => {
        expect(screen.getByText('History Item 59')).toBeInTheDocument();
      });
      expect(screen.queryByRole('button', { name: /show more/i })).not.toBeInTheDocument();
    });
  });

  describe('empty state', () => {
    it('shows empty state when no queue items', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([]);
        })
      );

      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('No prints scheduled')).toBeInTheDocument();
      });
    });
  });

  describe('filtering', () => {
    it('has printer filter options', async () => {
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('All Printers')).toBeInTheDocument();
      });

      const printerSelect = screen.getByRole('combobox', { name: 'All Printers' });
      const options = openComboboxOptions(printerSelect);
      expect(options.some((option) => option.textContent === 'Unassigned')).toBe(true);
    });

    it('has status filter options', async () => {
      const user = userEvent.setup();
      render(<QueuePage />);

      await waitFor(() => {
        expect(screen.getByText('All Status')).toBeInTheDocument();
      });

      const statusSelect = screen.getByRole('combobox', { name: 'All Status' });
      await user.click(statusSelect);

      expect(screen.getByRole('option', { name: 'Pending' })).toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Printing' })).toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Completed' })).toBeInTheDocument();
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
  });


    it('re-queues the plate the job printed (#3395)', async () => {
      const plate = (index: number) => ({
        index, name: '', has_thumbnail: false, thumbnail_url: null, objects: [`Part ${index}`],
        filaments: [], print_time_seconds: 600, filament_used_grams: 5,
      });
      server.use(
        historyHandler(mockQueueItems.map((i) => (i.id === 3 ? { ...i, plate_id: 2 } : i))),
        http.get('/api/v1/archives/:id/plates', () =>
          HttpResponse.json({ is_multi_plate: true, plates: [plate(1), plate(2), plate(3)] }),
        ),
      );
      const user = userEvent.setup();
      render(<QueuePage />);

      await user.click(await screen.findByRole('button', { name: /^History/ }));
      await screen.findByText('Completed Print');
      await user.click(screen.getAllByTitle('Re-queue')[0]);

      await waitFor(() => {
        expect(screen.getByTestId('selected-plates-summary')).toHaveTextContent(/^Plate 2$/);
      });
    });

  describe('clear history', () => {
    it('clears the filtered history in one request', async () => {
      let cleared: URLSearchParams | undefined;
      server.use(http.post('/api/v1/queue/history/clear', ({ request }) => {
        cleared = new URL(request.url).searchParams;
        return HttpResponse.json({ cleared: 1, kept: 0 });
      }));
      const user = userEvent.setup();
      render(<QueuePage />);
      await user.click(await screen.findByRole('button', { name: /^History/ }));
      const status = await screen.findByRole('combobox', { name: /all status/i });
      selectComboboxOption(status, 'Completed');
      await user.click(await screen.findByRole('button', { name: /^Clear History$/i }));
      const dialog = await screen.findByRole('dialog');
      await user.click(within(dialog).getByRole('button', { name: /^Clear History$/i }));
      await waitFor(() => expect(cleared?.get('status')).toBe('completed'));
    });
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
});

describe('QueuePage: jobs held by failed prints on every printer of their model', () => {
  it('offers Resume for the model', async () => {
    let resumed: string | null = null;
    server.use(
      http.get('/api/v1/queue/', () =>
        HttpResponse.json([
          {
            ...mockQueueItems[0],
            printer_id: null,
            printer_name: null,
            target_model: 'X1C',
            require_previous_success: true,
            waiting_reason: 'The last print failed on every free matching printer',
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
  });


});
