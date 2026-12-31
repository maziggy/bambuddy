/**
 * Tests for the unified PrintModal component.
 *
 * The PrintModal supports two modes:
 * - 'create': Create a print queue item
 * - 'edit-queue-item': Edit existing queue item (single printer)
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type React from 'react';
import { screen, waitFor, fireEvent, within, render as rtlRender } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter } from 'react-router-dom';
import { render } from '../utils';
import { PrintModal } from '../../components/PrintModal';
import { AuthProvider } from '../../contexts/AuthContext';
import { ThemeProvider } from '../../contexts/ThemeContext';
import { ToastProvider } from '../../contexts/ToastContext';
import { http, HttpResponse } from 'msw';
import { setAuthToken } from '../../api/client';
import { server } from '../mocks/server';
import { setColorCatalog, __resetColorCatalogForTests } from '../../utils/colors';
import type { PrintQueueItem } from '../../api/client';

const mockPrinters = [
  { id: 1, name: 'X1 Carbon', model: 'X1C', ip_address: '192.168.1.100', enabled: true, is_active: true },
  { id: 2, name: 'P1S', model: 'P1S', ip_address: '192.168.1.101', enabled: true, is_active: true },
  { id: 3, name: 'A1 Mini', model: 'A1M', ip_address: '192.168.1.102', enabled: true, is_active: true },
];

const createMockQueueItem = (overrides: Partial<PrintQueueItem> = {}): PrintQueueItem => ({
  id: 1,
  printer_id: 1,
  archive_id: 1,
  position: 1,
  scheduled_time: null,
  require_previous_success: false,
  auto_off_after: false,
  gcode_injection: false,
  manual_start: false,
  ams_mapping: null,
  plate_id: null,
  bed_levelling: 'on',
  flow_cali: 'off',
  vibration_cali: true,
  layer_inspect: false,
  timelapse: false,
  use_ams: true,
  status: 'pending',
  started_at: null,
  completed_at: null,
  error_message: null,
  created_at: '2024-01-01T00:00:00Z',
  archive_name: 'Test Print',
  archive_thumbnail: null,
  printer_name: 'Test Printer',
  print_time_seconds: 3600,
  batch_id: null,
  batch_name: null,
  ...overrides,
});

/**
 * Choose a row in a SlotPicker (#3159).
 *
 * The slot and override controls were native `<select>`s until a swatch had to
 * go next to each choice, which an `<option>` cannot render. They are listboxes
 * now, so a test picks by opening the control and clicking a row instead of
 * calling `selectOptions` with a value. `triggerName` matches the control's
 * aria-label ("Printer slot for …" / "Filament override for …"), which is a
 * steadier handle than the old "find the select that has an option with this
 * value".
 */
async function pickFromSlotPicker(
  user: ReturnType<typeof userEvent.setup>,
  triggerName: RegExp,
  rowText: RegExp,
): Promise<void> {
  const trigger = await waitFor(() => {
    const found = screen.getAllByRole('combobox', { name: triggerName });
    if (found.length === 0) throw new Error(`no picker matching ${triggerName}`);
    return found[0];
  });
  await user.click(trigger);
  const listbox = await screen.findByRole('listbox');
  await user.click(within(listbox).getByText(rowText));
}

