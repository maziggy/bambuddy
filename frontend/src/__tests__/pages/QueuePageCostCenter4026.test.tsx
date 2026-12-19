/**
 * The queue shows the cost center a job is billed to (#4026).
 *
 * Editing a job used to move it to the editor's own center unnoticed: the
 * queue showed no center at all. With billing on, a job's row and its
 * history card name the center beside who added it.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render as renderBare, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { QueuePage } from '../../pages/QueuePage';
import { CompactHistoryRow } from '../../components/CompactHistoryRow';
import type { PrintQueueItem } from '../../api/client';

const job = {
  id: 1,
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
  archive_thumbnail: null,
  printer_id: 1,
  printer_name: 'X1C-1',
  archive_id: 1,
  archive_name: 'Bracket',
  created_by_id: 2,
  created_by_username: 'owner',
  cost_center_id: 5,
  cost_center_name: 'Workshop',
};

function serve(billingEnabled: boolean) {
  server.use(
    http.get('/api/v1/settings/', () =>
      HttpResponse.json({ currency: 'USD', default_filament_cost: 25, billing_enabled: billingEnabled }),
    ),
    http.get('/api/v1/queue/', ({ request }) => {
      const status = new URL(request.url).searchParams.get('status');
      return HttpResponse.json(!status || status.split(',').includes('pending') ? [job] : []);
    }),
    http.get('/api/v1/queue/history', () => HttpResponse.json({ items: [], total: 0, locations: [] })),
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([
        { id: 1, name: 'X1C-1', model: 'X1C', ip_address: '10.0.0.1', enabled: true, created_at: '2024-01-01T00:00:00Z' },
      ]),
    ),
  );
}

describe('QueuePage cost center of a job', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => {
      if (key === 'queue.viewMode') return 'list';
      return null;
    });
  });

  it('names the center beside the owner with billing on', async () => {
    serve(true);
    render(<QueuePage />);

    const center = await screen.findByTestId('queue-item-cost-center');
    expect(center).toHaveTextContent('Workshop');
    expect(center).toHaveAttribute('title', 'Cost center: Workshop');
  });

  it('shows no center with billing off', async () => {
    serve(false);
    render(<QueuePage />);

    await screen.findByText('Bracket');
    expect(screen.queryByTestId('queue-item-cost-center')).toBeNull();
  });
});

describe('history card cost center', () => {
  const done = { ...job, status: 'completed', completed_at: '2024-01-01T01:00:00Z' } as unknown as PrintQueueItem;

  function renderRow(billingEnabled: boolean) {
    renderBare(
      <CompactHistoryRow
        item={done}
        onRequeue={() => {}}
        onRemove={() => {}}
        hasPermission={() => true}
        canModify={() => true}
        billingEnabled={billingEnabled}
        t={(key: string, options?: Record<string, unknown>) => (options?.name ? `${key}:${options.name}` : key)}
      />,
    );
  }

  it('names the center with billing on', () => {
    renderRow(true);
    expect(screen.getByTestId('history-item-cost-center')).toHaveTextContent('Workshop');
  });

  it('shows no center with billing off', () => {
    renderRow(false);
    expect(screen.queryByTestId('history-item-cost-center')).toBeNull();
  });
});
