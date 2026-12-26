/**
 * The release notes modal renders the notes as Markdown (#4111). They are
 * written in Markdown on GitHub and were shown as raw text, ** and all.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { render } from '../utils';
import { SettingsPage } from '../../pages/SettingsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';

const NOTES = [
  '**Bambuddy 1.4.1**',
  '',
  'A fix release.',
  '',
  '- **Timelapses stay on the printer (#2842).** It is now a setting.',
  '- `POST /api/v1/queue/` takes your defaults.',
  '',
  '<img src="x" onerror="alert(1)">',
].join('\n');

beforeEach(() => {
  window.history.replaceState({}, '', '/');
  vi.mocked(localStorage.getItem).mockReset();
  setAuthToken(null);
  server.use(
    http.get('/api/v1/settings/', () =>
      HttpResponse.json({
        currency: 'USD',
        time_format: 'system',
        date_format: 'system',
        check_updates: true,
        check_printer_firmware: false,
        bed_cooled_threshold: 35,
      }),
    ),
    http.get('/api/v1/updates/check', () =>
      HttpResponse.json({
        update_available: true,
        current_version: '1.4.0',
        latest_version: '1.4.1',
        release_name: '1.4.1',
        release_notes: NOTES,
        release_url: 'https://example.invalid/r',
        published_at: '2099-01-01T00:00:00Z',
        is_docker: true,
        is_ha_addon: false,
        update_method: 'docker',
      }),
    ),
    http.get('/api/v1/printers/', () => HttpResponse.json([])),
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
  );
});

describe('SettingsPage - release notes (#4111)', () => {
  it('renders the notes as Markdown', async () => {
    render(<SettingsPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Release Notes' }));

    const notes = await screen.findByTestId('release-notes');
    await waitFor(() => expect(within(notes).getByText('Bambuddy 1.4.1').tagName).toBe('STRONG'));
    expect(within(notes).getAllByRole('listitem')).toHaveLength(2);
    expect(within(notes).getByText('POST /api/v1/queue/').tagName).toBe('CODE');
    expect(notes.textContent).not.toContain('**');
    // Raw HTML in the notes is not rendered.
    expect(notes.querySelector('img')).toBeNull();
  });
});
