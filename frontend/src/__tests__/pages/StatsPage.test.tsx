/**
 * Tests for the StatsPage component.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { StatsPage } from '../../pages/StatsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setNumberFormat } from '../../utils/number';

// Complete mock stats matching ArchiveStats interface
const mockStats = {
  total_prints: 150,
  successful_prints: 140,
  failed_prints: 10,
  cancelled_prints: 0,
  total_print_time_hours: 500.5,
  total_filament_grams: 5500,
  total_cost: 125.50,
  prints_by_filament_type: {
    'PLA': 80,
    'PETG': 50,
    'ABS': 20,
  },
  prints_by_printer: {
    '1': 100,
    '2': 50,
  },
  average_time_accuracy: 98.5,
  time_accuracy_by_printer: {
    '1': 99.0,
    '2': 97.0,
  },
  total_energy_kwh: 45.5,
  total_energy_cost: 12.50,
};

const mockPrinters = [
  { id: 1, name: 'X1 Carbon', model: 'X1C', enabled: true },
  { id: 2, name: 'P1S', model: 'P1S', enabled: true },
];

const mockArchives = [
  {
    id: 1,
    created_at: '2024-01-01T10:00:00Z',
    started_at: '2024-01-01T10:00:00Z',
    completed_at: '2024-01-01T14:30:00Z',
    print_name: 'Benchy',
    status: 'completed',
    printer_id: 1,
    filament_type: 'PLA',
    filament_color: '#00FF00',
    filament_used_grams: 25,
    actual_time_seconds: 16200,
    print_time_seconds: 15000,
    cost: 0.75,
    quantity: 1,
  },
  {
    id: 2,
    created_at: '2024-01-02T14:00:00Z',
    started_at: '2024-01-02T14:00:00Z',
    completed_at: '2024-01-02T22:00:00Z',
    print_name: 'Large Vase',
    status: 'completed',
    printer_id: 1,
    filament_type: 'PETG',
    filament_color: '#FF0000',
    filament_used_grams: 180,
    actual_time_seconds: 28800,
    print_time_seconds: 27000,
    cost: 5.40,
    quantity: 1,
  },
  {
    id: 3,
    created_at: '2024-01-03T08:00:00Z',
    started_at: '2024-01-03T08:00:00Z',
    completed_at: null,
    print_name: 'Failed Bracket',
    status: 'failed',
    printer_id: 2,
    filament_type: 'ABS',
    filament_color: '#0000FF',
    filament_used_grams: 10,
    actual_time_seconds: 3600,
    print_time_seconds: 7200,
    cost: 0.30,
    quantity: 1,
  },
  {
    id: 4,
    created_at: '2024-01-03T20:00:00Z',
    started_at: '2024-01-03T20:00:00Z',
    completed_at: '2024-01-04T02:00:00Z',
    print_name: 'Phone Stand',
    status: 'completed',
    printer_id: 2,
    filament_type: 'PLA',
    filament_color: '#00FF00',
    filament_used_grams: 45,
    actual_time_seconds: 21600,
    print_time_seconds: 20000,
    cost: 1.35,
    quantity: 1,
  },
];

const mockSettings = {
  currency: 'USD',
  check_updates: false,
  check_printer_firmware: false,
};

const mockFailureAnalysis = {
  period_days: 30,
  total_prints: 100,
  failed_prints: 5,
  failure_rate: 5.0,
  failures_by_reason: {
    'First layer adhesion': 3,
    'Filament runout': 2,
  },
  failures_by_filament: {
    'ABS': 3,
    'PLA': 2,
  },
  failures_by_printer: {
    '1': 2,
    '2': 3,
  },
  failures_by_hour: {},
  recent_failures: [],
  trend: [
    { week_start: '2024-01-01', total_prints: 50, failed_prints: 3, failure_rate: 6.0 },
    { week_start: '2024-01-08', total_prints: 50, failed_prints: 2, failure_rate: 5.0 },
  ],
};

describe('StatsPage', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/archives/stats', () => {
        return HttpResponse.json(mockStats);
      }),
      http.get('/api/v1/printers/', () => {
        return HttpResponse.json(mockPrinters);
      }),
      http.get('/api/v1/archives/slim', () => {
        return HttpResponse.json(mockArchives);
      }),
      http.get('/api/v1/settings/', () => {
        return HttpResponse.json(mockSettings);
      }),
      http.get('/api/v1/archives/analysis/failures', () => {
        return HttpResponse.json(mockFailureAnalysis);
      })
    );
  });

  describe('rendering', () => {
    it('renders the page title', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Statistics')).toBeInTheDocument();
      });
    });

    it('shows quick stats widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Quick Stats')).toBeInTheDocument();
      });
    });

    it('shows total prints stat', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Total Prints')).toBeInTheDocument();
        expect(screen.getByText('150')).toBeInTheDocument();
      });
    });

    it('shows print time stat', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Print Time')).toBeInTheDocument();
        expect(screen.getByText('500.5h')).toBeInTheDocument();
      });
    });

    it('shows filament used stat', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Filament Used')).toBeInTheDocument();
        expect(screen.getByText('5.5kg')).toBeInTheDocument();
      });
    });
  });

  describe('success rate', () => {
    it('shows success rate widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Success Rate')).toBeInTheDocument();
        // Success rate: 140 / 150 total = 93%
        expect(screen.getByText('93%')).toBeInTheDocument();
      });
    });

    it('excludes cancelled prints from the rate denominator and surfaces them in the breakdown (#1390)', async () => {
      // 40 completed, 20 failed (printer-detected), 40 user-cancelled out of
      // 100 total. The earlier fix divided by total_prints and reported 40%,
      // which conflated user intent with print quality — cancelling a roll
      // because you changed your mind shouldn't be counted against the
      // printer's success rate. New behaviour: gauge = 40 / (40 + 20) = 67%;
      // cancelled count still visible in the row breakdown so the missing
      // 40 prints don't silently disappear.
      server.use(
        http.get('/api/v1/archives/stats', () =>
          HttpResponse.json({
            ...mockStats,
            total_prints: 100,
            successful_prints: 40,
            failed_prints: 20,
            cancelled_prints: 35,
          }),
        ),
      );
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Success Rate')).toBeInTheDocument();
        expect(screen.getByText('67%')).toBeInTheDocument();
        // Cancelled count surfaces in the breakdown so the missing prints
        // aren't silently swallowed (was the original bug in #1390). Pick a
        // value distinct from successful_prints/failed_prints to keep the
        // getByText query unambiguous.
        expect(screen.getByText('Cancelled:')).toBeInTheDocument();
        expect(screen.getByText('35')).toBeInTheDocument();
      });
    });
  });

  describe('cost display', () => {
    it('writes the costs in the chosen number format (#4189)', async () => {
      setNumberFormat('comma');
      try {
        server.use(http.get('/api/v1/archives/stats', () => HttpResponse.json({ ...mockStats, total_cost: 12345.6 })));
        render(<StatsPage />);

        expect(await screen.findByText(/12\.345,60/)).toBeInTheDocument();
      } finally {
        setNumberFormat('system');
      }
    });

    it('shows filament cost', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Filament Cost')).toBeInTheDocument();
      });
    });

    it('shows energy cost', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Energy Cost')).toBeInTheDocument();
      });
    });

    it('shows printer wear cost once a printer has a rate (#694)', async () => {
      server.use(
        http.get('/api/v1/archives/stats', () => HttpResponse.json({ ...mockStats, total_wear_cost: 7.25 })),
      );
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Wear Cost')).toBeInTheDocument();
      });
      expect(screen.getByText(/7\.25/)).toBeInTheDocument();
    });

    it('leaves the wear tile out when no wear was recorded (#694)', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Energy Cost')).toBeInTheDocument();
      });
      expect(screen.queryByText('Wear Cost')).not.toBeInTheDocument();
    });
  });

  describe('print activity date range (#3695)', () => {
    const originalObserver = globalThis.ResizeObserver;

    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'] });
      vi.setSystemTime(new Date(2024, 2, 15, 12));
      // jsdom does not lay out the calendar. Report a width so it renders its cells.
      globalThis.ResizeObserver = class implements ResizeObserver {
        private callback: ResizeObserverCallback;
        constructor(callback: ResizeObserverCallback) { this.callback = callback; }
        disconnect() {}
        unobserve() {}
        observe(target: Element) {
          this.callback([{ target, contentRect: new DOMRect(0, 0, 800, 200) } as ResizeObserverEntry], this);
        }
      };
    });

    afterEach(() => {
      vi.mocked(localStorage.getItem).mockReset();
      globalThis.ResizeObserver = originalObserver;
      vi.useRealTimers();
    });

    function selectSavedRange(dateFrom?: string, dateTo?: string) {
      vi.mocked(localStorage.getItem).mockImplementation(key => key === 'bambusy-stats-timeframe'
        ? JSON.stringify({ preset: 'custom', dateFrom, dateTo }) : null);
    }

    function expectDailyBounds(first: Date, last: Date) {
      const cells = screen.getAllByTitle(/: \d+ prints?$/);
      const days = [];
      last.setHours(23, 59, 59);
      for (const day = new Date(first); day <= last; day.setDate(day.getDate() + 1)) {
        days.push(day.toLocaleDateString());
      }
      expect(cells.map(cell => cell.title.split(':')[0])).toEqual(days);
    }

    it('keeps the same print when the eighth day switches the calendar from hourly to daily', async () => {
      selectSavedRange('2024-01-01', '2024-01-07');
      const print = new Date(2024, 0, 1, 10);
      server.use(http.get('/api/v1/archives/slim', () =>
        HttpResponse.json([{ ...mockArchives[0], created_at: print.toISOString() }])
      ));
      const { container } = render(<StatsPage />);
      const day = print.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
      expect(await screen.findByTitle(`${day} 10am: 1 print`)).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Custom Range' }));
      fireEvent.change(container.querySelectorAll('input[type="date"]')[1], { target: { value: '2024-01-08' } });
      expect(await screen.findByTitle(`${print.toLocaleDateString()}: 1 print`)).toBeInTheDocument();
      expectDailyBounds(new Date(2023, 11, 31), new Date(2024, 0, 8));
    });

    it('shows the selected months through the last day, including leap day', async () => {
      selectSavedRange('2023-08-30', '2024-02-29');
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expectDailyBounds(new Date(2023, 7, 27), new Date(2024, 1, 29));
    });

    it('continues to today when only a start is selected', async () => {
      selectSavedRange('2024-01-01');
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expectDailyBounds(new Date(2023, 11, 31), new Date(2024, 2, 15));
    });

    it('ends the rolling window on the selected day when only an end is set', async () => {
      selectSavedRange(undefined, '2024-01-08');
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expectDailyBounds(new Date(2023, 6, 2), new Date(2024, 0, 8));
    });

    function monthLabels() {
      const calendar = screen.getAllByTitle(/: \d+ prints?$/)[0].closest('.overflow-x-auto') as HTMLElement;
      const row = calendar.querySelector('.grid') as HTMLElement;
      return Array.from(row.children).map(label => label.textContent);
    }

    it('labels only the months of the selected range, not the Sunday before it', async () => {
      // The first column starts on Sunday 31 December.
      selectSavedRange('2024-01-01', '2024-01-08');
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expect(monthLabels()).toEqual(['Jan']);
    });

    it('drops the label of a partial first month that shares a column with the next', async () => {
      // 30 January and 1 February fall in the same week.
      selectSavedRange('2024-01-30', '2024-03-31');
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expect(monthLabels()).toEqual(['Feb', 'Mar']);
    });

    it('shows the rolling six months through today for the default All Time widget', async () => {
      render(<StatsPage />);
      await screen.findAllByTitle(/: \d+ prints?$/);
      expectDailyBounds(new Date(2023, 8, 10), new Date(2024, 2, 15));
    });
  });

  describe('widgets', () => {
    it('shows time accuracy widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Time Accuracy')).toBeInTheDocument();
      });
    });

    it('shows print activity widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Print Activity')).toBeInTheDocument();
      });
    });

    it('shows failure analysis widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Failure Analysis')).toBeInTheDocument();
      });
    });

    it('translates camelCase failure-reason keys instead of rendering them raw (#1687 follow-up)', async () => {
      // The widget groups by the raw PrintLogEntry.failure_reason column.
      // The new editor stores camelCase keys (`filamentRunout`), so the widget
      // must translate them — otherwise users see the literal key text.
      server.use(
        http.get('/api/v1/archives/analysis/failures', () => {
          return HttpResponse.json({
            ...mockFailureAnalysis,
            failures_by_reason: { filamentRunout: 2, cloggedNozzle: 1 },
          });
        }),
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Filament runout')).toBeInTheDocument();
        expect(screen.getByText('Clogged nozzle')).toBeInTheDocument();
      });
      expect(screen.queryByText('filamentRunout')).not.toBeInTheDocument();
      expect(screen.queryByText('cloggedNozzle')).not.toBeInTheDocument();
    });

    it('renders legacy translated-text failure reasons unchanged (#1687 follow-up)', async () => {
      // Old rows from before the key/value migration stored the translated
      // text. The defaultValue fallback in the t() call must surface them
      // as-is rather than turning them into the literal key string.
      server.use(
        http.get('/api/v1/archives/analysis/failures', () => {
          return HttpResponse.json({
            ...mockFailureAnalysis,
            failures_by_reason: { 'Custom legacy reason': 4 },
          });
        }),
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Custom legacy reason')).toBeInTheDocument();
      });
    });

    it('shows printer stats widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Printer Stats')).toBeInTheDocument();
      });
    });

    it('shows filament trends widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Filament Trends')).toBeInTheDocument();
      });
    });

    it('shows records widget', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Records')).toBeInTheDocument();
      });
    });
  });

  describe('printer stats sub-cards', () => {
    it('shows prints by printer section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Prints by Printer')).toBeInTheDocument();
      });
    });

    it('shows print duration section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Print Duration')).toBeInTheDocument();
      });
    });

    it('shows print habits section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Print Habits')).toBeInTheDocument();
      });
    });

    it('shows print time of day section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Print Time of Day')).toBeInTheDocument();
      });
    });
  });

  describe('filament trends sub-cards', () => {
    it('shows by material section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('By Material')).toBeInTheDocument();
      });
    });

    it('shows success by material section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Success by Material')).toBeInTheDocument();
      });
    });

    it('shows color distribution section', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Color Distribution')).toBeInTheDocument();
      });
    });
  });

  describe('records widget', () => {
    it('shows longest print record', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Longest Print')).toBeInTheDocument();
      });
    });

    it('Longest Print excludes failed prints (#1390)', async () => {
      // After slim started populating actual_time_seconds for non-completed
      // rows (so Printer Stats By Time would match Quick Stats), a failed
      // print's elapsed duration could outrank successful prints in the
      // Records widget. RecordsWidget gates "Longest Print" on
      // status === 'completed' to preserve the pre-fix semantic.
      server.use(
        http.get('/api/v1/archives/slim', () =>
          HttpResponse.json([
            {
              id: 10, created_at: '2024-02-01T10:00:00Z',
              started_at: '2024-02-01T10:00:00Z', completed_at: null,
              print_name: 'Aborted 25h Marathon', status: 'failed',
              printer_id: 1, filament_type: 'PLA', filament_color: '#000000',
              filament_used_grams: 50, actual_time_seconds: 90000,
              print_time_seconds: 86400, cost: 1.50, quantity: 1,
            },
            {
              id: 11, created_at: '2024-02-02T10:00:00Z',
              started_at: '2024-02-02T10:00:00Z',
              completed_at: '2024-02-02T18:00:00Z',
              print_name: 'Successful 8h Print', status: 'completed',
              printer_id: 1, filament_type: 'PLA', filament_color: '#FF0000',
              filament_used_grams: 80, actual_time_seconds: 28800,
              print_time_seconds: 27000, cost: 2.40, quantity: 1,
            },
          ]),
        ),
      );
      render(<StatsPage />);

      // Wait for the records widget itself to render.
      await waitFor(() => {
        expect(screen.getByText('Longest Print')).toBeInTheDocument();
      });
      // The failed 25h print must not surface as any record — its presence
      // anywhere here would mean the status gate regressed.
      expect(screen.queryByText('Aborted 25h Marathon')).not.toBeInTheDocument();
      // The completed 8h print is the only candidate left, so it wins.
      expect(screen.getAllByText('Successful 8h Print').length).toBeGreaterThan(0);
    });

    it('shows heaviest print record', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Heaviest Print')).toBeInTheDocument();
      });
    });

    it('shows most expensive record', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Most Expensive')).toBeInTheDocument();
      });
    });

    it('Most Expensive includes per-print energy cost (#1432)', async () => {
      // Cheap filament + expensive heated-chamber print must outrank a
      // pricier-filament print once measured energy cost is added in.
      server.use(
        http.get('/api/v1/archives/slim', () =>
          HttpResponse.json([
            {
              id: 20, created_at: '2024-03-01T10:00:00Z',
              started_at: '2024-03-01T10:00:00Z',
              completed_at: '2024-03-01T14:00:00Z',
              print_name: 'PLA Filament Heavy', status: 'completed',
              printer_id: 1, filament_type: 'PLA', filament_color: '#00FF00',
              filament_used_grams: 200, actual_time_seconds: 14400,
              print_time_seconds: 14000, cost: 5.00,
              energy_kwh: null, energy_cost: null, quantity: 1,
            },
            {
              id: 21, created_at: '2024-03-02T10:00:00Z',
              started_at: '2024-03-02T10:00:00Z',
              completed_at: '2024-03-02T20:00:00Z',
              print_name: 'ABS Energy Hog', status: 'completed',
              printer_id: 1, filament_type: 'ABS', filament_color: '#FF0000',
              filament_used_grams: 100, actual_time_seconds: 36000,
              print_time_seconds: 35000, cost: 4.00,
              energy_kwh: 8.5, energy_cost: 2.55, quantity: 1,
            },
          ]),
        ),
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Most Expensive')).toBeInTheDocument();
      });
      // 4.00 + 2.55 = 6.55 beats 5.00 flat
      expect(screen.getByText('$6.55')).toBeInTheDocument();
      expect(screen.getAllByText('ABS Energy Hog').length).toBeGreaterThan(0);
    });

    it('shows success streak record', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Success Streak')).toBeInTheDocument();
      });
    });
  });

  describe('export', () => {
    it('has export button', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Export Stats')).toBeInTheDocument();
      });
    });
  });

  describe('recalculate costs', () => {
    it('has recalculate costs button', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Recalculate Costs')).toBeInTheDocument();
      });
    });

    it('says when Spoolman could not be reached for its prices (#3414)', async () => {
      server.use(
        http.post('/api/v1/archives/recalculate-costs', () =>
          HttpResponse.json({ message: '', updated: 2, preserved: 0, usage_repriced: 3, spoolman_unreachable: 4 })
        )
      );
      render(<StatsPage />);
      const button = await screen.findByText('Recalculate Costs');

      button.click();

      expect(
        await screen.findByText('Spoolman could not be reached: 4 usage records of its spools kept their old price')
      ).toBeInTheDocument();
    });
  });

  describe('user filter', () => {
    it('does not show user filter dropdown when auth is disabled', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Quick Stats')).toBeInTheDocument();
      });

      // Auth is disabled in our test setup (default), so user filter should not appear
      // The filter requires authEnabled && hasPermission('stats:filter_by_user')
      expect(screen.queryByText('All Users')).not.toBeInTheDocument();
    });
  });

  describe('energy warming-up indicator (#941)', () => {
    it('does not show a warning icon when energy data is available', async () => {
      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Energy Used')).toBeInTheDocument();
      });

      const energyLabel = screen.getByText('Energy Used').closest('div');
      expect(energyLabel?.querySelector('svg[aria-label]')).toBeNull();
    });

    it('shows a warning icon with tooltip next to energy stats when warming up', async () => {
      server.use(
        http.get('/api/v1/archives/stats', () => {
          return HttpResponse.json({ ...mockStats, energy_data_warming_up: true });
        })
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Energy Used')).toBeInTheDocument();
      });

      // Both Energy Used and Energy Cost labels get a warning icon with the
      // tooltip accessible via aria-label.
      const icons = await screen.findAllByLabelText(/still collecting hourly snapshots/i);
      expect(icons.length).toBe(2);
    });

    it('does not decorate other stats with the energy warming-up warning', async () => {
      server.use(
        http.get('/api/v1/archives/stats', () => {
          return HttpResponse.json({ ...mockStats, energy_data_warming_up: true });
        })
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Total Prints')).toBeInTheDocument();
      });

      const totalPrints = screen.getByText('Total Prints').closest('div');
      expect(totalPrints?.querySelector('svg[aria-label]')).toBeNull();
      const printTime = screen.getByText('Print Time').closest('div');
      expect(printTime?.querySelector('svg[aria-label]')).toBeNull();
    });
  });

  describe('deleted printers (#2873)', () => {
    // The per-printer breakdown only renders at half width, and the dashboard
    // reads its sizes back from localStorage.
    const halfWidthSuccessRate = JSON.stringify({
      order: ['success-rate'],
      hidden: [],
      sizes: { 'success-rate': 2 },
    });

    afterEach(() => {
      vi.mocked(localStorage.getItem).mockReset();
    });

    it('labels history from a deleted printer with the name it ran under', async () => {
      vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
        key === 'bambusy-dashboard-layout-v2' ? halfWidthSuccessRate : null
      );
      server.use(
        http.get('/api/v1/archives/stats', () =>
          HttpResponse.json({
            ...mockStats,
            // Printer 7 was deleted with its prints kept, so it is missing from
            // /printers and used to show as "Printer 7".
            prints_by_printer: { '1': 100, '7': 12 },
            printer_names: { '1': 'Name At The Time', '7': 'Ultron' },
          })
        )
      );

      render(<StatsPage />);

      await waitFor(() => {
        expect(screen.getByText('Ultron')).toBeInTheDocument();
      });
      expect(screen.queryByText('Printer 7')).not.toBeInTheDocument();
      // A printer that still exists is named from the live record instead, so a
      // rename shows up without waiting for the next print.
      expect(screen.getAllByText('X1 Carbon').length).toBeGreaterThan(0);
      expect(screen.queryByText('Name At The Time')).not.toBeInTheDocument();
    });
  });
});
