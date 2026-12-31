/**
 * Tests for the PrinterQueueWidget component.
 *
 * This is a compact widget that shows "Next in queue" with the first pending
 * item's name and a "+N" badge if there are more items. Returns null when empty.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { PrinterQueueWidget } from '../../components/PrinterQueueWidget';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const mockQueueItems = [
  {
    id: 1,
    printer_id: 1,
    archive_id: 1,
    position: 1,
    status: 'pending',
    archive_name: 'First Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 3600,
    scheduled_time: null,
  },
  {
    id: 2,
    printer_id: 1,
    archive_id: 2,
    position: 2,
    status: 'pending',
    archive_name: 'Second Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 7200,
    scheduled_time: null,
  },
];

describe('PrinterQueueWidget', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/queue/', ({ request }) => {
        const url = new URL(request.url);
        const printerId = url.searchParams.get('printer_id');
        if (printerId === '1') {
          return HttpResponse.json(mockQueueItems);
        }
        return HttpResponse.json([]);
      })
    );
  });

  describe('rendering', () => {
    it('shows next in queue label', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Next in queue')).toBeInTheDocument();
      });
    });

    it('shows first pending item name', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });
    });

    it('shows additional items badge when multiple pending', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        // Shows "+1" badge since there are 2 items
        expect(screen.getByText('+1')).toBeInTheDocument();
      });
    });

    it('shows Waiting for unscheduled items', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Waiting')).toBeInTheDocument();
      });
    });
  });

  describe('empty state', () => {
    it('renders nothing when no pending items', async () => {
      const { container } = render(<PrinterQueueWidget printerId={999} />);

      // Wait for query to resolve
      await waitFor(() => {
        // Widget returns null when empty, so container should have no visible widget
        expect(container.querySelector('a[href="/queue"]')).not.toBeInTheDocument();
      });
    });
  });

  describe('single item', () => {
    it('does not show badge when only one item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([mockQueueItems[0]]);
        })
      );

      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });

      // Should not have a "+N" badge
      expect(screen.queryByText(/^\+\d+$/)).not.toBeInTheDocument();
    });
  });

  describe('link behavior', () => {
    it('links to queue page', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        const link = screen.getByRole('link');
        expect(link).toHaveAttribute('href', '/queue');
      });
    });
  });

  describe('a job with alternatives (#3815)', () => {
    const job = {
      id: 7,
      printer_id: null,
      target_model: 'H3C',
      position: 1,
      status: 'pending',
      archive_name: 'Bracket',
      scheduled_time: null,
      required_filament_types: null,
      filament_overrides: null,
      variants: [
        { library_file_id: 1, filename: 'b_h3c.3mf', target_model: 'H3C', position: 0, clears_plate: false },
        { library_file_id: 2, filename: 'b_h2d.3mf', target_model: 'H2D', position: 1, clears_plate: false },
      ],
    };

    beforeEach(() => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([job])));
    });

    it('marks it as an alternative on a printer of the second model', async () => {
      render(<PrinterQueueWidget printerId={2} printerModel="H2D" />);
      expect(await screen.findByText('Alternative')).toBeInTheDocument();
      expect(screen.getByTitle(/First choice is H3C/)).toBeInTheDocument();
    });

    it('does not mark it on a printer of the first model', async () => {
      render(<PrinterQueueWidget printerId={1} printerModel="H3C" />);
      expect(await screen.findByText('Next in queue')).toBeInTheDocument();
      expect(screen.queryByText('Alternative')).not.toBeInTheDocument();
    });
  });
});

describe('PrinterQueueWidget — approved colours (#3721)', () => {
  it('shows the job on a printer with only its second colour loaded, not on one with neither', async () => {
    server.use(
      http.get('/api/v1/queue/', () =>
        HttpResponse.json([
          {
            ...mockQueueItems[0],
            printer_id: null,
            target_model: 'X1C',
            filament_overrides: [
              { slot_id: 1, type: 'PLA', color: '#FFFFFF', force_color_match: true, alt_colors: [{ color: '#8E9089' }] },
            ],
          },
        ]),
      ),
    );
    const widget = (color: string) => (
      <PrinterQueueWidget
        printerId={1}
        printerModel="X1C"
        loadedFilamentTypes={new Set(['PLA'])}
        loadedFilaments={new Set([`PLA:${color}`])}
        loadedVariants={new Set([`PLA:${color}:GFA00`])}
      />
    );
    const { rerender } = render(widget('8e9089'));
    expect(await screen.findByText('First Print')).toBeInTheDocument();
    rerender(widget('000000'));
    await waitFor(() => expect(screen.queryByText('First Print')).not.toBeInTheDocument());
  });
});