describe('PrintModal', () => {
  const mockOnClose = vi.fn();
  const mockOnSuccess = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => {
        return HttpResponse.json(mockPrinters);
      }),
      http.get('/api/v1/archives/:id/plates', () => {
        return HttpResponse.json({ is_multi_plate: false, plates: [] });
      }),
      http.get('/api/v1/archives/:id/filament-requirements', () => {
        return HttpResponse.json({ filaments: [] });
      }),
      http.get('/api/v1/printers/:id/status', () => {
        return HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] });
      }),
      http.post('/api/v1/queue/', () => {
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
      http.patch('/api/v1/queue/:id', () => {
        return HttpResponse.json({ id: 1, status: 'pending' });
      })
    );
  });

  describe('create mode', () => {
    it('renders the modal title', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.getByRole('heading', { name: 'Print' })).toBeInTheDocument();
    });

    it('shows archive name', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.getByText('Benchy')).toBeInTheDocument();
    });

    it('shows printer selection with checkboxes for multi-select', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.getByText('P1S')).toBeInTheDocument();
      });
    });

    it('has print button', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Get the submit button specifically (not printer selection buttons)
      const submitButton = screen.getByRole('button', { name: /^print$/i });
      expect(submitButton).toBeInTheDocument();
    });

    it('explains and blocks printing when billing has no printable cost center', async () => {
      server.use(
        http.get('/api/v1/settings/', () => HttpResponse.json({
          billing_enabled: true,
          default_filament_cost: 25,
          currency: 'USD',
        })),
        http.get('/api/v1/finance/cost-centers/mine', () => HttpResponse.json([])),
      );

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'No active cost center is available for printing. Ask an administrator to grant you print access.',
      );
      expect(screen.getByRole('button', { name: /^print$/i })).toBeDisabled();
    });

    it('has cancel button', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.getByRole('button', { name: /cancel/i })).toBeInTheDocument();
    });

    it('calls onClose when cancel is clicked', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await user.click(screen.getByRole('button', { name: /cancel/i }));

      expect(mockOnClose).toHaveBeenCalled();
    });

    it('print button is disabled until printer is selected', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Get the submit button specifically (not printer selection buttons)
      const printButton = screen.getByRole('button', { name: /^print$/i });
      expect(printButton).toBeDisabled();
    });

    it('shows no printers message when none active', async () => {
      server.use(
        http.get('/api/v1/printers/', () => {
          return HttpResponse.json([]);
        })
      );

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('No active printers available')).toBeInTheDocument();
      });
    });

    it('shows print options toggle', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Print Options')).toBeInTheDocument();
      });
    });
  });

  describe('create mode', () => {
    it('renders the modal title', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('heading', { name: 'Print' })).toBeInTheDocument();
    });

    it('shows archive name', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByText('Test Print')).toBeInTheDocument();
    });

    it('shows add button', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
    });

    it('shows cancel button', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /cancel/i })).toBeInTheDocument();
    });

    it('shows Queue option', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /queue/i })).toBeInTheDocument();
    });

    it('shows power off option', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByText(/power off/i)).toBeInTheDocument();
    });

    it('shows schedule options', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /asap/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /queue/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /schedule/i })).toBeInTheDocument();
    });

    it('orders schedule options by time', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      const options = screen.getAllByRole('button', { name: /^(asap|queue|schedule)$/i });
      expect(options.map(button => button.textContent?.trim())).toEqual(['ASAP', 'Queue', 'Schedule']);
    });

    it('calls onClose when cancel is clicked', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await user.click(screen.getByRole('button', { name: /cancel/i }));

      expect(mockOnClose).toHaveBeenCalled();
    });
  });

  // Without queue:start_unreviewed every job waits for staff to start it (#1620)
  describe('when the user needs review', () => {
    beforeEach(() => {
      setAuthToken('test-token', 'session');
      server.use(
        http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({
            id: 7,
            username: 'student',
            is_admin: false,
            permissions: ['printers:read', 'queue:create', 'queue:update_own'],
          }),
        ),
      );
    });

    afterEach(() => {
      setAuthToken(null);
    });

    it('says the job waits and still asks for that when saving as ASAP', async () => {
      let body: Record<string, unknown> | null = null;
      server.use(
        http.patch('/api/v1/queue/:id', async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        }),
      );
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={createMockQueueItem({ manual_start: true, created_by_id: 7 })}
          onClose={mockOnClose}
        />
      );

      expect(
        await screen.findByText('Your print waits for review: it starts once someone who manages the queue starts it.'),
      ).toBeInTheDocument();
      expect(screen.queryByText('Require manual start')).not.toBeInTheDocument();

      await user.click(screen.getByText('ASAP'));
      await user.click(screen.getByRole('button', { name: /save/i }));

      // Sending false would clear the wait, which the server refuses for them
      await waitFor(() => expect(body).not.toBeNull());
      expect(body!.manual_start).toBe(true);
    });
  });

  // A student's scheduled job waits too (#1620); staff editing it must not start it
  it('keeps a scheduled job waiting when it is edited', async () => {
    let body: Record<string, unknown> | null = null;
    server.use(
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Test Print"
        queueItem={createMockQueueItem({
          manual_start: true,
          // Tomorrow: over six months ahead reads as the "no date" placeholder
          scheduled_time: new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString(),
        })}
        onClose={mockOnClose}
      />
    );

    // Save waits for the printer's live status (#2589)
    const save = screen.getByRole('button', { name: /save/i });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);

    await waitFor(() => expect(body).not.toBeNull());
    expect(body!.manual_start).toBe(true);
  });

  describe('edit-queue-item mode', () => {
    it('renders the modal title', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByText('Edit Queue Item')).toBeInTheDocument();
    });

    it('shows save button', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /save/i })).toBeInTheDocument();
    });

    it('shows cancel button', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /cancel/i })).toBeInTheDocument();
    });

    it('shows print options toggle', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByText('Print Options')).toBeInTheDocument();
    });

    it('shows Queue option', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByRole('button', { name: /queue/i })).toBeInTheDocument();
    });

    it('shows power off option', () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      expect(screen.getByText(/power off/i)).toBeInTheDocument();
    });

    it('calls onClose when cancel button is clicked', async () => {
      const user = userEvent.setup();
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      const cancelButton = screen.getByRole('button', { name: /cancel/i });
      await user.click(cancelButton);

      expect(mockOnClose).toHaveBeenCalled();
    });

    it('shows printer selector for single selection', async () => {
      const item = createMockQueueItem();

      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={item}
          onClose={mockOnClose}
        />
      );

      // PrinterSelector shows printer names directly
      await waitFor(() => {
        expect(screen.getByText('P1S')).toBeInTheDocument();
      });
    });
  });

  describe('multi-printer selection', () => {
    it('shows select all button when multiple printers available', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });
    });

    it('shows selected count when multiple printers selected', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText(/3 printers selected/)).toBeInTheDocument();
      });
    });

    it('updates button text when multiple printers selected', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });
    });
  });

  describe('busy printer handling (#622)', () => {
    beforeEach(() => {
      // Set up per-printer statuses: printer 1 RUNNING, printer 2 IDLE, printer 3 FINISH
      server.use(
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          const id = Number(params.id);
          if (id === 1) {
            return HttpResponse.json({
              connected: true, state: 'RUNNING', stg_cur_name: null,
              ams: [], vt_tray: [], nozzles: [],
            });
          }
          if (id === 2) {
            return HttpResponse.json({
              connected: true, state: 'IDLE', stg_cur_name: null,
              ams: [], vt_tray: [], nozzles: [],
            });
          }
          // printer 3
          return HttpResponse.json({
            connected: true, state: 'FINISH', stg_cur_name: null,
            ams: [], vt_tray: [], nozzles: [],
          });
        })
      );
    });

    it('shows state badges on printers in create mode', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Printing')).toBeInTheDocument();
        expect(screen.getByText('Idle')).toBeInTheDocument();
        expect(screen.getByText('Finished')).toBeInTheDocument();
      });
    });

    it('allows selecting a busy printer in create mode', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Printing')).toBeInTheDocument();
      });

      const busyButton = screen.getByText('X1 Carbon').closest('button');
      expect(busyButton).not.toBeDisabled();
      await user.click(busyButton!);

      await waitFor(() => {
        expect(screen.getByText('1 printer selected')).toBeInTheDocument();
      });
    });

    it('select all includes busy printers in create mode', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
        expect(screen.getByText('Printing')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText(/3 printers selected/)).toBeInTheDocument();
      });
    });

    it('allows selecting busy printers in create mode', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Printing')).toBeInTheDocument();
      });

      // The busy printer button should NOT be disabled in queue mode
      const busyButton = screen.getByText('X1 Carbon').closest('button');
      expect(busyButton).not.toBeDisabled();

      await user.click(busyButton!);

      await waitFor(() => {
        expect(screen.getByText('1 printer selected')).toBeInTheDocument();
      });
    });

    it('shows Offline badge for disconnected printers', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({
            connected: false, state: null, stg_cur_name: null,
            ams: [], vt_tray: [], nozzles: [],
          });
        })
      );

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        const offlineBadges = screen.getAllByText('Offline');
        expect(offlineBadges.length).toBeGreaterThanOrEqual(1);
      });
    });

    it('shows calibration stage name when printer is calibrating', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({
            connected: true, state: 'RUNNING', stg_cur_name: 'Auto bed leveling',
            ams: [], vt_tray: [], nozzles: [],
          });
        })
      );

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        const badges = screen.getAllByText('Auto bed leveling');
        expect(badges.length).toBeGreaterThanOrEqual(1);
      });
    });
  });

  describe('stagger start', () => {
    it('does not show stagger option with single printer in queue mode', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Select single printer
      await user.click(screen.getByText('X1 Carbon'));

      expect(screen.queryByText('Stagger printer starts')).not.toBeInTheDocument();
    });

    it('shows stagger option when multiple printers selected in queue mode', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText('Stagger printer starts')).toBeInTheDocument();
      });
    });

    it('shows stagger option in create mode with multiple printers', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText(/2 printers selected|3 printers selected/)).toBeInTheDocument();
      });

      expect(screen.getByText('Stagger printer starts')).toBeInTheDocument();
    });

    it('shows stagger preview in create mode when enabled', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText('Stagger printer starts')).toBeInTheDocument();
      });

      await user.click(screen.getByLabelText('Stagger printer starts'));

      await waitFor(() => {
        // Default: 3 printers, group size 2 = 2 groups — preview text shown
        expect(screen.getByText(/3 printers.*2 groups/)).toBeInTheDocument();
      });
    });

    it('does not show stagger option in create mode with single printer', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Select only one printer
      await user.click(screen.getByText('X1 Carbon'));

      expect(screen.queryByText('Stagger printer starts')).not.toBeInTheDocument();
    });

    it('shows stagger inputs when stagger checkbox is enabled', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText('Stagger printer starts')).toBeInTheDocument();
      });

      await user.click(screen.getByLabelText('Stagger printer starts'));

      await waitFor(() => {
        expect(screen.getByText('Group size')).toBeInTheDocument();
        expect(screen.getByText('Interval (min)')).toBeInTheDocument();
      });
    });

    it('shows stagger preview with printer count', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Test Print"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select all')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select all'));

      await waitFor(() => {
        expect(screen.getByText('Stagger printer starts')).toBeInTheDocument();
      });

      await user.click(screen.getByLabelText('Stagger printer starts'));

      await waitFor(() => {
        // Default: 3 printers, group size 2 = 2 groups — preview text includes printer count
        expect(screen.getByText(/3 printers.*2 groups/)).toBeInTheDocument();
      });
    });
  });

  describe('multi-plate selection', () => {
    const multiPlateResponse = {
      is_multi_plate: true,
      plates: [
        { index: 1, name: 'Plate 1', has_thumbnail: false, thumbnail_url: null, objects: ['Part A'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
        { index: 2, name: 'Plate 2', has_thumbnail: false, thumbnail_url: null, objects: ['Part B'], filaments: [{ type: 'PLA', color: '#00FF00' }], print_time_seconds: 2400, filament_used_grams: 60 },
        { index: 3, name: 'Plate 3', has_thumbnail: false, thumbnail_url: null, objects: ['Part C'], filaments: [{ type: 'PETG', color: '#0000FF' }], print_time_seconds: 3000, filament_used_grams: 70 },
      ],
    };

    beforeEach(() => {
      server.use(
        http.get('/api/v1/archives/:id/plates', () => {
          return HttpResponse.json(multiPlateResponse);
        }),
      );
    });

    it('shows "Select All" button only in create mode', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
      });
    });

    it('shows "Select All" button in create mode', async () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Plate 1')).toBeInTheDocument();
      });
      expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
    });

    it('selects all plates when "Select All" is clicked', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          onClose={mockOnClose}
        />
      );

      await waitFor(() => {
        expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
      });

      await user.click(screen.getByText('Select All 3 Plates'));

      // All plates should be highlighted (green border)
      await waitFor(() => {
        const plateButtons = document.querySelectorAll('button[type="button"].border-bambu-green');
        // 3 plate buttons + the "Deselect All" toggle button = 4 green-bordered buttons
        expect(plateButtons.length).toBeGreaterThanOrEqual(3);
      });
    });

    it('allows selecting a subset of plates to queue', async () => {
      const queueRequests: unknown[] = [];
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          const body = await request.json();
          queueRequests.push(body);
          return HttpResponse.json({ id: queueRequests.length, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Wait for plates and select a printer
      await waitFor(() => {
        expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Select printer
      await user.click(screen.getByText('X1 Carbon'));

      // Plate 1 is auto-selected. Click Plate 3 to add it (multi-select in create mode)
      await user.click(screen.getByText('Plate 3'));

      // Submit — should queue plates 1 and 3
      const submitButton = document.querySelector('button[type="submit"]') as HTMLElement;
      await user.click(submitButton);

      await waitFor(() => {
        expect(queueRequests.length).toBe(2);
      });

      expect((queueRequests[0] as { plate_id: number }).plate_id).toBe(1);
      expect((queueRequests[1] as { plate_id: number }).plate_id).toBe(3);
    });

    // #3395: a reprint opens on the plate the archive printed, not plate 1.
    async function submitAndCollect(preselectPlateId: number | null) {
      const queueRequests: { plate_id: number }[] = [];
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          queueRequests.push((await request.json()) as { plate_id: number });
          return HttpResponse.json({ id: queueRequests.length, status: 'pending' });
        }),
      );
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          preselectPlateId={preselectPlateId}
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );
      await waitFor(() => {
        expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
      });
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
      await waitFor(() => {
        expect(queueRequests.length).toBe(1);
      });
      return queueRequests.map((r) => r.plate_id);
    }

    it('queues the pre-selected plate only', async () => {
      expect(await submitAndCollect(3)).toEqual([3]);
      expect(screen.getByTestId('selected-plates-summary')).toHaveTextContent('Plate 3');
    });

    it('falls back to the first plate when the file no longer has the pre-selected one', async () => {
      expect(await submitAndCollect(9)).toEqual([1]);
    });

    it('names the selected plates beside the buttons, with their names', async () => {
      server.use(
        http.get('/api/v1/archives/:id/plates', () =>
          HttpResponse.json({
            ...multiPlateResponse,
            plates: multiPlateResponse.plates.map((p) => (p.index === 2 ? { ...p, name: 'Lid' } : p)),
          }),
        ),
      );
      const user = userEvent.setup();
      render(
        <PrintModal mode="create" archiveId={1} archiveName="MultiPlate.3mf" preselectPlateId={2} onClose={mockOnClose} />
      );
      await waitFor(() => {
        expect(screen.getByTestId('selected-plates-summary')).toHaveTextContent('Plate 2 – Lid');
      });
      await user.click(screen.getByText('Plate 3'));
      expect(screen.getByTestId('selected-plates-summary')).toHaveTextContent('Plate 2 – Lid, Plate 3');
    });

    it('scrolls the pre-selected plate into view', async () => {
      const scrolled: string[] = [];
      const original = Element.prototype.scrollIntoView;
      Element.prototype.scrollIntoView = function (this: Element) {
        scrolled.push(this.textContent ?? '');
      };
      try {
        render(
          <PrintModal mode="create" archiveId={1} archiveName="MultiPlate.3mf" preselectPlateId={3} onClose={mockOnClose} />
        );
        await waitFor(() => {
          expect(scrolled.length).toBe(1);
        });
        expect(scrolled[0]).toContain('Part C');
        // Once: picking another plate doesn't move the list again.
        await userEvent.setup().click(screen.getByText('Plate 1'));
        expect(scrolled.length).toBe(1);
      } finally {
        Element.prototype.scrollIntoView = original;
      }
    });

    it('creates one queue item per plate when submitting with select-all', async () => {
      const queueRequests: unknown[] = [];
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          const body = await request.json();
          queueRequests.push(body);
          return HttpResponse.json({ id: queueRequests.length, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="MultiPlate.3mf"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Wait for plates and select a printer
      await waitFor(() => {
        expect(screen.getByText('Select All 3 Plates')).toBeInTheDocument();
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Select printer
      await user.click(screen.getByText('X1 Carbon'));

      // Click select all
      await user.click(screen.getByText('Select All 3 Plates'));

      // Find the submit button (type="submit") — distinct from the toggle button (type="button")
      const submitButton = document.querySelector('button[type="submit"]') as HTMLElement;
      await user.click(submitButton);

      await waitFor(() => {
        expect(queueRequests.length).toBe(3);
      });

      // Verify each request has the correct plate_id
      expect((queueRequests[0] as { plate_id: number }).plate_id).toBe(1);
      expect((queueRequests[1] as { plate_id: number }).plate_id).toBe(2);
      expect((queueRequests[2] as { plate_id: number }).plate_id).toBe(3);
    });
  });

  describe('batch quantity', () => {
    it('shows quantity input in create mode', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.getByLabelText('Quantity')).toBeInTheDocument();
    });

    it('shows quantity input in create mode', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.getByLabelText('Quantity')).toBeInTheDocument();
    });

    it('does not show quantity input in edit-queue-item mode', () => {
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Benchy"
          queueItem={createMockQueueItem()}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      expect(screen.queryByLabelText('Quantity')).not.toBeInTheDocument();
    });

    it('defaults quantity to 1', () => {
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      const input = screen.getByLabelText('Quantity') as HTMLInputElement;
      expect(input.value).toBe('1');
    });

    it('quantity input has default value of 1 and accepts changes', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      const input = screen.getByLabelText('Quantity') as HTMLInputElement;
      expect(input.value).toBe('1');

      await user.tripleClick(input);
      await user.keyboard('5');
      expect(input.value).toBe('5');
    });

    it('quantity can be erased and retyped instead of snapping back to 1 (#3182)', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      const input = screen.getByLabelText('Quantity') as HTMLInputElement;
      await user.click(input);
      await user.keyboard('{Backspace}');
      expect(input.value).toBe('');

      await user.keyboard('6');
      expect(input.value).toBe('6');
      expect(screen.getByText('Creates 6 queue items')).toBeInTheDocument();
    });

    it('an emptied quantity settles back to 1 when the field is left', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      const input = screen.getByLabelText('Quantity') as HTMLInputElement;
      await user.click(input);
      await user.keyboard('{Backspace}');
      await user.tab();
      expect(input.value).toBe('1');
    });
  });

  describe('reprint G-code injection dispatch (#422 / auto-eject)', () => {
    // Guards the fix: when "Inject auto-print G-code" is ticked on a create with
    // quantity > 1, ALL copies must go through the queue so every one is injected by
    // the scheduler. The first copy must NOT be dispatched immediately via the direct
    // create path — that path bypasses injection and would leave the first copy stuck
    // on the plate for auto-eject setups.
    const withSnippets = () =>
      http.get('/api/v1/settings/', () =>
        HttpResponse.json({ gcode_snippets: { X1C: { start_gcode: '', end_gcode: 'M400' } } }),
      );

    it('injection ON queues all copies and dispatches none immediately', async () => {
      const queueCalls: Record<string, unknown>[] = [];
      server.use(
        withSnippets(),
        http.post('/api/v1/queue/', async ({ request }) => {
          queueCalls.push((await request.json()) as Record<string, unknown>);
          return HttpResponse.json({ id: queueCalls.length, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Quantity > 1 so the injection checkbox is offered
      const qty = (await screen.findByLabelText('Quantity')) as HTMLInputElement;
      await user.tripleClick(qty);
      await user.keyboard('3');
      expect(qty.value).toBe('3');

      // Checkbox only renders once snippets are loaded AND quantity > 1
      await user.click(await screen.findByLabelText(/inject auto-print/i));

      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queueCalls.length).toBe(1));
      // One queue item carrying all copies, and zero immediate reprint dispatches
      expect(queueCalls[0].quantity).toBe(3);
    });

    it('quantity 1 + snippets configured: checkbox toggles cleanly (#1852)', async () => {
      // The previous reset effect in PrintModal/index.tsx silently flipped
      // gcodeInjection back to false whenever effectiveQuantity <= 1 in create
      // mode, so a single print with snippets configured couldn't tick the
      // checkbox — every click visibly un-ticked itself within the next render.
      // The scheduler reads item.gcode_injection per queue item regardless of
      // batch size, so quantity 1 must be allowed too.
      const queueCalls: Record<string, unknown>[] = [];
      server.use(
        withSnippets(),
        http.post('/api/v1/queue/', async ({ request }) => {
          queueCalls.push((await request.json()) as Record<string, unknown>);
          return HttpResponse.json({ id: queueCalls.length, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Quantity stays at default (1) — this is the OP's exact scenario.
      const checkbox = (await screen.findByLabelText(/inject auto-print/i)) as HTMLInputElement;
      expect(checkbox.checked).toBe(false);

      await user.click(checkbox);
      // CRITICAL: after the click the checkbox must stay checked. Under the
      // pre-fix reset effect, the parent state would flip back to false within
      // a render and the displayed `checked` attribute would track it.
      await waitFor(() => expect(checkbox.checked).toBe(true));

      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queueCalls.length).toBe(1));
      // The injection flag actually reaches the API — pre-fix the parent reset
      // would have stripped it before submit.
      expect(queueCalls[0].gcode_injection).toBe(true);
    });

    it('injection OFF queues all copies through the scheduler path', async () => {
      const queueCalls: Record<string, unknown>[] = [];
      server.use(
        withSnippets(),
        http.post('/api/v1/queue/', async ({ request }) => {
          queueCalls.push((await request.json()) as Record<string, unknown>);
          return HttpResponse.json({ id: queueCalls.length, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      const qty = (await screen.findByLabelText('Quantity')) as HTMLInputElement;
      await user.tripleClick(qty);
      await user.keyboard('3');
      expect(qty.value).toBe('3');

      // Leave injection unticked: unified dispatch still queues all copies.
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queueCalls.length).toBe(1));
      expect(queueCalls[0].quantity).toBe(3);
    });
  });

  describe('project_id forwarding', () => {
    beforeEach(() => {
      // Additional handlers needed for library file mode
      server.use(
        http.get('/api/v1/library/files/:id', () => {
          return HttpResponse.json({
            id: 5,
            filename: 'benchy.gcode.3mf',
            print_name: null,
            file_type: '3mf',
            folder_id: null,
            project_id: null,
            file_hash: null,
            file_size_bytes: 1024,
            thumbnail_path: null,
            created_at: '2024-01-01T00:00:00Z',
            updated_at: '2024-01-01T00:00:00Z',
          });
        }),
        http.get('/api/v1/library/files/:id/plates', () => {
          return HttpResponse.json({ is_multi_plate: false, plates: [] });
        }),
        http.get('/api/v1/library/files/:id/filament-requirements', () => {
          return HttpResponse.json({ file_id: 5, filename: 'benchy.gcode.3mf', filaments: [] });
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] });
        }),
      );
    });

    it('includes project_id in queue item when printing a library file with projectId set', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = await request.json() as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          libraryFileId={5}
          archiveName="Benchy"
          projectId={42}
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      // Wait for the modal to load printer and file data
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
        expect(capturedBody?.library_file_id).toBe(5);
        expect(capturedBody?.project_id).toBe(42);
      });
    });

    it('queues archive prints through the scheduler path', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = await request.json() as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          projectId={42}
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
        expect(capturedBody?.archive_id).toBe(1);
        expect(capturedBody?.project_id).toBe(42);
      });
    });

    it('adds ASAP prints to the top of the queue', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = await request.json() as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
        expect(capturedBody?.insert_at_top).toBe(true);
        expect(capturedBody?.insert_position).toBe(1);
        expect(capturedBody?.manual_start).toBe(false);
        expect(capturedBody?.scheduled_time).toBeUndefined();
      });
    });

    it('adds Queue prints to the back unless manual start is required', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = await request.json() as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          archiveId={1}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await user.click(screen.getByRole('button', { name: /^queue$/i }));
      expect(screen.getByLabelText(/require manual start/i)).toBeInTheDocument();
      await user.click(screen.getByLabelText(/require manual start/i));
      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
        expect(capturedBody?.insert_at_top).toBeUndefined();
        expect(capturedBody?.insert_position).toBeUndefined();
        expect(capturedBody?.manual_start).toBe(true);
      });
    });
  });

  describe('cleanup_library_after_dispatch forwarding (#730)', () => {
    // The Printers-page Direct-Print flow passes cleanupLibraryAfterDispatch so the
    // transient LibraryFile created by FileUploadModal is deleted once the archive
    // owns its own copy. File Manager / Project Detail flows leave the prop unset so
    // their deliberately-added library entries survive the print.
    beforeEach(() => {
      server.use(
        http.get('/api/v1/library/files/:id', () => {
          return HttpResponse.json({
            id: 5,
            filename: 'benchy.gcode.3mf',
            file_type: '3mf',
            folder_id: null,
            project_id: null,
            file_hash: null,
            file_size_bytes: 1024,
            thumbnail_path: null,
            created_at: '2024-01-01T00:00:00Z',
            updated_at: '2024-01-01T00:00:00Z',
          });
        }),
        http.get('/api/v1/library/files/:id/plates', () => {
          return HttpResponse.json({ is_multi_plate: false, plates: [] });
        }),
        http.get('/api/v1/library/files/:id/filament-requirements', () => {
          return HttpResponse.json({ file_id: 5, filename: 'benchy.gcode.3mf', filaments: [] });
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] });
        }),
      );
    });

    it('forwards cleanup_library_after_dispatch=true when the Direct-Print prop is set', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          libraryFileId={5}
          archiveName="Benchy"
          cleanupLibraryAfterDispatch
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
        expect(capturedBody?.cleanup_library_after_dispatch).toBe(true);
      });
    });

    it('defaults to omitting cleanup_library_after_dispatch (File Manager / Project flows survive)', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        })
      );
      const user = userEvent.setup();

      render(
        <PrintModal
          mode="create"
          libraryFileId={5}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
        />
      );

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
      });

      await user.click(screen.getByRole('button', { name: /^print$/i }));

      await waitFor(() => {
        expect(capturedBody).not.toBeNull();
      });
      // Either omitted entirely or explicitly undefined — both interpret as "keep file"
      expect(capturedBody?.cleanup_library_after_dispatch).toBeUndefined();
    });
  });

  describe('"Remove from File Manager once it has started printing" (#3880)', () => {
    // Opt-in, off by default, for a single sliced library file; ticking it sends the existing
    // cleanup_library_after_dispatch. Hidden where it would do nothing or isn't the user's call.
    const libraryFile = (overrides: Record<string, unknown> = {}) => ({
      id: 5,
      filename: 'benchy.gcode.3mf',
      // What the slicer actually stores for its output (the backend classifies on content).
      file_type: 'gcode.3mf',
      is_external: false,
      created_by_id: 7,
      folder_id: null,
      project_id: null,
      file_hash: null,
      file_size_bytes: 1024,
      thumbnail_path: null,
      created_at: '2024-01-01T00:00:00Z',
      updated_at: '2024-01-01T00:00:00Z',
      ...overrides,
    });
    const useFile = (overrides: Record<string, unknown> = {}) =>
      server.use(
        http.get('/api/v1/library/files/:id', () => HttpResponse.json(libraryFile(overrides))),
        http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
        http.get('/api/v1/library/files/:id/filament-requirements', () =>
          HttpResponse.json({ file_id: 5, filename: 'benchy.gcode.3mf', filaments: [] }),
        ),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
        ),
      );
    const renderModal = (props: Record<string, unknown> = {}) =>
      render(
        <PrintModal
          mode="create"
          libraryFileId={5}
          archiveName="Benchy"
          initialSelectedPrinterIds={[1]}
          onClose={mockOnClose}
          onSuccess={mockOnSuccess}
          {...props}
        />,
      );
    const capture = () => {
      const box: { body: Record<string, unknown> | null } = { body: null };
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          box.body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        }),
      );
      return box;
    };

    it('is offered for a sliced library file, unticked, and the field stays omitted', async () => {
      useFile();
      const sent = capture();
      const user = userEvent.setup();
      renderModal();

      const box = await screen.findByTestId('remove-after-start');
      expect(box).not.toBeChecked();
      await user.click(screen.getByRole('button', { name: /^print$/i }));
      await waitFor(() => expect(sent.body).not.toBeNull());
      expect(sent.body?.cleanup_library_after_dispatch).toBeUndefined();
    });

    it('sends cleanup_library_after_dispatch=true when ticked', async () => {
      useFile();
      const sent = capture();
      const user = userEvent.setup();
      renderModal();

      await user.click(await screen.findByTestId('remove-after-start'));
      await user.click(screen.getByRole('button', { name: /^print$/i }));
      await waitFor(() => expect(sent.body).not.toBeNull());
      expect(sent.body?.cleanup_library_after_dispatch).toBe(true);
    });

    it('is not offered for a file on external storage (the scheduler never deletes those)', async () => {
      useFile({ is_external: true });
      renderModal();
      await waitFor(() => expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument());
      expect(screen.queryByTestId('remove-after-start')).toBeNull();
    });

    it('is offered for a sliced plate whose name does not say so (#2993)', async () => {
      useFile({ filename: 'Plate export.3mf', file_type: 'gcode.3mf' });
      renderModal();
      expect(await screen.findByTestId('remove-after-start')).toBeInTheDocument();
    });

    it('is not offered for an unsliced project file', async () => {
      useFile({ filename: 'benchy.3mf', file_type: '3mf' });
      renderModal();
      await waitFor(() => expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument());
      expect(screen.queryByTestId('remove-after-start')).toBeNull();
    });

    it('is not offered in the Direct-Print flow, which already cleans up', async () => {
      useFile();
      renderModal({ cleanupLibraryAfterDispatch: true });
      await waitFor(() => expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument());
      expect(screen.queryByTestId('remove-after-start')).toBeNull();
    });

    it('is not offered for several files (alternatives / separate jobs)', async () => {
      useFile();
      renderModal({
        variantFiles: [
          { id: 5, filename: 'benchy.gcode.3mf', sliced_for_model: 'X1C' },
          { id: 6, filename: 'benchy H2D.gcode.3mf', sliced_for_model: 'H2D' },
        ],
      });
      await waitFor(() => expect(screen.queryByText(/Loading/i)).toBeNull());
      expect(screen.queryByTestId('remove-after-start')).toBeNull();
    });

    describe('for a user who may not delete the file', () => {
      // Queueing a library file takes queue:create plus read access; deleting it takes library:delete_*.
      // The box must not become a way around the File Manager's Delete.
      beforeEach(() => {
        setAuthToken('test-token', 'session');
        server.use(
          http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
          http.get('*/api/v1/auth/me', () =>
            HttpResponse.json({
              id: 9,
              username: 'operator',
              is_admin: false,
              permissions: ['printers:read', 'queue:create', 'queue:start_unreviewed', 'library:read_all', 'library:delete_own'],
            }),
          ),
        );
      });
      afterEach(() => setAuthToken(null));

      it("is not offered on someone else's file", async () => {
        useFile({ created_by_id: 7 });
        renderModal();
        await waitFor(() => expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument());
        expect(screen.queryByTestId('remove-after-start')).toBeNull();
      });

      it('is offered on their own file', async () => {
        useFile({ created_by_id: 9 });
        renderModal();
        expect(await screen.findByTestId('remove-after-start')).toBeInTheDocument();
      });
    });

    it('is not offered when printing an archive', async () => {
      renderModal({ libraryFileId: undefined, archiveId: 1 });
      await waitFor(() => expect(screen.getByRole('button', { name: /^print$/i })).toBeInTheDocument());
      expect(screen.queryByTestId('remove-after-start')).toBeNull();
    });
  });

  describe('ask-for-outcome pill (#1898 follow-up)', () => {
    // The pill outside the collapsed Print Options panel and the row inside it
    // edit the same printOptions.confirm_outcome, so flipping either must be
    // reflected by the other and land in the submitted payload.
    // Both carry the label "Ask for Outcome"; the pill is the only button with
    // that name, the panel row is found through its description text.
    const pill = () => screen.getByRole('button', { name: 'Ask for Outcome' });
    const panelRowDesc = 'Ask whether the print came out well after it completes';
    const panelRow = () => screen.getByText(panelRowDesc).closest('div')!.parentElement!;

    it('starts off and toggles on a click', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal mode="create" archiveId={1} archiveName="Benchy" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />
      );

      expect(pill()).toHaveAttribute('aria-pressed', 'false');
      await user.click(pill());
      expect(pill()).toHaveAttribute('aria-pressed', 'true');
    });

    it('shares its state with the row inside Print Options', async () => {
      const user = userEvent.setup();
      render(
        <PrintModal mode="create" archiveId={1} archiveName="Benchy" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />
      );

      await user.click(pill());
      // The panel opens expanded when a printer is preselected; expand otherwise.
      if (!screen.queryByText(panelRowDesc)) await user.click(screen.getByText('Print Options'));
      const row = panelRow();
      expect(within(row).getByRole('button', { name: 'On' })).toHaveClass('bg-bambu-green');

      await user.click(within(row).getByRole('button', { name: 'Off' }));
      expect(pill()).toHaveAttribute('aria-pressed', 'false');
    });

    it('submits confirm_outcome=true with the queue item when turned on', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          capturedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal mode="create" archiveId={1} archiveName="Benchy" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />
      );

      await user.click(pill());
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(capturedBody).not.toBeNull());
      expect(capturedBody!.confirm_outcome).toBe(true);
    });

    it('reflects the queue item value in edit mode and saves the change', async () => {
      let capturedBody: Record<string, unknown> | null = null;
      server.use(
        http.patch('/api/v1/queue/:id', async ({ request }) => {
          capturedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ id: 1, status: 'pending' });
        }),
      );

      const user = userEvent.setup();
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Test Print"
          queueItem={createMockQueueItem({ confirm_outcome: true })}
          onClose={mockOnClose}
        />
      );

      expect(pill()).toHaveAttribute('aria-pressed', 'true');
      await user.click(pill());
      await user.click(screen.getByRole('button', { name: /save/i }));

      await waitFor(() => expect(capturedBody).not.toBeNull());
      expect(capturedBody!.confirm_outcome).toBe(false);
    });
  });
});


