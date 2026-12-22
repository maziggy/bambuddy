/**
 * The Slice dialog decides from an archive's capabilities whether there is a
 * model to slice (#4065). Uploading or removing a source 3MF changes that
 * answer, so it must not be served from the dialog's cache afterwards.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { QueryClient } from '@tanstack/react-query';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ArchivesPage } from '../../pages/ArchivesPage';
import { setAuthToken } from '../../api/client';

const ARCHIVE = {
  id: 12,
  filename: 'a.gcode.3mf',
  file_path: 'archives/12/a.gcode.3mf',
  print_name: 'Benchy',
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
  source_3mf_path: null,
};

beforeEach(() => {
  setAuthToken(null);
  vi.mocked(localStorage.getItem).mockImplementation(() => null);
  server.use(
    http.get('*/api/v1/archives/', () => HttpResponse.json([ARCHIVE])),
    http.get('*/api/v1/archives/stats', () =>
      HttpResponse.json({ total_archives: 1, total_print_time_seconds: 0, total_filament_grams: 0, prints_this_week: 0, prints_this_month: 0 }),
    ),
    http.get('*/api/v1/archives/tags', () => HttpResponse.json([])),
    http.get('*/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'P2S' }])),
    http.get('*/api/v1/projects/', () => HttpResponse.json([])),
    http.post('*/api/v1/archives/:id/source', () => HttpResponse.json({ status: 'ok', filename: 'Benchy.3mf' })),
  );
});

afterEach(() => {
  setAuthToken(null);
  vi.restoreAllMocks();
});

describe('Upload Source 3MF (#4065)', () => {
  it.each(['grid', 'list'])('refreshes what the Slice dialog knows about the archive (%s view)', async (view) => {
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'archiveViewMode' ? view : null));
    const invalidate = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    // The menu opens the hidden file picker by clicking it; the spy records
    // which input that was, so the test can hand it a file.
    const click = vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(() => {});

    render(<ArchivesPage />);
    await screen.findByText('Benchy');
    fireEvent.contextMenu(document.querySelector<HTMLElement>('[data-archive-id="12"]')!);
    fireEvent.click(await screen.findByRole('button', { name: 'Upload Source 3MF' }));
    const picker = click.mock.contexts.at(-1) as HTMLInputElement | undefined;
    expect(picker).toBeDefined();
    fireEvent.change(picker!, { target: { files: [new File(['zip'], 'Benchy.3mf')] } });

    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ['sliceArchiveCapabilities'] }),
    );
  });
});
