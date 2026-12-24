/**
 * The build plate requirement in the print dialog (#1306): what is sent has to
 * be what the picker shows, in every mode the dialog has.
 */

import type { ComponentProps } from 'react';
import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintModal } from '../../components/PrintModal';

type Body = Record<string, unknown>;
let posted: Body[];
let patched: Body[];

const plate = (index: number, bed_type: string) => ({
  index, name: `Plate ${index}`, objects: [], has_thumbnail: false, thumbnail_url: null,
  print_time_seconds: 60, filament_used_grams: 1, filaments: [], bed_type,
});

const item = {
  id: 9, printer_id: 1, archive_id: 1, position: 1, scheduled_time: null, require_previous_success: false,
  auto_off_after: false, gcode_injection: false, manual_start: false, ams_mapping: null, plate_id: 1,
  bed_levelling: true, flow_cali: false, vibration_cali: true, layer_inspect: false, timelapse: false,
  use_ams: true, status: 'pending', started_at: null, completed_at: null, error_message: null,
  created_at: '2024-01-01T00:00:00Z', archive_name: 'Job', archive_thumbnail: null,
  printer_name: 'Printer A', print_time_seconds: 3600, batch_id: null, batch_name: null,
};

const picker = () => screen.findByLabelText('Build plate');

function renderEdit(over: Body = {}) {
  render(
    <PrintModal
      mode="edit-queue-item"
      archiveId={1}
      archiveName="Job"
      queueItem={{ ...item, ...over } as never}
      onClose={() => {}}
    />,
  );
}

describe('PrintModal build plate (#1306)', () => {
  beforeEach(() => {
    posted = [];
    patched = [];
    const printer = (id: number, name: string) => ({
      id, name, model: 'X1C', ip_address: `192.0.2.${id}`, enabled: true, is_active: true,
    });
    const plates = [plate(1, 'High Temp Plate'), plate(2, 'Textured PEI Plate')];
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json({ build_plate_tracking_enabled: true })),
      http.get('/api/v1/build-plates', () =>
        HttpResponse.json({
          types: [
            { key: 'smooth_pei', label: 'Smooth PEI Plate', owned: true, installed_on: [], waiting_jobs: 0 },
            { key: 'textured_pei', label: 'Textured PEI Plate', owned: true, installed_on: [], waiting_jobs: 0 },
          ],
          patterns: [
            { base_type: 'smooth_pei', name: 'Carbon Fiber', label: 'Smooth PEI Plate · Carbon Fiber', installed_on: [], waiting_jobs: 0 },
          ],
          pattern_suggestions: [],
        }),
      ),
      http.get('/api/v1/printers/', () => HttpResponse.json([printer(1, 'Printer A'), printer(2, 'Printer B')])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
      http.get('/api/v1/archives/:id', () => HttpResponse.json({ id: 1, sliced_for_model: null })),
      http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: true, plates })),
      http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.get('/api/v1/library/files/:id', ({ params }) =>
        HttpResponse.json({ id: Number(params.id), filename: 'x.gcode.3mf', file_type: 'gcode.3mf', sliced_for_model: 'X1C' }),
      ),
      http.get('/api/v1/library/files/:id/plates', ({ params }) =>
        HttpResponse.json({ file_id: Number(params.id), filename: 'x', plates: [plates[0]], is_multi_plate: false }),
      ),
      http.get('/api/v1/library/files/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
      http.post('/api/v1/queue/', async ({ request }) => {
        posted.push((await request.json()) as Body);
        return HttpResponse.json({ id: 10, status: 'pending' });
      }),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patched.push((await request.json()) as Body);
        return HttpResponse.json({ id: 9, status: 'pending' });
      }),
    );
  });

  it.each([
    ['any plate', { required_plate_type: 'any' }, 'any', { required_plate_type: 'any' }],
    [
      'a pattern',
      { required_plate_type: 'smooth_pei', required_plate_pattern: 'Carbon Fiber' },
      'pattern:Carbon Fiber',
      { required_plate_type: 'smooth_pei', required_plate_pattern: 'Carbon Fiber' },
    ],
  ])('gives a printer added while editing the same choice: %s', async (_name, stored, shown, sent) => {
    const user = userEvent.setup();
    renderEdit(stored);
    await waitFor(async () => expect(await picker()).toHaveValue(shown));

    await user.click(await screen.findByText('Printer B'));
    await user.click(screen.getByRole('button', { name: /save/i }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject(sent);
    // The edited job itself was not touched, so its stored constraint stands.
    expect(patched[0]).not.toHaveProperty('required_plate_type');
  });

  it('keeps "any plate" when the job moves to another plate of the file', async () => {
    const user = userEvent.setup();
    renderEdit({ required_plate_type: 'any' });
    await waitFor(async () => expect(await picker()).toHaveValue('any'));

    await user.click(await screen.findByText('Plate 2'));
    expect(await picker()).toHaveValue('any');
    await user.click(screen.getByRole('button', { name: /save/i }));

    // The server would otherwise read the new plate's type from the file.
    await waitFor(() => expect(patched).toHaveLength(1));
    expect(patched[0]).toMatchObject({ plate_id: 2, required_plate_type: 'any' });
  });

  const twoFiles = [
    { id: 11, filename: 'a.gcode.3mf', sliced_for_model: 'X1C' },
    { id: 12, filename: 'b.gcode.3mf', sliced_for_model: 'X1C' },
  ];

  it('offers no choice for separate jobs, which would not be sent', async () => {
    const props: Partial<ComponentProps<typeof PrintModal>> = { separateJobsAllowed: true };
    render(
      <PrintModal mode="create" libraryFileId={11} variantFiles={twoFiles} archiveName="parts" onClose={() => {}} {...props} />,
    );
    await screen.findByText('Printer A');
    await new Promise((r) => setTimeout(r, 200));
    expect(screen.queryByLabelText('Build plate')).not.toBeInTheDocument();
  });

  it('offers no choice for a job with printer alternatives, which each keep their own', async () => {
    renderEdit({
      required_plate_type: 'any',
      variants: [
        { library_file_id: 5, filename: 'a.gcode.3mf', target_model: 'X1C' },
        { library_file_id: 6, filename: 'b.gcode.3mf', target_model: 'P1S' },
      ],
    });
    await screen.findByRole('button', { name: /save/i });
    await new Promise((r) => setTimeout(r, 200));
    expect(screen.queryByLabelText('Build plate')).not.toBeInTheDocument();
  });

  it("names a file's High Temp Plate as Smooth PEI, like the settings do", async () => {
    renderEdit({ required_plate_type: 'smooth_pei' });
    await waitFor(async () => expect(((await picker()) as HTMLSelectElement).options[0].text).toBe('Any Smooth PEI Plate'));
    expect(screen.queryByText(/High Temp/)).not.toBeInTheDocument();
  });
});