describe('PrintModal — per-plate filament mapping (#2551 follow-up)', () => {
  const mockOnClose = vi.fn();

  // These tests deliberately do NOT use the shared `render` from '../utils': its
  // QueryClient sets `gcTime: 0`, which evicts a query the instant it loses its
  // observer. The whole-file filament requirements are fetched on open and then
  // orphaned when a plate is auto-selected, so under gcTime:0 they vanish and the
  // modal simply sends no mapping — the bug cannot reproduce. A real browser keeps
  // that entry for 5 minutes and hands the union straight back when the user picks
  // a second plate, which is what got mapped onto every plate. Same providers,
  // production cache behaviour.
  const render = (ui: React.ReactElement) => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    return rtlRender(
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>{ui}</ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>,
    );
  };

  // Two plates, each printing one red object, but on different slots of the same
  // file. The printer has exactly one red spool (tray 0) and one black (tray 1).
  // Matching the union of both plates makes slot 1 claim the red tray and drops
  // slot 2 onto the black one — so plate 2 would print in the wrong colour.
  const PLATES = {
    is_multi_plate: true,
    plates: [
      { index: 1, name: 'Plate 1', has_thumbnail: false, thumbnail_url: null, objects: ['A'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
      { index: 2, name: 'Plate 2', has_thumbnail: false, thumbnail_url: null, objects: ['B'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
    ],
  };

  const SLOT_1_RED = { slot_id: 1, type: 'PLA', color: '#FF0000', tray_info_idx: '', used_grams: 50 };
  const SLOT_2_RED = { slot_id: 2, type: 'PLA', color: '#FF0000', tray_info_idx: '', used_grams: 50 };

  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json(PLATES)),
      // The endpoint is plate-aware: no plate_id yields the whole-file union.
      http.get('/api/v1/archives/:id/filament-requirements', ({ request }) => {
        const plateId = new URL(request.url).searchParams.get('plate_id');
        if (plateId === '1') return HttpResponse.json({ filaments: [SLOT_1_RED] });
        if (plateId === '2') return HttpResponse.json({ filaments: [SLOT_2_RED] });
        return HttpResponse.json({ filaments: [SLOT_1_RED, SLOT_2_RED] });
      }),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [{ id: 0, tray: [
            { id: 0, tray_type: 'PLA', tray_color: 'FF0000' },
            { id: 1, tray_type: 'PLA', tray_color: '000000' },
          ] }],
          vt_tray: [],
        }),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.post('/api/v1/queue/', () => HttpResponse.json({ id: 1, status: 'pending' })),
    );
  });

  const selectBothPlates = async (user: ReturnType<typeof userEvent.setup>) => {
    await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());
    await user.click(screen.getByText('X1 Carbon'));
    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2')); // Plate 1 is auto-selected
  };

  it('shows one mapping panel per selected plate, named after the plate', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);

    await waitFor(() => {
      expect(screen.getByText(/Filament Mapping — Plate 1/)).toBeInTheDocument();
      expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument();
    });
  });

  it('sends each plate the mapping for its own slots, not the whole-file union', async () => {
    const queued: { plate_id: number; ams_mapping: number[] | null }[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as { plate_id: number; ams_mapping: number[] | null });
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument());

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(2));

    const plate1 = queued.find((q) => q.plate_id === 1);
    const plate2 = queued.find((q) => q.plate_id === 2);
    // Plate 1 prints slot 1 from the red tray.
    expect(plate1?.ams_mapping).toEqual([0]);
    // Plate 2 prints slot 2 from the SAME red tray — slot 1 is not its business.
    // The union mapping would have been [0, 1], sending this plate to the black tray.
    expect(plate2?.ams_mapping).toEqual([-1, 0]);
  });

  it('sends no mapping when several plates fan out across several printers', async () => {
    // A tray id is meaningless on a different printer, so the first printer's
    // mapping must not be handed to the second. The scheduler maps each plate
    // against the printer it actually dispatches to.
    const queued: { printer_id: number; ams_mapping?: number[] | null }[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as { printer_id: number; ams_mapping?: number[] | null });
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());
    await user.click(screen.getByText('X1 Carbon'));
    await user.click(screen.getByText('P1S'));
    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2'));

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(4)); // 2 plates x 2 printers
    queued.forEach((q) => expect(q.ams_mapping ?? null).toBeNull());
  });

  it('sends no mapping for a model-assigned multi-plate job, leaving it to the scheduler', async () => {
    const queued: { ams_mapping?: number[] | null }[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as { ams_mapping?: number[] | null });
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    // "Any model" mode: no printer is chosen, so there is no AMS to map onto and
    // the scheduler computes the mapping per plate once it picks one.
    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2'));
    await user.click(await screen.findByRole('button', { name: /any model/i }));
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());
    await user.selectOptions(screen.getByRole('combobox'), 'X1C');

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(2));
    queued.forEach((q) => expect(q.ams_mapping ?? null).toBeNull());
  });

  it('drops a plate\'s manual tray overrides when the printer changes', async () => {
    // A manual override holds a global tray id, which names a different spool on a
    // different printer. Carrying plate 1's "slot 1 -> tray 1" from the X1C over to
    // the P1S would dispatch a tray the user never picked.
    const queued: { plate_id: number; ams_mapping: number[] | null }[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as { plate_id: number; ams_mapping: number[] | null });
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 1/)).toBeInTheDocument());

    // Force plate 1's slot 1 onto the black tray (1) instead of the auto-matched red (0).
    // A2 is AMS 0 / tray 1, i.e. global tray id 1 — the value the old
    // `selectOptions(..., '1')` picked.
    await user.click(screen.getByText(/Filament Mapping — Plate 1/));
    await pickFromSlotPicker(user, /printer slot for/i, /^A2:/);

    // Now move the job to the other printer.
    await user.click(screen.getByText('X1 Carbon')); // deselect
    await user.click(screen.getByText('P1S'));

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
    await waitFor(() => expect(queued.length).toBe(2));

    // Plate 1 auto-matches red (tray 0) on the new printer. Tray 1 is the stale pick.
    const plate1 = queued.find((q) => q.plate_id === 1);
    expect(plate1?.ams_mapping).toEqual([0]);
  });

  it('sets Print Anyway only on the printers whose filament warning it answered', async () => {
    // X1 Carbon is short on the mapped spool, P1S is not. Answering the warning
    // for X1 Carbon must not wave P1S's job through the scheduler's own check.
    const queued: { printer_id: number; skip_filament_check?: boolean }[] = [];
    server.use(
      http.get('/api/v1/printers/:id/inventory-remain', ({ params }) => {
        const grams = params.id === '1' ? 10 : 1000;
        return HttpResponse.json({
          inventory_remain_g: { '0': grams },
          slot_materials: [
            { ams_id: 0, tray_id: 0, global_tray_id: 0, material_key: 'preset:GFA00|color:FF0000', remaining_g: grams, extruder: 0 },
          ],
        });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as { printer_id: number; skip_filament_check?: boolean });
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);
    await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());
    await user.click(screen.getByText('X1 Carbon'));
    await user.click(screen.getByText('P1S'));

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
    await waitFor(() => expect(screen.getByText(/Not enough filament/i)).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: /print anyway/i }));

    await waitFor(() => expect(queued.length).toBe(2));
    const byPrinter = Object.fromEntries(queued.map((q) => [q.printer_id, q.skip_filament_check]));
    expect(byPrinter).toEqual({ 1: true, 2: undefined });
  });

  it('names an external input by its user-given name in the filament warning (#3874)', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [],
          vt_tray: [{ id: 254, tray_type: 'PLA', tray_color: 'FF0000', tray_info_idx: 'GFA00' }],
        }),
      ),
      http.get('/api/v1/printers/:id/inventory-remain', () =>
        HttpResponse.json({
          inventory_remain_g: { '254': 10 },
          slot_materials: [
            { ams_id: 255, tray_id: 0, global_tray_id: 254, material_key: 'preset:GFA00|color:FF0000', remaining_g: 10, extruder: 0 },
          ],
        }),
      ),
      http.get('/api/v1/printers/:id/external-slots', () =>
        HttpResponse.json({ 254: { name: 'ASR 5th Wheel', link: null } }),
      ),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);
    await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());
    await user.click(screen.getByText('X1 Carbon'));

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
    await waitFor(() => expect(screen.getByText(/Not enough filament/i)).toBeInTheDocument());
    expect(screen.getByText(/X1 Carbon - ASR 5th Wheel: needs/)).toBeInTheDocument();
    expect(screen.queryByText(/- External: needs/)).not.toBeInTheDocument();
  });

  it('sums what the plates draw from one spool before warning about it', async () => {
    // Both plates map to the same red tray. 60 g left covers either plate on its
    // own (40 g), but not both — the check has to add them up, not test them
    // one at a time.
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', ({ request }) => {
        const plateId = new URL(request.url).searchParams.get('plate_id');
        if (plateId === '1') return HttpResponse.json({ filaments: [{ ...SLOT_1_RED, used_grams: 40 }] });
        if (plateId === '2') return HttpResponse.json({ filaments: [{ ...SLOT_2_RED, used_grams: 40 }] });
        return HttpResponse.json({ filaments: [SLOT_1_RED, SLOT_2_RED] });
      }),
      http.get('/api/v1/printers/:id/inventory-remain', () =>
        HttpResponse.json({
          inventory_remain_g: { '0': 60 },
          slot_materials: [
            { ams_id: 0, tray_id: 0, global_tray_id: 0, material_key: 'preset:GFA00|color:FF0000', remaining_g: 60, extruder: 0 },
          ],
        }),
      ),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument());

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    // 80 g needed from a spool with 60 g left → the acknowledgement dialog, not a
    // silent queue.
    await waitFor(() => expect(screen.getByText(/Not enough filament/i)).toBeInTheDocument());
    expect(screen.getByText(/needs 80g, remaining 60g/i)).toBeInTheDocument();
  });

  // Two red trays holding the same material, so AMS Filament Backup can switch
  // between them mid-print. Both tests below map both plates onto tray 0.
  const twoRedTrays = (backupOn: boolean) =>
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({
        connected: true,
        state: 'IDLE',
        ams_filament_backup: backupOn,
        ams: [{ id: 0, tray: [
          { id: 0, tray_type: 'PLA', tray_color: 'FF0000' },
          { id: 1, tray_type: 'PLA', tray_color: 'FF0000' },
        ] }],
        vt_tray: [],
      }),
    );

  const redPool = (trayZeroGrams: number, trayOneGrams: number) =>
    http.get('/api/v1/printers/:id/inventory-remain', () =>
      HttpResponse.json({
        inventory_remain_g: { '0': trayZeroGrams, '1': trayOneGrams },
        slot_materials: [
          { ams_id: 0, tray_id: 0, global_tray_id: 0, material_key: 'preset:GFA00|color:FF0000', remaining_g: trayZeroGrams, extruder: 0 },
          { ams_id: 0, tray_id: 1, global_tray_id: 1, material_key: 'preset:GFA00|color:FF0000', remaining_g: trayOneGrams, extruder: 0 },
        ],
      }),
    );

  const bothPlatesNeedForty = http.get('/api/v1/archives/:id/filament-requirements', ({ request }) => {
    const plateId = new URL(request.url).searchParams.get('plate_id');
    if (plateId === '1') return HttpResponse.json({ filaments: [{ ...SLOT_1_RED, used_grams: 40 }] });
    if (plateId === '2') return HttpResponse.json({ filaments: [{ ...SLOT_2_RED, used_grams: 40 }] });
    return HttpResponse.json({ filaments: [SLOT_1_RED, SLOT_2_RED] });
  });

  it('lets the print through when AMS Filament Backup covers it from a peer spool', async () => {
    // The reported block: two plates draw 80 g from a tray holding 60 g, but the
    // slot next to it holds the same material. The firmware switches between
    // them, and the dispatcher has pooled them since #1762 — the modal used to
    // weigh the mapped slot alone and refused a print the dispatcher would run.
    const queued: unknown[] = [];
    server.use(
      bothPlatesNeedForty,
      twoRedTrays(true),
      redPool(60, 1000),
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push(await request.json());
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument());

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(2));
    expect(screen.queryByText(/Not enough filament/i)).not.toBeInTheDocument();
  });

  it('warns against the pooled total when AMS Filament Backup still cannot cover it', async () => {
    // Backup is on but both spools together are short. The shortfall is real, so
    // it still has to be raised — against the pool, not the one slot, or the
    // numbers contradict the AMS the user is looking at.
    server.use(bothPlatesNeedForty, twoRedTrays(true), redPool(60, 10));

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument());

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(screen.getByText(/Not enough filament/i)).toBeInTheDocument());
    expect(screen.getByText(/needs 80g, 70g available across matching spools/i)).toBeInTheDocument();
  });

  it('keeps weighing the mapped slot alone when AMS Filament Backup is off', async () => {
    // Same two spools, backup off: the firmware will not switch, so the peer's
    // grams are not available to this print and the warning must still fire.
    server.use(bothPlatesNeedForty, twoRedTrays(false), redPool(60, 1000));

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Mapping — Plate 2/)).toBeInTheDocument());

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(screen.getByText(/Not enough filament/i)).toBeInTheDocument());
    expect(screen.getByText(/needs 80g, remaining 60g/i)).toBeInTheDocument();
  });

  it('holds the Print button until every selected plate has answered', async () => {
    // A plate whose filaments cannot be read has no mapping and no forced colours;
    // queueing it anyway prints it in whatever happens to be loaded.
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', ({ request }) => {
        const plateId = new URL(request.url).searchParams.get('plate_id');
        if (plateId === '1') return HttpResponse.json({ filaments: [SLOT_1_RED] });
        if (plateId === '2') return new HttpResponse(null, { status: 500 });
        return HttpResponse.json({ filaments: [SLOT_1_RED, SLOT_2_RED] });
      }),
    );

    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectBothPlates(user);

    await waitFor(() =>
      expect(document.querySelector('button[type="submit"]')).toBeDisabled(),
    );
    expect(screen.getByText(/could not be read/i)).toBeInTheDocument();

    // Deselecting the unreadable plate frees the rest of the job.
    await user.click(screen.getByText('Plate 2'));
    await waitFor(() =>
      expect(document.querySelector('button[type="submit"]')).not.toBeDisabled(),
    );
  });
});

