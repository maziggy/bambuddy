/**
 * A job that may also run on more models names all of them on the queue page
 * (#2590), not only its target model.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { QueuePage } from '../../pages/QueuePage';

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
  printer_id: null,
  archive_id: 1,
  archive_name: 'Bracket',
  target_model: 'X1C',
  extra_target_models: ['P1S'],
  target_location: null,
  print_time_seconds: 3600,
};

describe('QueuePage: a job for several models (#2590)', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'queue.viewMode' ? 'list' : null));
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json([job])),
      http.get('/api/v1/queue/history', () => HttpResponse.json({ items: [], total: 0, locations: [] })),
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
    );
  });

  it('names every model the job may run on', async () => {
    render(<QueuePage />);

    expect(await screen.findByText('Any X1C / P1S')).toBeInTheDocument();
  });
});
