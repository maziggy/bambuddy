/**
 * Print time on queued jobs with alternatives, and the "Print time" sort (#3823).
 *
 * A job queued with alternatives has no file until a printer picks one of its
 * versions. The backend reports the longest version's time as the job's time;
 * the row says "up to" when the versions differ and lists each model's time in
 * a tooltip. The new sort orders pending jobs by print time, jobs without one
 * last in either direction.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { QueuePage } from '../../pages/QueuePage';

const base = {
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
};

const variant = (model: string, filename: string, seconds: number | null) => ({
  library_file_id: model === 'H2D' ? 21 : 22,
  filename,
  target_model: model,
  position: model === 'H2D' ? 0 : 1,
  clears_plate: false,
  print_time_seconds: seconds,
});

/** A job with alternatives, before a printer has picked one. */
const alternativesJob = (id: number, name: string, h2d: number | null, x1c: number | null, position: number) => ({
  ...base,
  id,
  position,
  printer_id: null,
  archive_id: null,
  library_file_id: null,
  target_model: 'H2D',
  archive_name: null,
  library_file_name: null,
  print_time_seconds: Math.max(h2d ?? 0, x1c ?? 0) || null,
  variants: [variant('H2D', `${name}-h2d.gcode.3mf`, h2d), variant('X1C', `${name}-x1c.gcode.3mf`, x1c)],
});

const archiveJob = (id: number, name: string, seconds: number | null, position: number) => ({
  ...base,
  id,
  position,
  printer_id: 1,
  printer_name: 'X1C-1',
  archive_id: id,
  archive_name: name,
  print_time_seconds: seconds,
});

function serve(items: unknown[]) {
  server.use(
    http.get('/api/v1/queue/', ({ request }) => {
      const status = new URL(request.url).searchParams.get('status');
      const wanted = status ? status.split(',') : null;
      return HttpResponse.json(
        wanted ? (items as Array<{ status: string }>).filter((i) => wanted.includes(i.status)) : items,
      );
    }),
    http.get('/api/v1/queue/history', () => HttpResponse.json({ items: [], total: 0, locations: [] })),
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([
        { id: 1, name: 'X1C-1', model: 'X1C', ip_address: '10.0.0.1', enabled: true, created_at: '2024-01-01T00:00:00Z' },
      ]),
    ),
  );
}

/** The pending jobs' names, top to bottom (the alternatives job is named after its first version). */
async function pendingNames(): Promise<string[]> {
  const labels: Array<[string, HTMLElement]> = [
    ['Long', await screen.findByText('Long')],
    ['No time', await screen.findByText('No time')],
    ['Short', await screen.findByText('Short')],
    ['Plate A', await screen.findByText(/^plate a-h2d\.gcode\.3mf/)],
  ];
  return labels
    .sort(([, a], [, b]) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1))
    .map(([name]) => name);
}

describe('QueuePage print time of jobs with alternatives', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => {
      if (key === 'queue.viewMode') return 'list';
      return null;
    });
  });

  it('says "up to" the longest version and lists each model in the tooltip', async () => {
    serve([alternativesJob(1, 'bracket', 32700, 10800, 1)]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent('up to 9h 5m');
    expect(time.getAttribute('title')).toBe('Print time per printer model\nH2D: 9h 5m\nX1C: 3h 0m');
  });

  it('shows a plain time when every version takes as long', async () => {
    serve([alternativesJob(1, 'bracket', 10800, 10800, 1)]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent(/^3h 0m$/);
    expect(time.getAttribute('title')).toContain('H2D: 3h 0m');
  });

  it('says "up to" when a version has no time, which may run longer', async () => {
    serve([alternativesJob(1, 'bracket', null, 10800, 1)]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent('up to 3h 0m');
    expect(time.getAttribute('title')).toContain('H2D: —');
  });

  it('still says "up to" while a checked version\'s file is on a job no printer has taken', async () => {
    // The scheduler writes each version it checks onto the row, and a job
    // that does not start keeps it; the backend still reports the longest.
    serve([
      {
        ...alternativesJob(1, 'bracket', 32700, 10800, 1),
        library_file_id: 21,
        library_file_name: 'bracket-h2d.gcode.3mf',
      },
    ]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent('up to 9h 5m');
    expect(time.getAttribute('title')).toBe('Print time per printer model\nH2D: 9h 5m\nX1C: 3h 0m');
  });

  it('shows the taken version\'s time once a printer took one', async () => {
    serve([
      {
        ...alternativesJob(1, 'bracket', 32700, 10800, 1),
        printer_id: 1,
        printer_name: 'X1C-1',
        library_file_id: 22,
        library_file_name: 'bracket-x1c.gcode.3mf',
        print_time_seconds: 10800,
      },
    ]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent(/^3h 0m$/);
    expect(time).not.toHaveAttribute('title');
  });

  it('leaves an ordinary job as it was', async () => {
    serve([archiveJob(1, 'Short', 3600, 1)]);
    render(<QueuePage />);

    const time = await screen.findByTestId('queue-item-print-time');
    expect(time).toHaveTextContent(/^1h 0m$/);
    expect(time).not.toHaveAttribute('title');
  });

  it('counts the job in the queue total', async () => {
    serve([alternativesJob(1, 'bracket', 32700, 10800, 1), archiveJob(2, 'Short', 3600, 2)]);
    render(<QueuePage />);

    const label = await screen.findByText('Total Queue Time');
    await waitFor(() => expect(within(label.parentElement!).getByText('10h 5m')).toBeInTheDocument());
  });
});

describe('QueuePage "Print time" sort', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => {
      if (key === 'queue.viewMode') return 'list';
      return null;
    });
    // Queue order is not print-time order, and the job without a time sits in the middle.
    serve([
      archiveJob(1, 'Long', 36000, 1),
      archiveJob(2, 'No time', null, 2),
      archiveJob(3, 'Short', 3600, 3),
      alternativesJob(4, 'plate a', 32700, 10800, 4),
    ]);
  });

  it('is offered next to the schedule sort, which stays', async () => {
    render(<QueuePage />);
    const select = await screen.findByDisplayValue('Sort by Position');
    const options = within(select).getAllByRole('option').map((o) => o.textContent);
    expect(options).toContain('Sort by Schedule');
    expect(options).toContain('Sort by Print Time');
  });

  it('puts the shortest first, the longest first when flipped, and jobs without a time last either way', async () => {
    const user = userEvent.setup();
    render(<QueuePage />);
    await user.selectOptions(await screen.findByDisplayValue('Sort by Position'), 'printTime');

    await waitFor(async () => expect(await pendingNames()).toEqual(['Short', 'Plate A', 'Long', 'No time']));

    await user.click(screen.getByTitle('Ascending'));
    await waitFor(async () => expect(await pendingNames()).toEqual(['Long', 'Plate A', 'Short', 'No time']));
  });
});