describe('PrintModal — per-plate filament override in model mode (#2552)', () => {
  const mockOnClose = vi.fn();

  // The reporter's trigger — "only after the file was previously queued or printed"
  // — is really "only once the plates query is warm in the cache". On a cold cache
  // the plates data is undefined for the first render, so the whole-file filament
  // requirements are fetched and left behind; the override panel then rendered from
  // that union. On a warm cache the modal knows it is multi-plate from the first
  // render, the whole-file query never runs, and the panel disappeared entirely.
  // Both states are exercised here, and neither may depend on the cache.
  const renderWithCache = (ui: React.ReactElement, prewarm?: (qc: QueryClient) => void) => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    prewarm?.(queryClient);
    return rtlRender(
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>{ui}</ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>,
    );
  };

  // Plate 1 prints slot 1 (red), plate 2 prints slot 2 (blue). Nothing is shared.
  const PLATES = {
    is_multi_plate: true,
    plates: [
      { index: 1, name: 'Plate 1', has_thumbnail: false, thumbnail_url: null, objects: ['A'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
      { index: 2, name: 'Plate 2', has_thumbnail: false, thumbnail_url: null, objects: ['B'], filaments: [{ type: 'PLA', color: '#0000FF' }], print_time_seconds: 1800, filament_used_grams: 50 },
    ],
  };

  const SLOT_1_RED = { slot_id: 1, type: 'PLA', color: '#FF0000', tray_info_idx: '', used_grams: 50 };
  const SLOT_2_BLUE = { slot_id: 2, type: 'PLA', color: '#0000FF', tray_info_idx: '', used_grams: 50 };

  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json(PLATES)),
      http.get('/api/v1/archives/:id/filament-requirements', ({ request }) => {
        const plateId = new URL(request.url).searchParams.get('plate_id');
        if (plateId === '1') return HttpResponse.json({ filaments: [SLOT_1_RED] });
        if (plateId === '2') return HttpResponse.json({ filaments: [SLOT_2_BLUE] });
        return HttpResponse.json({ filaments: [SLOT_1_RED, SLOT_2_BLUE] });
      }),
      http.get('/api/v1/printers/available-filaments', () =>
        HttpResponse.json([
          { type: 'PLA', color: '#FF0000', tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null },
          { type: 'PLA', color: '#00FF00', tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null },
        ]),
      ),
      http.post('/api/v1/queue/', () => HttpResponse.json({ id: 1, status: 'pending' })),
    );
  });

  const selectAnyX1CAndBothPlates = async (user: ReturnType<typeof userEvent.setup>) => {
    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2')); // Plate 1 is auto-selected
    await user.click(await screen.findByRole('button', { name: /any model/i }));
    // Switching to model mode pre-selects the first model, so the override panels
    // are already up; the target-model select is the one offering the models.
    const modelSelect = await waitFor(() => {
      const select = screen
        .getAllByRole('combobox')
        .find((el) => (el as HTMLSelectElement).options[0]?.value === '' && (el as HTMLSelectElement).options[0]?.text === 'Select a model...');
      if (!select) throw new Error('target model select not rendered');
      return select as HTMLSelectElement;
    });
    await user.selectOptions(modelSelect, 'X1C');
  };

  it('shows one override panel per selected plate even when the plates query is already cached', async () => {
    const user = userEvent.setup();
    renderWithCache(
      <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
      // The file has been opened before: the plates are known on the first render,
      // so the whole-file requirements query never runs. This is the state in which
      // the override section used to vanish for a multi-plate selection.
      (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
    );

    await selectAnyX1CAndBothPlates(user);

    await waitFor(() => {
      expect(screen.getByText(/Filament Override — Plate 1/)).toBeInTheDocument();
      expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument();
    });
  });

  it('shows the same per-plate panels on a cold cache', async () => {
    const user = userEvent.setup();
    renderWithCache(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);

    await selectAnyX1CAndBothPlates(user);

    await waitFor(() => {
      expect(screen.getByText(/Filament Override — Plate 1/)).toBeInTheDocument();
      expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument();
    });
    // Not the whole-file union in a single unnamed panel.
    expect(screen.queryByText('Filament Override')).not.toBeInTheDocument();
  });

  it('sends each plate only the overrides for the slots it prints', async () => {
    type Queued = {
      plate_id: number;
      filament_overrides?: Array<{ slot_id: number; force_color_match: boolean }> | null;
    };
    const queued: Queued[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Queued);
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    renderWithCache(
      <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
      (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
    );

    await selectAnyX1CAndBothPlates(user);
    await waitFor(() => expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument());

    // Force the colour on plate 2's only slot. Plate 1 does not print slot 2 and
    // must not be held back waiting for a blue spool it never uses (#2551).
    const forceBoxes = screen.getAllByRole('checkbox', { name: /force color match/i });
    expect(forceBoxes).toHaveLength(2); // one slot per plate
    await user.click(forceBoxes[1]);

    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(2));

    const plate1 = queued.find((q) => q.plate_id === 1);
    const plate2 = queued.find((q) => q.plate_id === 2);
    expect(plate1?.filament_overrides ?? null).toBeNull();
    expect(plate2?.filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 2, force_color_match: true }),
    ]);
  });

  describe('approved colours (#3721)', () => {
    type Queued = { plate_id: number; filament_overrides?: Array<Record<string, unknown>> | null };
    let queued: Queued[];

    // Forces plate 2's blue slot and approves the first loaded colour, red, for it.
    const approveRedOnPlate2 = async (user: ReturnType<typeof userEvent.setup>) => {
      queued = [];
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          queued.push((await request.json()) as Queued);
          return HttpResponse.json({ id: queued.length, status: 'pending' });
        }),
      );
      renderWithCache(<PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />);
      await selectAnyX1CAndBothPlates(user);
      await screen.findByText(/Filament Override — Plate 2/);
      await user.click(screen.getAllByRole('checkbox', { name: /force color match/i })[1]);
      await user.click(await screen.findByRole('combobox', { name: /add another color/i }));
      await user.click(within(screen.getByRole('listbox')).getAllByRole('option')[1]);
      expect(await screen.findByTestId('approved-color')).toBeInTheDocument();
    };
    const submitBoth = async (user: ReturnType<typeof userEvent.setup>) => {
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
      await waitFor(() => expect(queued).toHaveLength(2));
      return [1, 2].map((plate) => queued.find((q) => q.plate_id === plate)?.filament_overrides ?? null);
    };

    it('go with the plate that prints their slot only', async () => {
      const user = userEvent.setup();
      await approveRedOnPlate2(user);
      expect(await submitBoth(user)).toEqual([
        null,
        [expect.objectContaining({ slot_id: 2, force_color_match: true, alt_colors: [expect.objectContaining({ color: '#FF0000' })] })],
      ]);
    });

    it('stay when another plate is selected, like the tick', async () => {
      const user = userEvent.setup();
      await approveRedOnPlate2(user);
      // Both plates -> only plate 2.
      await user.click(screen.getByText('Plate 1'));
      await waitFor(() => expect(screen.getAllByRole('checkbox', { name: /force color match/i })).toHaveLength(1));
      expect(screen.getByTestId('approved-color')).toBeInTheDocument();
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
      await waitFor(() => expect(queued).toHaveLength(1));
      expect(queued[0].filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 2, force_color_match: true, alt_colors: [expect.objectContaining({ color: '#FF0000' })] }),
      ]);
    });

    it('are dropped when the target model changes, the tick is not', async () => {
      const user = userEvent.setup();
      await approveRedOnPlate2(user);
      const modelSelect = screen
        .getAllByRole('combobox')
        .find((el) => (el as HTMLSelectElement).options?.[0]?.text === 'Select a model...') as HTMLSelectElement;
      await user.selectOptions(modelSelect, 'P1S');
      await waitFor(() => expect(screen.queryByTestId('approved-color')).not.toBeInTheDocument());
      const [, plate2] = await submitBoth(user);
      expect(plate2).toEqual([expect.objectContaining({ slot_id: 2, force_color_match: true })]);
      expect(plate2?.[0]).not.toHaveProperty('alt_colors');
    });
  });

  // #3733: a plate or model change cleared every tick without a word, and the
  // job was queued without force_color_match and printed in any colour.
  describe('keeps a "Force color match" tick (#3733)', () => {
    type Queued = {
      plate_id: number;
      filament_overrides?: Array<{ slot_id: number; force_color_match: boolean }> | null;
    };
    const captureQueue = () => {
      const queued: Queued[] = [];
      server.use(
        http.post('/api/v1/queue/', async ({ request }) => {
          queued.push((await request.json()) as Queued);
          return HttpResponse.json({ id: queued.length, status: 'pending' });
        }),
      );
      return queued;
    };
    const pickModel = async (user: ReturnType<typeof userEvent.setup>, model: string) => {
      const modelSelect = await waitFor(() => {
        const select = screen
          .getAllByRole('combobox')
          .find((el) => (el as HTMLSelectElement).options[0]?.value === '' && (el as HTMLSelectElement).options[0]?.text === 'Select a model...');
        if (!select) throw new Error('target model select not rendered');
        return select as HTMLSelectElement;
      });
      await user.selectOptions(modelSelect, model);
    };
    const tickSlot1 = async (user: ReturnType<typeof userEvent.setup>) => {
      const box = await waitFor(() => {
        const boxes = screen.getAllByRole('checkbox', { name: /force color match/i });
        expect(boxes).toHaveLength(1);
        return boxes[0];
      });
      await user.click(box);
      expect(box).toBeChecked();
    };

    it('across a plate change', async () => {
      const queued = captureQueue();
      const user = userEvent.setup();
      renderWithCache(
        <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
        (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
      );
      await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
      await user.click(await screen.findByRole('button', { name: /any model/i }));
      await pickModel(user, 'X1C');
      await tickSlot1(user); // plate 1 is auto-selected and prints slot 1

      await user.click(screen.getByText('Plate 2'));
      await waitFor(() => expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument());
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queued.length).toBe(2));
      expect(queued.find((q) => q.plate_id === 1)?.filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 1, force_color_match: true }),
      ]);
    });

    it('across a target model change', async () => {
      const queued = captureQueue();
      const user = userEvent.setup();
      renderWithCache(
        <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
        (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
      );
      await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
      await user.click(await screen.findByRole('button', { name: /any model/i }));
      await pickModel(user, 'X1C');
      await tickSlot1(user);

      await pickModel(user, 'P1S');
      expect(screen.getByRole('checkbox', { name: /force color match/i })).toBeChecked();
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queued.length).toBe(1));
      expect(queued[0].filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 1, force_color_match: true }),
      ]);
    });
  });

  // The queue page shows the stored colour name. The same blue is "Marine
  // Blue" in PLA Matte; the plain type "PLA" only reaches the generic name (SN-C9).
  it("stores a forced slot's colour name within its sliced product line", async () => {
    setColorCatalog({ '0000ff': 'Blue' }, { 'PLA Matte|0000ff': 'Marine Blue' });
    type Queued = { plate_id: number; filament_overrides?: Array<{ slot_id: number; color_name?: string }> | null };
    const queued: Queued[] = [];
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ ...SLOT_2_BLUE, tray_info_idx: 'GFA01' }] }),
      ),
      http.get('/api/v1/cloud/builtin-filaments', () =>
        HttpResponse.json([{ filament_id: 'GFA01', name: 'Bambu PLA Matte' }]),
      ),
      http.get('/api/v1/cloud/filament-id-map', () => HttpResponse.json({})),
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Queued);
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    try {
      const user = userEvent.setup();
      renderWithCache(
        <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
        (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
      );
      await selectAnyX1CAndBothPlates(user);
      await waitFor(() => expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument());
      // Wait for the preset names, which the stored colour name is derived from.
      await waitFor(() => expect(screen.getAllByText(/PLA Matte/).length).toBeGreaterThan(0));

      await user.click(screen.getAllByRole('checkbox', { name: /force color match/i })[1]);
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queued.length).toBe(2));
      expect(queued.find((q) => q.plate_id === 2)?.filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 2, color_name: 'Marine Blue' }),
      ]);
    } finally {
      __resetColorCatalogForTests();
    }
  });

  it("does not name a swapped slot's colour by the preset it was sliced with", async () => {
    setColorCatalog({ '00ff00': 'Green' }, { 'PLA Matte|00ff00': 'Matte Green' });
    type Queued = { plate_id: number; filament_overrides?: Array<{ slot_id: number; color_name?: string }> | null };
    const queued: Queued[] = [];
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ ...SLOT_2_BLUE, tray_info_idx: 'GFA01' }] }),
      ),
      http.get('/api/v1/cloud/builtin-filaments', () =>
        HttpResponse.json([{ filament_id: 'GFA01', name: 'Bambu PLA Matte' }]),
      ),
      http.get('/api/v1/cloud/filament-id-map', () => HttpResponse.json({})),
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Queued);
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    try {
      const user = userEvent.setup();
      renderWithCache(
        <PrintModal mode="create" archiveId={1} archiveName="Two.gcode.3mf" onClose={mockOnClose} />,
        (qc) => qc.setQueryData(['archive-plates', 1], PLATES),
      );
      await selectAnyX1CAndBothPlates(user);
      await waitFor(() => expect(screen.getByText(/Filament Override — Plate 2/)).toBeInTheDocument());
      await waitFor(() => expect(screen.getAllByText(/PLA Matte/).length).toBeGreaterThan(0));

      // Swap the PLA Matte blue for the loaded PLA Basic green.
      const pickers = screen.getAllByRole('combobox', { name: /filament override for/i });
      await user.click(pickers[pickers.length - 1]);
      await user.click(within(await screen.findByRole('listbox')).getByText(/Green/));
      await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

      await waitFor(() => expect(queued.length).toBe(2));
      expect(queued.find((q) => q.plate_id === 2)?.filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 2, color: '#00FF00', color_name: 'Green' }),
      ]);
    } finally {
      __resetColorCatalogForTests();
    }
  });
});

