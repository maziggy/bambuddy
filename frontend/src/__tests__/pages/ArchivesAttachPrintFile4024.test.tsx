/**
 * An archive recorded without its print file offers "Attach Print File" (#4024).
 * The upload goes to that archive's print-file endpoint; an archive that has
 * its file offers nothing of the kind.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ArchivesPage } from '../../pages/ArchivesPage';
import { setAuthToken } from '../../api/client';

const archive = (over: Record<string, unknown>) => ({
  id: 1,
  filename: 'a.gcode.3mf',
  file_path: 'archives/1/a.gcode.3mf',
  print_name: 'Archive',
  printer_id: 1,
  printer_name: 'P2S',
  print_time_seconds: 3600,
  filament_used_grams: 10,
  status: 'completed',
  started_at: '2024-01-01T10:00:00Z',
  completed_at: '2024-01-01T11:00:00Z',
  thumbnail_path: null,
  notes: null,
  project_id: null,
  print_count: 1,
  tags: '',
  created_at: '2024-01-01T09:00:00Z',
  updated_at: '2024-01-01T11:00:00Z',
  has_f3d: false,
  is_favorite: false,
  ...over,
});

const ARCHIVES = [
  archive({ id: 11, print_name: 'Lamps', file_path: '', filename: '/data/Metadata/plate_2.gcode', created_at: '2024-01-03T09:00:00Z' }),
  archive({ id: 12, print_name: 'Benchy', created_at: '2024-01-02T09:00:00Z' }),
];

let posted: { path: string; hasFile: boolean }[];

beforeEach(() => {
  posted = [];
  setAuthToken(null);
  vi.mocked(localStorage.getItem).mockImplementation(() => null);
  server.use(
    http.get('*/api/v1/archives/', () => HttpResponse.json(ARCHIVES)),
    http.get('*/api/v1/archives/stats', () =>
      HttpResponse.json({ total_archives: 2, total_print_time_seconds: 0, total_filament_grams: 0, prints_this_week: 0, prints_this_month: 0 }),
    ),
    http.get('*/api/v1/archives/tags', () => HttpResponse.json([])),
    http.get('*/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'P2S' }])),
    http.get('*/api/v1/projects/', () => HttpResponse.json([])),
    http.post('*/api/v1/archives/:id/print-file', async ({ request }) => {
      const form = await request.formData();
      const file = form.get('file');
      // The test environment does not keep the file's name, only its body.
      posted.push({ path: new URL(request.url).pathname, hasFile: !!file && typeof file === 'object' });
      return HttpResponse.json({ status: 'attached', print_name: 'Lamps', plate_id: 2 });
    }),
  );
});

afterEach(() => {
  setAuthToken(null);
});

async function openMenu(id: number) {
  await screen.findByText('Lamps');
  const card = document.querySelector<HTMLElement>(`[data-archive-id="${id}"]`);
  expect(card).not.toBeNull();
  fireEvent.contextMenu(card!);
}

describe('Attach Print File (#4024)', () => {
  it('is offered for an archive without its file and uploads to it', async () => {
    render(<ArchivesPage />);
    await openMenu(11);
    expect(await screen.findByRole('button', { name: 'Attach Print File' })).toBeInTheDocument();

    const inputs = screen.getAllByTestId('attach-print-file-input');
    expect(inputs).toHaveLength(1);
    const file = new File(['zip'], 'Hp+&+Mana+potion+Lamps.gcode.3mf');
    fireEvent.change(inputs[0], { target: { files: [file] } });

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({ path: '/api/v1/archives/11/print-file', hasFile: true });
    expect(await screen.findByText('Print file attached')).toBeInTheDocument();
  });

  it('is not offered for an archive that has its file', async () => {
    render(<ArchivesPage />);
    await openMenu(12);

    await screen.findByRole('button', { name: 'Upload Source 3MF' });
    expect(screen.queryByRole('button', { name: 'Attach Print File' })).toBeNull();
  });
});
