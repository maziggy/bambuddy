/**
 * "External spool only" in the PrintModal (#4128).
 *
 * Seeded from the file and sent like "Clears plate automatically"; on top of
 * that the dialog maps, and offers, the external spool alone.
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

import { render } from '../utils';
import { server } from '../mocks/server';
import { PrintModal } from '../../components/PrintModal';

type Body = Record<string, unknown>;
let posted: Body[];

const tray = (id: number, type: string) => ({ id, tray_type: type, tray_color: 'FF0000FF', tray_info_idx: '' });

function mockBackend(external_spool_only: boolean) {
  server.use(
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([{ id: 1, name: 'P1S', model: 'P1S', ip_address: '192.168.1.5', enabled: true, is_active: true }]),
    ),
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({
        connected: true, state: 'IDLE', ams: [{ id: 0, tray: [tray(0, 'PETG')] }], vt_tray: [tray(254, 'PETG')],
      }),
    ),
    http.get('/api/v1/settings/', () => HttpResponse.json({})),
    http.get('/api/v1/library/files/:id', ({ params }) =>
      HttpResponse.json({
        id: Number(params.id), filename: 'gasket.gcode.3mf', file_type: 'gcode.3mf', sliced_for_model: 'P1S',
        clears_plate: false, external_spool_only,
      }),
    ),
    http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
    http.get('/api/v1/library/files/:id/filament-requirements', () =>
      HttpResponse.json({ filaments: [{ slot_id: 1, type: 'PETG', color: '#FF0000', used_grams: 5 }] }),
    ),
    http.post('/api/v1/queue/', async ({ request }) => {
      posted.push((await request.json()) as Body);
      return HttpResponse.json({ id: 1, status: 'pending' });
    }),
  );
}

const pill = () => screen.getByRole('button', { name: 'External spool only' });
const open = () =>
  render(<PrintModal mode="create" archiveName="Gasket" libraryFileId={5} initialSelectedPrinterIds={[1]} onClose={() => {}} />);

async function submit() {
  const button = document.querySelector('button[type="submit"]') as HTMLButtonElement;
  await waitFor(() => expect(button).toBeEnabled());
  await userEvent.click(button);
  await waitFor(() => expect(posted).toHaveLength(1));
  return posted[0];
}

describe('PrintModal "External spool only" (#4128)', () => {
  beforeEach(() => {
    posted = [];
  });

  it('starts with the flag of the file and maps the external spool', async () => {
    mockBackend(true);
    open();
    await waitFor(() => expect(pill()).toHaveAttribute('aria-pressed', 'true'));
    await screen.findAllByText('PETG', { exact: false });
    expect(await submit()).toMatchObject({ external_spool_only: true, ams_mapping: [254] });
  });

  it('maps the AMS again once switched off, and the external spool once switched on', async () => {
    mockBackend(true);
    open();
    await waitFor(() => expect(pill()).toHaveAttribute('aria-pressed', 'true'));
    await userEvent.click(pill());
    await userEvent.click(pill());
    await userEvent.click(pill());
    expect(pill()).toHaveAttribute('aria-pressed', 'false');
    expect(await submit()).toMatchObject({ external_spool_only: false, ams_mapping: [0] });
  });

  it('sends false for a file without the flag', async () => {
    mockBackend(false);
    open();
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(await submit()).toMatchObject({ external_spool_only: false, ams_mapping: [0] });
  });
});