describe('PrintModal — per-plate quantity (#342)', () => {
  const mockOnClose = vi.fn();

  const PLATES = {
    is_multi_plate: true,
    plates: [
      { index: 1, name: 'Plate 1', has_thumbnail: false, thumbnail_url: null, objects: ['A'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
      { index: 2, name: 'Plate 2', has_thumbnail: false, thumbnail_url: null, objects: ['B'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
      { index: 3, name: 'Plate 3', has_thumbnail: false, thumbnail_url: null, objects: ['C'], filaments: [{ type: 'PLA', color: '#FF0000' }], print_time_seconds: 1800, filament_used_grams: 50 },
    ],
  };

  const renderModal = (ui: React.ReactElement) => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    queryClient.setQueryData(['archive-plates', 1], PLATES);
    return rtlRender(
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>{ui}</ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>,
    );
  };

  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json(PLATES)),
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ slot_id: 1, type: 'PLA', color: '#FF0000', tray_info_idx: '', used_grams: 50 }] }),
      ),
      http.get('/api/v1/printers/available-filaments', () => HttpResponse.json([])),
      http.post('/api/v1/queue/batches', () => HttpResponse.json({ id: 42, name: 'Order', status: 'active' })),
      http.post('/api/v1/queue/', () => HttpResponse.json({ id: 1, status: 'pending' })),
    );
  });

  const qtyInput = (plateName: string) =>
    screen.getByRole('spinbutton', { name: new RegExp(plateName, 'i') });

  it('replaces the single Quantity field with one control per selected plate', async () => {
    const user = userEvent.setup();
    renderModal(<PrintModal mode="create" archiveId={1} archiveName="Three.gcode.3mf" onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    // Plate 1 is auto-selected and already carries its own quantity control.
    expect(qtyInput('Plate 1')).toBeInTheDocument();
    // The global field is gone — two controls for the same number would be ambiguous.
    expect(screen.queryByLabelText(/^Quantity$/i)).not.toBeInTheDocument();
    // Unselected plates have no control.
    expect(screen.queryByRole('spinbutton', { name: /Plate 2/i })).not.toBeInTheDocument();

    await user.click(screen.getByText('Plate 2'));
    await waitFor(() => expect(qtyInput('Plate 2')).toBeInTheDocument());
  });

  it('keeps the single Quantity field for a single-plate file', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    queryClient.setQueryData(['archive-plates', 1], { is_multi_plate: false, plates: [] });
    rtlRender(
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthProvider>
            <ThemeProvider>
              <ToastProvider>
                <PrintModal mode="create" archiveId={1} archiveName="One.gcode.3mf" onClose={mockOnClose} />
              </ToastProvider>
            </ThemeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByLabelText(/^Quantity$/i)).toBeInTheDocument());
  });

  it('queues the reporter\'s example: plate 1 once, plate 2 twice, plate 3 three times', async () => {
    type Queued = { plate_id: number | null; quantity?: number; batch_id?: number };
    type OrderBody = { plates?: Array<{ plate_id: number | null; quantity_target: number }> };
    const queued: Queued[] = [];
    let order: OrderBody | null = null;
    server.use(
      http.post('/api/v1/queue/batches', async ({ request }) => {
        order = (await request.json()) as OrderBody;
        return HttpResponse.json({ id: 42, name: 'Order', status: 'active' });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Queued);
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    renderModal(<PrintModal mode="create" archiveId={1} archiveName="Three.gcode.3mf" onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2'));
    await user.click(screen.getByText('Plate 3'));

    fireEvent.change(qtyInput('Plate 2'), { target: { value: '2' } });
    fireEvent.change(qtyInput('Plate 3'), { target: { value: '3' } });

    await waitFor(() => expect(screen.getByText(/6 runs in total/i)).toBeInTheDocument());

    await user.click(screen.getAllByRole('button', { name: /X1 Carbon/i })[0]);
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(3));

    // The order records the intent, so a failed run still reads as owed.
    expect(order!.plates).toEqual([
      expect.objectContaining({ plate_id: 1, quantity_target: 1 }),
      expect.objectContaining({ plate_id: 2, quantity_target: 2 }),
      expect.objectContaining({ plate_id: 3, quantity_target: 3 }),
    ]);

    // ...and the runs are dispatched immediately, one call per plate carrying
    // that plate's own count. Quantity 1 is left off the payload as before.
    const byPlate = Object.fromEntries(queued.map((q) => [q.plate_id, q]));
    expect(byPlate[1].quantity).toBeUndefined();
    expect(byPlate[2].quantity).toBe(2);
    expect(byPlate[3].quantity).toBe(3);
    expect(queued.every((q) => q.batch_id === 42)).toBe(true);
  });

  it('does not multiply per-plate counts across a multi-printer fan-out', async () => {
    type Queued = { plate_id: number | null; quantity?: number; printer_id: number | null };
    const queued: Queued[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Queued);
        return HttpResponse.json({ id: queued.length, status: 'pending' });
      }),
    );

    const user = userEvent.setup();
    renderModal(<PrintModal mode="create" archiveId={1} archiveName="Three.gcode.3mf" onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText('Plate 2')).toBeInTheDocument());
    await user.click(screen.getByText('Plate 2'));
    fireEvent.change(qtyInput('Plate 2'), { target: { value: '4' } });

    // Two printers: the printer count already answers "how many".
    await user.click(screen.getAllByRole('button', { name: /X1 Carbon/i })[0]);
    await user.click(screen.getAllByRole('button', { name: /P1S/i })[0]);
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued.length).toBe(4)); // 2 plates × 2 printers
    expect(queued.every((q) => q.quantity === undefined)).toBe(true);
  });
});

