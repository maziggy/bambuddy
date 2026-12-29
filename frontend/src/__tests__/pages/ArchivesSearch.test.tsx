/**
 * The Archives search box finds an archive by its words, in any order and in
 * any searchable field, not only by one exact piece of its name.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { render } from '../utils';
import { ArchivesPage } from '../../pages/ArchivesPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';

const base = {
  printer_id: 1,
  printer_name: 'H2S',
  print_time_seconds: 3600,
  filament_used_grams: 9,
  filament_type: 'PLA',
  thumbnail_path: null,
  notes: null,
  rating: null,
  project_id: null,
  project_name: null,
  project_color: null,
  print_count: 1,
  tags: '',
  has_f3d: false,
  status: 'completed',
  started_at: '2026-10-07T10:00:00Z',
  completed_at: '2026-10-07T11:00:00Z',
  created_at: '2026-10-07T10:00:00Z',
  updated_at: '2026-10-07T11:00:00Z',
};

const archives = [
  { ...base, id: 1, filename: 'a.gcode.3mf', print_name: 'Desk_Cable_Clip' },
  { ...base, id: 2, filename: 'b.gcode.3mf', print_name: 'Benchy', notes: 'calibration run' },
];

describe('Archives search (#4073)', () => {
  beforeEach(() => {
    setAuthToken(null);
    server.use(
      http.get('/api/v1/archives/', () => HttpResponse.json(archives)),
      http.get('/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'H2S' }])),
      http.get('/api/v1/projects/', () => HttpResponse.json([])),
      http.get('/api/v1/archives/tags', () => HttpResponse.json([]))
    );
  });

  // One word order case, one found only in the notes, in each view the search filters.
  it.each([
    ['grid', 'clip desk', 'Desk_Cable_Clip', 'Benchy'],
    ['grid', 'calibration', 'Benchy', 'Desk_Cable_Clip'],
    ['list', 'clip desk', 'Desk_Cable_Clip', 'Benchy'],
    ['list', 'calibration', 'Benchy', 'Desk_Cable_Clip'],
  ])('%s view: "%s" shows only %s', async (view, query, shown, hidden) => {
    vi.mocked(localStorage.getItem).mockImplementation((key) => (key === 'archiveViewMode' ? view : null));
    render(<ArchivesPage />);
    await waitFor(() => expect(screen.getByText(hidden)).toBeInTheDocument(), { timeout: 3000 });
    // Only the list has a 12-column header, so this proves which view is on.
    expect(document.querySelector('.grid-cols-12') !== null).toBe(view === 'list');

    fireEvent.change(screen.getByPlaceholderText('Search archives...'), { target: { value: query } });

    await waitFor(() => expect(screen.queryByText(hidden)).not.toBeInTheDocument(), { timeout: 3000 });
    expect(screen.getByText(shown)).toBeInTheDocument();
  });
});