describe('PrintModal — override survives "Any model" -> "Specific Printer" (#3133)', () => {
  const mockOnClose = vi.fn();

  const PRINTERS = [
    { id: 1, name: 'Printer 01', model: 'P2S', ip_address: '192.168.1.101', enabled: true, is_active: true },
    { id: 2, name: 'Printer 02', model: 'X1C', ip_address: '192.168.1.102', enabled: true, is_active: true },
  ];
  const BROWN = '#8B4513';
  const BONE_WHITE = '#F5F5DC';
  // The 3MF was sliced in brown; the user asked for Bone White.
  const SLOT_1_BROWN = { slot_id: 1, type: 'PLA', color: BROWN, tray_info_idx: 'GFA00', used_grams: 50 };

  type Patched = {
    printer_id?: number | null;
    target_model?: string | null;
    ams_mapping?: number[] | null;
    filament_overrides?: Array<{ slot_id: number; type: string; color: string }> | null;
  };
  let patched: Patched[];
  let posted: Patched[];

  const statusWith = (trays: Array<{ id: number; tray_type: string; tray_color: string }>) =>
    HttpResponse.json({ connected: true, state: 'IDLE', ams: [{ id: 0, tray: trays }], vt_tray: [] });

  beforeEach(() => {
    vi.clearAllMocks();
    patched = [];
    posted = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [SLOT_1_BROWN] })),
      http.get('/api/v1/printers/available-filaments', () =>
        HttpResponse.json([
          { type: 'PLA', color: BROWN, tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null },
          { type: 'PLA', color: BONE_WHITE, tray_info_idx: 'GFA00', tray_sub_brands: 'PLA Basic', extruder_id: null },
        ]),
      ),
      // Printer 01 has both colours loaded; brown is first, so a match against
      // the 3MF picks tray 0 and a match against the override picks tray 1.
      http.get('/api/v1/printers/:id/status', () =>
        statusWith([
          { id: 0, tray_type: 'PLA', tray_color: '8B4513FF' },
          { id: 1, tray_type: 'PLA', tray_color: 'F5F5DCFF' },
        ]),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Patched);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as Patched);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  const anyP2SItem = () =>
    createMockQueueItem({
      printer_id: null,
      target_model: 'P2S',
      filament_overrides: [{ slot_id: 1, type: 'PLA', color: BONE_WHITE, force_color_match: false }],
    } as Partial<PrintQueueItem>);

  const moveToPrinter01 = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(await screen.findByRole('button', { name: /specific printer/i }));
    await user.click(await screen.findByText('Printer 01'));
  };

  const submit = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
  };

  // The slot picker's list is portaled to <body>, outside the dialog's own
  // DOM, and the dialog closes both on a click outside itself and on Escape.
  // Either would be a bad regression: picking a slot, or dismissing the list,
  // would throw away everything typed into the dialog (#3159).
  it('does not close the dialog when a slot is picked from the portaled list', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyP2SItem()} onClose={mockOnClose} />);

    await moveToPrinter01(user);
    // The panel is collapsed by default; the picker only exists once open.
    await user.click(await screen.findByText(/filament mapping/i));

    const trigger = await screen.findByRole('combobox', { name: /printer slot for/i });
    await user.click(trigger);
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getAllByRole('option')[1]);

    expect(mockOnClose).not.toHaveBeenCalled();
    expect(screen.getByText(/filament mapping/i)).toBeInTheDocument();
  });

  it('closes only the slot list on Escape, not the dialog', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyP2SItem()} onClose={mockOnClose} />);

    await moveToPrinter01(user);
    await user.click(await screen.findByText(/filament mapping/i));

    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    await screen.findByRole('listbox');
    await user.keyboard('{Escape}');

    await waitFor(() => expect(screen.queryByRole('listbox')).not.toBeInTheDocument());
    expect(mockOnClose).not.toHaveBeenCalled();

    // And a second Escape, with no list open, still closes the dialog — the
    // picker must not have swallowed the key permanently.
    await user.keyboard('{Escape}');
    expect(mockOnClose).toHaveBeenCalled();
  });

  it('matches the chosen printer against the override and keeps it on the item', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyP2SItem()} onClose={mockOnClose} />);

    await moveToPrinter01(user);
    // Wait for the mapping to settle on the printer's trays before saving.
    await waitFor(() => expect(screen.getByText(/filament mapping/i)).toBeInTheDocument());
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].printer_id).toBe(1);
    expect(patched[0].target_model).toBeNull();
    // Tray 1 is the Bone White spool. Matching the 3MF would have taken tray 0.
    expect(patched[0].ams_mapping).toEqual([1]);
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, type: 'PLA', color: BONE_WHITE }),
    ]);
  });

  it('keeps the requested colour when the printer has no such spool', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        statusWith([
          { id: 0, tray_type: 'PLA', tray_color: '8B4513FF' },
          { id: 1, tray_type: 'PLA', tray_color: '000000FF' },
        ]),
      ),
    );
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyP2SItem()} onClose={mockOnClose} />);

    await moveToPrinter01(user);
    await waitFor(() => expect(screen.getByText(/filament mapping/i)).toBeInTheDocument());
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    // Still asked for, so the scheduler's recompute at dispatch looks for it too
    // instead of settling on the brown the 3MF was sliced with.
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, color: BONE_WHITE }),
    ]);
  });

  it('still drops the override when the job moves to a different model', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={anyP2SItem()} onClose={mockOnClose} />);

    const modelSelect = await waitFor(() => {
      const select = screen
        .getAllByRole('combobox')
        .find((el) => (el as HTMLSelectElement).options[0]?.text === 'Select a model...');
      if (!select) throw new Error('target model select not rendered');
      return select as HTMLSelectElement;
    });
    // The override was picked from P2S's loaded filaments; X1C's are another list.
    await user.selectOptions(modelSelect, 'X1C');
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].target_model).toBe('X1C');
    expect(patched[0].filament_overrides ?? null).toBeNull();
  });

  it("keeps a virtual printer's variant pin when its specific-printer job is saved", async () => {
    // A VP with force colour on writes the 3MF's own filament back as an
    // override, tray_info_idx included, to tell PLA variants apart (#2650). Two
    // brown trays differ only by variant; the job was sliced for Matte (GFA01).
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ ...SLOT_1_BROWN, tray_info_idx: 'GFA01' }] }),
      ),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [{ id: 0, tray: [
            { id: 0, tray_type: 'PLA', tray_color: '8B4513FF', tray_info_idx: 'GFA00' },
            { id: 1, tray_type: 'PLA', tray_color: '8B4513FF', tray_info_idx: 'GFA01' },
          ] }],
          vt_tray: [],
        }),
      ),
    );
    const vpItem = createMockQueueItem({
      printer_id: 1,
      target_model: null,
      filament_overrides: [
        { slot_id: 1, type: 'PLA', color: BROWN, tray_info_idx: 'GFA01', force_color_match: true },
      ],
    } as Partial<PrintQueueItem>);
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={vpItem} onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText(/filament mapping/i)).toBeInTheDocument());
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    // Not treated as a swap: the matcher still pins the Matte tray...
    expect(patched[0].ams_mapping).toEqual([1]);
    // ...and the row keeps the pin rather than losing it on save.
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, color: BROWN, tray_info_idx: 'GFA01', force_color_match: true }),
    ]);
  });

  it("keeps a virtual printer's variant pin when its any-model job is saved", async () => {
    const vpItem = createMockQueueItem({
      printer_id: null,
      target_model: 'P2S',
      filament_overrides: [
        { slot_id: 1, type: 'PLA', color: BROWN, tray_info_idx: 'GFA01', force_color_match: true },
      ],
    } as Partial<PrintQueueItem>);
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={vpItem} onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText('Filament Override')).toBeInTheDocument());
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].target_model).toBe('P2S');
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, tray_info_idx: 'GFA01', force_color_match: true }),
    ]);
  });

  it("names a kept pin's colour within its product line when the file's filaments can't be read", async () => {
    const hex = BROWN.replace('#', '').toLowerCase();
    setColorCatalog({ [hex]: 'Brown' }, { [`PLA Matte|${hex}`]: 'Matte Brown' });
    server.use(
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ detail: 'gone' }, { status: 500 })),
    );
    const vpItem = createMockQueueItem({
      printer_id: null,
      target_model: 'P2S',
      filament_overrides: [
        { slot_id: 1, type: 'PLA', color: BROWN, tray_info_idx: 'GFA01', force_color_match: true },
      ],
    } as Partial<PrintQueueItem>);
    // The preset names are known from the first render, so the save can't race them.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    queryClient.setQueryData(['builtin-filaments'], [{ filament_id: 'GFA01', name: 'Bambu PLA Matte' }]);
    queryClient.setQueryData(['filament-id-map'], {});

    try {
      const user = userEvent.setup();
      rtlRender(
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <AuthProvider>
              <ThemeProvider>
                <ToastProvider>
                  <PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={vpItem} onClose={mockOnClose} />
                </ToastProvider>
              </ThemeProvider>
            </AuthProvider>
          </BrowserRouter>
        </QueryClientProvider>,
      );
      await submit(user);

      await waitFor(() => expect(patched).toHaveLength(1));
      expect(patched[0].filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 1, tray_info_idx: 'GFA01', color_name: 'Matte Brown' }),
      ]);
    } finally {
      __resetColorCatalogForTests();
    }
  });

  it('carries an override picked in model mode into a specific-printer job when creating', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Job" onClose={mockOnClose} />);

    await user.click(await screen.findByRole('button', { name: /any model/i }));
    const modelSelect = await waitFor(() => {
      const select = screen
        .getAllByRole('combobox')
        .find((el) => (el as HTMLSelectElement).options[0]?.text === 'Select a model...');
      if (!select) throw new Error('target model select not rendered');
      return select as HTMLSelectElement;
    });
    await user.selectOptions(modelSelect, 'P2S');
    // Matched on the hex the row now prints (#3159) rather than on the option
    // value, so the assertion names the colour the user is actually picking.
    await pickFromSlotPicker(
      user,
      /filament override for/i,
      new RegExp(BONE_WHITE.toUpperCase().replace('#', '#?')),
    );

    await moveToPrinter01(user);
    await waitFor(() => expect(screen.getByText(/filament mapping/i)).toBeInTheDocument());
    await submit(user);

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].printer_id).toBe(1);
    expect(posted[0].ams_mapping).toEqual([1]);
    expect(posted[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, type: 'PLA', color: BONE_WHITE }),
    ]);
  });
});

describe('PrintModal — a deliberate material substitution is acknowledged (#2799)', () => {
  // The scheduler re-checks a stored mapping against the printer before
  // dispatch, and a slot on a tray of another material is what a mapping meant
  // for a different printer looks like. A user who picks such a tray by hand
  // means it, so the dialog sends skip_filament_check, which the re-check
  // honours.
  const mockOnClose = vi.fn();
  const PRINTERS = [
    { id: 1, name: 'Printer 01', model: 'P2S', ip_address: '192.168.1.101', enabled: true, is_active: true },
  ];

  type Patched = { ams_mapping?: number[] | null; skip_filament_check?: boolean };
  let patched: Patched[];

  beforeEach(() => {
    vi.clearAllMocks();
    patched = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({ filaments: [{ slot_id: 1, type: 'PLA', color: '#8B4513', tray_info_idx: '', used_grams: 50 }] }),
      ),
      // Tray 0 holds the PLA the plate asks for, tray 1 a PETG.
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [
            {
              id: 0,
              tray: [
                { id: 0, tray_type: 'PLA', tray_color: '8B4513FF' },
                { id: 1, tray_type: 'PETG', tray_color: 'FFFFFFFF' },
              ],
            },
          ],
          vt_tray: [],
        }),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Patched);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  const pinnedItem = () => createMockQueueItem({ printer_id: 1, target_model: null } as Partial<PrintQueueItem>);

  const pickTrayAndSave = async (option: number) => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={pinnedItem()} onClose={mockOnClose} />);

    await user.click(await screen.findByText(/filament mapping/i));
    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getAllByRole('option')[option]);
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(patched).toHaveLength(1));
    return patched[0];
  };

  it('sends skip_filament_check when a slot is put on a tray of another material', async () => {
    // Option 0 is the empty '-- Select slot --'; 1 is the PLA tray, 2 the PETG.
    const saved = await pickTrayAndSave(2);

    expect(saved.ams_mapping).toEqual([1]);
    expect(saved.skip_filament_check).toBe(true);
  });

  it('does not treat a stored mapping the dialog opened with as a pick made here', async () => {
    // A job queued before the dispatch re-check existed can carry a mapping
    // made for another printer. Saving an unrelated edit must not enshrine it.
    const user = userEvent.setup();
    const item = createMockQueueItem({ printer_id: 1, target_model: null, ams_mapping: [1] } as Partial<PrintQueueItem>);
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={item} onClose={mockOnClose} />);

    await waitFor(() => expect(screen.getByText(/filament mapping/i)).toBeInTheDocument());
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].ams_mapping).toEqual([1]);
    expect(patched[0].skip_filament_check).toBeUndefined();
  });

  it('sends nothing extra when the picked tray holds the material asked for', async () => {
    const saved = await pickTrayAndSave(1);

    expect(saved.ams_mapping).toEqual([0]);
    expect(saved.skip_filament_check).toBeUndefined();
  });
});

describe('PrintModal — a manual pick on another rack hotend is acknowledged (#3883)', () => {
  // On an H3C a slot feeds its own hotend. A slot picked by hand on another
  // hotend than the file was sliced for is kept like a wrong-type pick: without
  // skip_filament_check the scheduler's re-check would drop the whole mapping.
  const mockOnClose = vi.fn();
  const hotend = (id: number, diameter: string, type: string, addrId: number | null = null) => ({
    id, nozzle_diameter: diameter, nozzle_type: type, addr_id: addrId, wear: null, stat: null,
    max_temp: 0, serial_number: `SN${id}`, filament_color: '', filament_id: '', filament_type: '',
  });

  type Patched = { ams_mapping?: number[] | null; skip_filament_check?: boolean };
  let patched: Patched[];

  beforeEach(() => {
    vi.clearAllMocks();
    patched = [];
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([
          { id: 1, name: 'H3C', model: 'H3C', ip_address: '192.168.1.101', enabled: true, is_active: true },
        ]),
      ),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () =>
        HttpResponse.json({
          filaments: [{
            slot_id: 1, type: 'PETG', color: '#61C680', tray_info_idx: '', used_grams: 50,
            nozzle_diameter: '0.60', volume_type: 'High Flow',
          }],
        }),
      ),
      // Slot 1 (tray 28) feeds the 0.4 on the toolhead, slot 4 (tray 31) the 0.6 High Flow.
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [{
            id: 32,
            ams_type: 6,
            tray: [
              { id: 0, tray_type: 'PETG', tray_color: '61C680FF' },
              { id: 3, tray_type: 'PETG', tray_color: '06402BFF' },
            ],
          }],
          vt_tray: [],
          nozzle_rack: [hotend(0, '0.4', 'HS01', 0), hotend(19, '0.6', 'HH01')],
        }),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Patched);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  const pickTrayAndSave = async (option: number) => {
    const user = userEvent.setup();
    const item = createMockQueueItem({ printer_id: 1, target_model: null } as Partial<PrintQueueItem>);
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={item} onClose={mockOnClose} />);

    await user.click(await screen.findByText(/filament mapping/i));
    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getAllByRole('option')[option]);
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(patched).toHaveLength(1));
    return patched[0];
  };

  it('sends skip_filament_check for a slot on another hotend', async () => {
    // Option 0 is the empty '-- Select slot --'; 1 is slot 1, 2 is slot 4.
    const saved = await pickTrayAndSave(1);

    expect(saved.ams_mapping).toEqual([28]);
    expect(saved.skip_filament_check).toBe(true);
  });

  it('sends skip_filament_check for it when the job is created too', async () => {
    const queued: Patched[] = [];
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        queued.push((await request.json()) as Patched);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
    const user = userEvent.setup();
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />,
    );

    // The panel opens on its own when a job is created.
    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getAllByRole('option')[1]);
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);

    await waitFor(() => expect(queued).toHaveLength(1));
    expect(queued[0].ams_mapping).toEqual([28]);
    expect(queued[0].skip_filament_check).toBe(true);
  });

  it('sends nothing extra for a slot on the sliced hotend', async () => {
    const saved = await pickTrayAndSave(2);

    expect(saved.ams_mapping).toEqual([31]);
    expect(saved.skip_filament_check).toBeUndefined();
  });
});

describe('PrintModal edit: moving a job to another printer', () => {
  const mockOnClose = vi.fn();
  let patched: Record<string, unknown>[];

  beforeEach(() => {
    vi.clearAllMocks();
    patched = [];
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([
          { id: 1, name: 'Printer 01', model: 'H2C', ip_address: '192.168.1.101', enabled: true, is_active: true },
          { id: 2, name: 'Printer 02', model: 'H2C', ip_address: '192.168.1.102', enabled: true, is_active: true },
        ]),
      ),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  it("does not carry the old printer's nozzle rack picks over", async () => {
    const user = userEvent.setup();
    const item = createMockQueueItem({
      printer_id: 1,
      target_model: null,
      nozzle_rack_choice: { 0: 3 },
    } as Partial<PrintQueueItem>);
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={item} onClose={mockOnClose} />);

    // The dialog adds printers; moving the job is deselecting one, selecting the other.
    await user.click(await screen.findByText('Printer 01'));
    await user.click(screen.getByText('Printer 02'));
    // Save waits for Printer 02's status (the AMS mapping needs it); a click
    // before that lands on a disabled button and sends nothing (#3715).
    const save = screen.getByRole('button', { name: /save/i });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].printer_id).toBe(2);
    expect(patched[0].nozzle_rack_choice).toBeNull();
  });
});

describe('PrintModal default printer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/settings/', () => HttpResponse.json({ default_printer_id: 2, currency: 'USD' })),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
    );
  });

  it('preselects the default printer from Settings', async () => {
    render(<PrintModal mode="create" archiveId={1} archiveName="Test Print" onClose={vi.fn()} />);

    expect(await screen.findByText('1 printer selected')).toBeInTheDocument();
  });

  it('does not bring the default back once it was deselected', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Test Print" onClose={vi.fn()} />);
    await screen.findByText('1 printer selected');

    await user.click(screen.getByText('P1S'));
    await new Promise((resolve) => setTimeout(resolve, 100));

    expect(screen.queryByText('1 printer selected')).not.toBeInTheDocument();
  });
  it('does not select a default printer of another model than the file was sliced for', async () => {
    server.use(
      http.get('/api/v1/archives/:id', async () => {
        // Later than printers and settings: the model must be waited for.
        await new Promise((resolve) => setTimeout(resolve, 50));
        return HttpResponse.json({ id: 1, filename: 'test.3mf', sliced_for_model: 'X1C' });
      }),
    );
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Test Print" onClose={vi.fn()} />);
    // The P1S is hidden behind "show all" as another model than X1C.
    await user.click(await screen.findByText('show all'));
    await new Promise((resolve) => setTimeout(resolve, 200));

    expect(screen.getByText('P1S').closest('button')).not.toHaveClass('border-bambu-green');
  });
});

describe('PrintModal — a printer that cannot run the file (#3843)', () => {
  const BLOCKED = 'File was sliced for A1 and cannot print on P1S (P1S): its G-code is for another printer. Pick a compatible printer';
  const printButton = () => screen.getAllByRole('button').find((b) => b.textContent?.trim() === 'Print')!;

  beforeEach(() => {
    vi.clearAllMocks();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/settings/', () => HttpResponse.json({ default_printer_id: null, currency: 'USD' })),
      http.get('/api/v1/archives/:id', () =>
        HttpResponse.json({ id: 1, filename: 'whale.3mf', sliced_for_model: 'A1' }),
      ),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
    );
  });

  it('marks the printers of another model and does not let them be picked', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Whale" onClose={vi.fn()} />);

    // No A1 among the printers, so all are listed.
    const p1s = (await screen.findByText('P1S', { selector: 'p.font-medium' })).closest('button')!;
    expect(p1s).toBeDisabled();
    expect(screen.getAllByText(/incompatible with A1 G-code/)).toHaveLength(3);
    await user.click(p1s);
    expect(screen.queryByText('1 printer selected')).not.toBeInTheDocument();
  });

  it('leaves them out of "Select all"', async () => {
    server.use(
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([
          ...mockPrinters,
          { id: 4, name: 'A1 One', model: 'A1', ip_address: '192.168.1.103', enabled: true, is_active: true },
          { id: 5, name: 'A1 Two', model: 'A1', ip_address: '192.168.1.104', enabled: true, is_active: true },
        ]),
      ),
    );
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Whale" onClose={vi.fn()} />);
    await user.click(await screen.findByText('show all'));

    await user.click(screen.getByText('Select all'));

    expect(await screen.findByText('2 printers selected')).toBeInTheDocument();
  });

  it('refuses the printer the dialog was opened for', async () => {
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Whale" initialSelectedPrinterIds={[2]} onClose={vi.fn()} />,
    );

    expect(await screen.findByText(BLOCKED)).toBeInTheDocument();
    expect(screen.queryByText(/but printing on/)).not.toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(printButton()).toBeDisabled();
  });

  it('lets a queued job on such a printer be moved off it', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal mode="edit-queue-item" queueItem={createMockQueueItem({ printer_id: 2 })} archiveId={1} archiveName="Whale" onClose={vi.fn()} />,
    );

    expect(await screen.findByText(BLOCKED)).toBeInTheDocument();
    await user.click(screen.getByText('P1S', { selector: 'p.font-medium' }));
    await waitFor(() => expect(screen.queryByText(BLOCKED)).not.toBeInTheDocument());
  });

  it('only warns about a printer of the X1/P1 family', async () => {
    server.use(
      http.get('/api/v1/archives/:id', () =>
        HttpResponse.json({ id: 1, filename: 'whale.3mf', sliced_for_model: 'X1C' }),
      ),
    );
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Whale" initialSelectedPrinterIds={[2]} onClose={vi.fn()} />,
    );

    expect(await screen.findByText('File was sliced for X1C, but printing on P1S')).toBeInTheDocument();
    expect(screen.queryByText(/cannot print on/)).not.toBeInTheDocument();
    await waitFor(() => expect(printButton()).toBeEnabled());
  });
});

describe('PrintModal — "Force color match" on a specific printer is saved (#3445)', () => {
  const mockOnClose = vi.fn();

  const PRINTERS = [
    { id: 1, name: 'Printer 01', model: 'P1S', ip_address: '192.168.1.101', enabled: true, is_active: true },
    { id: 2, name: 'Printer 02', model: 'P1S', ip_address: '192.168.1.102', enabled: true, is_active: true },
  ];
  // Sliced in white; the printer holds green (tray 0) and black (tray 1), no white.
  const SLOT_1_WHITE = { slot_id: 1, type: 'PLA', color: '#CBC6B8', tray_info_idx: 'GFA01', used_grams: 50 };

  type Override = { slot_id: number; type: string; color: string; tray_info_idx?: string; force_color_match: boolean };
  type Sent = { printer_id?: number | null; ams_mapping?: number[] | null; filament_overrides?: Override[] | null };
  let patched: Sent[];
  let posted: Sent[];

  beforeEach(() => {
    vi.clearAllMocks();
    patched = [];
    posted = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [SLOT_1_WHITE] })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [
            {
              id: 0,
              tray: [
                { id: 0, tray_type: 'PLA', tray_color: '68724DFF', tray_info_idx: 'GFA01' },
                { id: 1, tray_type: 'PLA', tray_color: '000000FF', tray_info_idx: 'GFA01' },
              ],
            },
          ],
          vt_tray: [],
        }),
      ),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Sent);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as Sent);
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  const printer01Item = (overrides: Partial<PrintQueueItem> = {}) =>
    createMockQueueItem({ printer_id: 1, target_model: null, ams_mapping: [1], ...overrides } as Partial<PrintQueueItem>);

  const BLACK_FORCED = { slot_id: 1, type: 'PLA', color: '#000000', tray_info_idx: 'GFA01', force_color_match: true };

  const openMapping = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(await screen.findByText(/filament mapping/i));
    return screen.findByRole('checkbox', { name: /force color match/i });
  };

  const submit = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(document.querySelector('button[type="submit"]') as HTMLElement);
  };

  it("saves a ticked slot with the filament of the tray it was mapped to, not the sliced one", async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={printer01Item()} onClose={mockOnClose} />);

    await user.click(await openMapping(user));
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].ams_mapping).toEqual([1]);
    // Black, so a recompute at dispatch asks for black and never takes green.
    expect(patched[0].filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
  });

  it('shows the box ticked again when the job is reopened, and keeps it on save', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={printer01Item({ filament_overrides: [{ ...BLACK_FORCED, color_name: 'Black' }] } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    expect(await openMapping(user)).toBeChecked();
    // Its tray holds the forced black: nothing to wait for.
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
  });

  it('saves an untick', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={printer01Item({ filament_overrides: [BLACK_FORCED] } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    await user.click(await openMapping(user));
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    // Black stays asked for, as picked; only no longer strictly.
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, color: '#000000', force_color_match: false }),
    ]);
  });

  it("keeps a reopened job's forced filament when its tray has been reloaded since", async () => {
    // Tray 1 now holds a green third-party spool with no preset.
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({
          connected: true,
          state: 'IDLE',
          ams: [{ id: 0, tray: [{ id: 1, tray_type: 'PLA', tray_color: '68724DFF', tray_info_idx: '' }] }],
          vt_tray: [],
        }),
      ),
    );
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={printer01Item({ filament_overrides: [BLACK_FORCED] } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    expect(await openMapping(user)).toBeChecked();
    // Shown on its saved tray, which now holds green: it waits for black (#3711).
    expect(screen.getByTestId('forced-stand-in')).toHaveTextContent(/Waits for/);
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    // Still black, variant pin included: saving the schedule must not turn it green.
    expect(patched[0].filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
  });

  it("takes the new tray's filament when a reopened forced slot is moved to another tray", async () => {
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={printer01Item({ filament_overrides: [BLACK_FORCED] } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    await openMapping(user);
    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    await user.click(within(await screen.findByRole('listbox')).getByRole('option', { name: /A1/ }));
    // Moved by hand: green is now the slot's filament, nothing to wait for.
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].ams_mapping).toEqual([0]);
    expect(patched[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, color: '#68724D', force_color_match: true }),
    ]);
  });

  it("does not force a slot whose chosen tray can't be read", async () => {
    // The printer is off: no trays to say what the slot is set to.
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: false, state: 'OFFLINE', ams: [], vt_tray: [] }),
      ),
    );
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={printer01Item()} onClose={mockOnClose} />);

    await user.click(await openMapping(user));
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    // Not "wait for white": that would hold the job off the black tray picked for it.
    expect(patched[0].filament_overrides ?? null).toBeNull();
  });

  it('does not save a tick whose box went away when a second printer was added', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={printer01Item()} onClose={mockOnClose} />);

    await user.click(await openMapping(user));
    await user.click(screen.getByText('Printer 02'));
    await waitFor(() => expect(screen.queryByRole('checkbox', { name: /force color match/i })).not.toBeInTheDocument());
    await submit(user);

    // The edited job stays on printer 01, a copy goes to printer 02.
    await waitFor(() => expect(patched.length + posted.length).toBe(2));
    for (const job of [...patched, ...posted]) expect(job.filament_overrides ?? null).toBeNull();
  });

  // #3711: a VP with "Force color match" queues the sliced colour forced. Sent to
  // several printers with a spool picked on each, every job kept white forced
  // next to its pick, and the scheduler dropped the pick to wait for white.
  describe('a forced job sent to several printers (#3711)', () => {
    const WHITE_FORCED = { slot_id: 1, type: 'PLA', color: '#CBC6B8', tray_info_idx: 'GFA01', force_color_match: true };

    const openForcedJobOnTwoPrinters = async (user: ReturnType<typeof userEvent.setup>) => {
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Job"
          queueItem={printer01Item({ ams_mapping: null, filament_overrides: [WHITE_FORCED] } as Partial<PrintQueueItem>)}
          onClose={mockOnClose}
        />,
      );
      await user.click(await screen.findByText('Printer 02'));
      const custom = await screen.findAllByRole('checkbox', { name: /custom mapping/i });
      expect(custom).toHaveLength(2);
      for (const box of custom) await user.click(box);
      await waitFor(() => expect(document.querySelectorAll('select')).toHaveLength(2));
      return Array.from(document.querySelectorAll('select'));
    };

    it("saves each printer's picked spool as its forced filament", async () => {
      const user = userEvent.setup();
      const [first, second] = await openForcedJobOnTwoPrinters(user);
      await user.selectOptions(first, '1'); // black on printer 01
      await user.selectOptions(second, '0'); // green on printer 02
      await submit(user);

      await waitFor(() => expect(patched.length + posted.length).toBe(2));
      const byPrinter = new Map([...patched, ...posted].map((job) => [job.printer_id, job]));
      expect(byPrinter.get(1)?.ams_mapping).toEqual([1]);
      expect(byPrinter.get(1)?.filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
      expect(byPrinter.get(2)?.ams_mapping).toEqual([0]);
      expect(byPrinter.get(2)?.filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 1, color: '#68724D', force_color_match: true }),
      ]);
    });

    it('keeps the sliced colour on a printer whose tray was only auto-filled', async () => {
      const user = userEvent.setup();
      const [first] = await openForcedJobOnTwoPrinters(user);
      await user.selectOptions(first, '1'); // printer 02 left as auto-configure filled it
      await submit(user);

      await waitFor(() => expect(patched.length + posted.length).toBe(2));
      const byPrinter = new Map([...patched, ...posted].map((job) => [job.printer_id, job]));
      expect(byPrinter.get(1)?.filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
      expect(byPrinter.get(2)?.filament_overrides).toEqual([expect.objectContaining(WHITE_FORCED)]);
    });
  });

  describe('a forced job moved from a model to one printer (#3711)', () => {
    const WHITE_FORCED = { slot_id: 1, type: 'PLA', color: '#CBC6B8', tray_info_idx: 'GFA01', force_color_match: true };

    // Queued by a virtual printer with Force color match for "any P1S"; no
    // white is loaded, so the dialog stands in the first PLA of another colour.
    const openModelJobOnPrinter01 = async (user: ReturnType<typeof userEvent.setup>) => {
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Job"
          queueItem={createMockQueueItem({
            printer_id: null,
            target_model: 'P1S',
            ams_mapping: null,
            filament_overrides: [WHITE_FORCED],
          } as Partial<PrintQueueItem>)}
          onClose={mockOnClose}
        />,
      );
      await user.click(await screen.findByText(/specific printer/i));
      await user.click(await screen.findByText('Printer 01'));
      await user.click(await screen.findByText(/filament mapping/i));
    };

    it('says the slot the dialog filled itself waits for its colour', async () => {
      const user = userEvent.setup();
      await openModelJobOnPrinter01(user);

      expect(await screen.findByTestId('forced-stand-in')).toHaveTextContent(/Waits for/);
      await submit(user);

      // As the hint says: still asking for white. The scheduler refuses the
      // green stand-in and matches the forced slot again at dispatch.
      await waitFor(() => expect(patched).toHaveLength(1));
      expect(patched[0].printer_id).toBe(1);
      expect(patched[0].filament_overrides).toEqual([expect.objectContaining(WHITE_FORCED)]);
    });

    it('prints with the spool picked for the slot, even the one the dialog stood in', async () => {
      const user = userEvent.setup();
      await openModelJobOnPrinter01(user);

      // A1 holds the green the dialog stood in itself: picking it is a choice.
      await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
      await user.click(within(await screen.findByRole('listbox')).getByRole('option', { name: /A1/ }));
      expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
      await submit(user);

      await waitFor(() => expect(patched).toHaveLength(1));
      expect(patched[0].ams_mapping).toEqual([0]);
      expect(patched[0].filament_overrides).toEqual([
        expect.objectContaining({ slot_id: 1, color: '#68724D', force_color_match: true }),
      ]);
    });
  });

  // The printer holds green (A1) and black (A2).
  describe('with approved colours (#3721)', () => {
    const forced = (...alt_colors: Array<{ color: string; color_name: string; tray_info_idx?: string }>) => ({
      slot_id: 1, type: 'PLA', color: '#CBC6B8', color_name: 'Bone', force_color_match: true, alt_colors,
    });
    const BLACK = { color: '#000000', color_name: 'Black', tray_info_idx: '' };
    const RED = { color: '#FF0000', color_name: 'Red', tray_info_idx: '' };
    const open = async (user: ReturnType<typeof userEvent.setup>, overrides: unknown[], item: Partial<PrintQueueItem> = {}) => {
      render(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Job"
          queueItem={printer01Item({ filament_overrides: overrides, ...item } as Partial<PrintQueueItem>)}
          onClose={mockOnClose}
        />,
      );
      if (item.target_model) {
        await user.click(await screen.findByText(/specific printer/i));
        await user.click(await screen.findByText('Printer 01'));
      }
      await openMapping(user);
    };
    const save = async (user: ReturnType<typeof userEvent.setup>) => {
      await submit(user);
      await waitFor(() => expect(patched).toHaveLength(1));
      return patched[0];
    };
    const pickSlot = async (user: ReturnType<typeof userEvent.setup>, name: RegExp) => {
      await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
      await user.click(within(await screen.findByRole('listbox')).getByRole('option', { name }));
    };
    const onModel = { printer_id: null, target_model: 'P1S', ams_mapping: null };

    it('maps a job moved from a model to the second colour, and keeps the list', async () => {
      const user = userEvent.setup();
      await open(user, [forced(RED, BLACK)], onModel);
      expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
      expect(await save(user)).toMatchObject({ ams_mapping: [1], filament_overrides: [forced(RED, BLACK)] });
    });

    it('maps no other colour while none of them is loaded', async () => {
      const user = userEvent.setup();
      await open(user, [forced(RED)], onModel);
      expect(await screen.findByTestId('forced-stand-in')).toHaveTextContent(/Bone|or Red/);
      expect(await save(user)).toMatchObject({ ams_mapping: [-1], filament_overrides: [forced(RED)] });
    });

    it('keeps the list when a tray of an approved colour is picked', async () => {
      const user = userEvent.setup();
      await open(user, [forced(RED, BLACK)], onModel);
      await pickSlot(user, /A2/);
      expect(await save(user)).toMatchObject({ ams_mapping: [1], filament_overrides: [forced(RED, BLACK)] });
    });

    it('asks for the picked colour alone when it is not on the list', async () => {
      const user = userEvent.setup();
      await open(user, [forced(RED, BLACK)], onModel);
      await pickSlot(user, /A1/);
      const sent = await save(user);
      expect(sent.filament_overrides).toEqual([expect.objectContaining({ color: '#68724D', force_color_match: true })]);
      expect(sent.filament_overrides?.[0]).not.toHaveProperty('alt_colors');
    });

    it('sends the list without a colour removed here', async () => {
      const user = userEvent.setup();
      await open(user, [forced(RED, BLACK)]);
      await user.click(screen.getByRole('button', { name: 'Remove Red' }));
      expect((await save(user)).filament_overrides).toEqual([forced(BLACK)]);
    });
  });

  it('does not say an unforced slot waits: a stand-in of another colour prints', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />,
    );

    expect(await screen.findByRole('checkbox', { name: /force color match/i })).not.toBeChecked();
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: /force color match/i }));
    expect(screen.getByTestId('forced-stand-in')).toBeInTheDocument();
  });

  it('waits for the sliced colour when the box is ticked on a tray the dialog matched itself', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />,
    );

    // No white loaded: the dialog stands in a PLA of another colour. The tick
    // asks for white, not for that stand-in.
    await user.click(await screen.findByRole('checkbox', { name: /force color match/i }));
    await submit(user);

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].filament_overrides).toEqual([
      expect.objectContaining({ slot_id: 1, type: 'PLA', color: '#CBC6B8', force_color_match: true }),
    ]);
    // ...and says so next to the stand-in (#3711).
    expect(screen.getByTestId('forced-stand-in')).toHaveTextContent(/Waits for/);
  });

  it('sends nothing for a slot left unticked and unchanged', async () => {
    const user = userEvent.setup();
    render(<PrintModal mode="edit-queue-item" archiveId={1} archiveName="Job" queueItem={printer01Item()} onClose={mockOnClose} />);

    await openMapping(user);
    await submit(user);

    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0].filament_overrides ?? null).toBeNull();
  });

  it('saves the tick on a new job queued for one printer', async () => {
    const user = userEvent.setup();
    render(
      <PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />,
    );

    // Pick black for the white slot, then tick it. A preselected printer opens
    // the mapping panel expanded.
    await user.click(await screen.findByRole('combobox', { name: /printer slot for/i }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getByRole('option', { name: /A2/ }));
    await user.click(screen.getByRole('checkbox', { name: /force color match/i }));
    await submit(user);

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].printer_id).toBe(1);
    expect(posted[0].ams_mapping).toEqual([1]);
    expect(posted[0].filament_overrides).toEqual([expect.objectContaining(BLACK_FORCED)]);
  });
});

describe('PrintModal — filament rules of the user\'s group (#3522)', () => {
  const mockOnClose = vi.fn();
  const PRINTERS = [{ id: 1, name: 'Printer 01', model: 'P1S', ip_address: '192.168.1.101', enabled: true, is_active: true }];
  // Same white PETG twice; only the slicer preset id differs, and GFG03 is blocked.
  const STATUS = {
    connected: true,
    state: 'IDLE',
    ams: [
      {
        id: 0,
        tray: [
          { id: 0, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG03', tray_sub_brands: 'PETG Matte' },
          { id: 1, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG99', tray_sub_brands: 'PETG Other' },
        ],
      },
    ],
    vt_tray: [],
  };
  const PETG_ANY = { slot_id: 1, type: 'PETG', color: '#FFFFFF', used_grams: 10, used_meters: 3 };
  const PETG_BLOCKED = { ...PETG_ANY, tray_info_idx: 'GFG03' };
  const BANNER = "This file uses a filament your group can't print with: PETG (GFG03)";
  let posted: Array<{ ams_mapping?: number[] | null }>;

  const useRequirements = (filaments: unknown[]) =>
    server.use(http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments })));
  const submitButton = () => document.querySelector('button[type="submit"]') as HTMLButtonElement;

  beforeEach(() => {
    vi.clearAllMocks();
    posted = [];
    setAuthToken('test-token', 'session');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({
          id: 7,
          username: 'student',
          is_admin: false,
          permissions: ['printers:read', 'queue:create'],
          filament_policies: [
            { group: 'Students', mode: 'block', rules: [{ match: 'filament_id', value: 'GFG03' }] },
          ],
        }),
      ),
      http.get('/api/v1/printers/', () => HttpResponse.json(PRINTERS)),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(STATUS)),
      http.get('/api/v1/printers/:id/assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/available-filaments', () => HttpResponse.json([])),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as { ams_mapping?: number[] | null });
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
  });

  afterEach(() => {
    setAuthToken(null);
  });

  it('greys out the blocked slot and sends the allowed one', async () => {
    useRequirements([PETG_ANY]);
    const user = userEvent.setup();
    render(<PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />);

    const trigger = await screen.findByRole('combobox', { name: /printer slot for/i });
    await waitFor(() => expect(trigger).toHaveTextContent(/PETG Other/));
    await user.click(trigger);
    const listbox = await screen.findByRole('listbox');
    expect(within(listbox).getByRole('option', { name: /PETG Matte/ })).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Escape}');

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    await waitFor(() => expect(submitButton()).toBeEnabled());
    await user.click(submitButton());
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].ams_mapping).toEqual([1]);
  });

  it('names the blocked filament and keeps submit disabled', async () => {
    useRequirements([PETG_BLOCKED]);
    render(<PrintModal mode="create" archiveId={1} archiveName="Job" initialSelectedPrinterIds={[1]} onClose={mockOnClose} />);

    expect(await screen.findByRole('alert')).toHaveTextContent(BANNER);
    expect(submitButton()).toBeDisabled();
  });

  it('names the blocked filament after a model-mode job is moved to a printer (#3133)', async () => {
    // The mapping panel takes over the banner, so a disabled Print still says why.
    useRequirements([PETG_BLOCKED]);
    const user = userEvent.setup();
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={createMockQueueItem({ printer_id: null, target_model: 'P1S' } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    await user.click(await screen.findByRole('button', { name: /specific printer/i }));
    await user.click(await screen.findByText('Printer 01'));
    await screen.findByText(/filament mapping/i);

    await waitFor(() => expect(submitButton()).toBeDisabled());
    expect(await screen.findByRole('alert')).toHaveTextContent(BANNER);
    // The panel's banner, not the dialog's as well.
    expect(screen.getAllByRole('alert')).toHaveLength(1);
  });

  it('lets a slot swapped to another filament through, as the server does', async () => {
    // The file was sliced with blocked GFG03; the job asks for PLA in that
    // slot. The swap clears the preset id, so the tray it lands on is what
    // the rules judge, here as on the server.
    useRequirements([PETG_BLOCKED]);
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={createMockQueueItem({
          printer_id: null,
          target_model: 'P1S',
          filament_overrides: [{ slot_id: 1, type: 'PLA', color: '#000000', force_color_match: false }],
        } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    await waitFor(() => expect(submitButton()).toBeEnabled());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('still names it in model mode, which has no mapping panel', async () => {
    useRequirements([PETG_BLOCKED]);
    render(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Job"
        queueItem={createMockQueueItem({ printer_id: null, target_model: 'P1S' } as Partial<PrintQueueItem>)}
        onClose={mockOnClose}
      />,
    );

    expect(await screen.findByRole('alert')).toHaveTextContent(BANNER);
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(submitButton()).toBeDisabled();
  });
});
