/**
 * Hidden system files (#3142): platform chips and custom patterns on the
 * File Manager card, saved like the other settings.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { QueryClient } from '@tanstack/react-query';
import { render } from '../utils';
import { SettingsPage } from '../../pages/SettingsPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';
import { getSettingsSearchEntries } from '../../lib/settingsSearch';

const settings: Record<string, unknown> = {
  auto_archive: true,
  currency: 'USD',
  time_format: 'system',
  date_format: 'system',
  check_updates: false,
  check_printer_firmware: false,
  external_url: window.location.origin,
  library_hidden_presets: '',
  library_hidden_patterns: '',
};

const presets = [
  { id: 'synology', label: 'Synology DSM', patterns: ['@eaDir', '#recycle'] },
  { id: 'windows', label: 'Windows', patterns: ['Thumbs.db'] },
  { id: 'macos', label: 'macOS', patterns: ['__MACOSX'] },
];

let saved: Array<Record<string, unknown>>;

function serve(overrides: Record<string, unknown> = {}) {
  let current = { ...settings, ...overrides };
  // The server writes the JSON with spaces, unlike JSON.stringify.
  const asStored = (value: unknown) => (value ? `[${(JSON.parse(String(value)) as string[]).map((v) => `"${v}"`).join(', ')}]` : '');
  server.use(
    http.get('/api/v1/settings/', () => HttpResponse.json(current)),
    http.put('/api/v1/settings/', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      saved.push(body);
      current = {
        ...current,
        ...body,
        library_hidden_presets: asStored(body.library_hidden_presets),
        library_hidden_patterns: asStored(body.library_hidden_patterns),
      };
      return HttpResponse.json(current);
    }),
    http.get('/api/v1/library/hidden-file-presets', () => HttpResponse.json(presets)),
    http.get('/api/v1/printers/', () => HttpResponse.json([])),
    http.get('/api/v1/notifications/', () => HttpResponse.json([])),
    http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: false, requires_setup: false })),
  );
}

const settle = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
const pressed = () =>
  presets.map((p) => screen.getByRole('button', { name: p.label }).getAttribute('aria-pressed') === 'true');

async function open() {
  render(<SettingsPage />);
  await screen.findByRole('button', { name: 'Synology DSM' });
  // Let the loaded settings land first; a change before that is overwritten.
  await settle(200);
}

async function openPatterns() {
  fireEvent.click(screen.getByRole('button', { name: /^Custom patterns/ }));
  return (await screen.findByLabelText('Custom patterns')) as HTMLTextAreaElement;
}

beforeEach(() => {
  window.history.replaceState({}, '', '/?tab=general');
  vi.mocked(localStorage.getItem).mockReset();
  setAuthToken(null);
  saved = [];
});

describe('SettingsPage - hidden system files (#3142)', () => {
  it('starts with every platform on, its patterns in the tooltip, and saves nothing', async () => {
    serve();
    await open();

    expect(pressed()).toEqual([true, true, true]);
    expect(screen.getByRole('button', { name: 'Synology DSM' })).toHaveAttribute('title', '@eaDir, #recycle');
    expect(screen.getByText(/Entries are only hidden, nothing is removed/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Custom patterns (0)' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByLabelText('Custom patterns')).not.toBeInTheDocument();
    await settle(800);
    expect(saved).toEqual([]);
  });

  it('saves a platform switched off once, and all of them as the default', async () => {
    serve();
    await open();

    fireEvent.click(screen.getByRole('button', { name: 'Windows' }));
    expect(pressed()).toEqual([true, false, true]);
    await waitFor(() => expect(saved).toHaveLength(1), { timeout: 3000 });
    expect(saved[0].library_hidden_presets).toBe('["synology","macos"]');
    // The stored form differs in whitespace; that is not another change.
    await settle(1200);
    expect(saved).toHaveLength(1);

    fireEvent.click(screen.getByRole('button', { name: 'Windows' }));
    await waitFor(() => expect(saved.at(-1)?.library_hidden_presets).toBe(''), { timeout: 3000 });
  });

  it('refreshes the library listings once saved, as they apply it at once', async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    serve();
    await open();
    invalidate.mockClear();

    fireEvent.click(screen.getByRole('button', { name: 'Windows' }));
    await waitFor(() => expect(saved).toHaveLength(1), { timeout: 3000 });
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['library-files'] }));
    for (const key of ['library-folders', 'library-stats', 'folder-readme', 'project-folders', 'project-files', 'archive-folders']) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] });
    }
    invalidate.mockRestore();
  });

  it('shows no platform when all are off', async () => {
    serve({ library_hidden_presets: '[]' });
    await open();

    expect(pressed()).toEqual([false, false, false]);
  });

  it('saves the patterns when the field loses focus', async () => {
    serve({ library_hidden_patterns: '["*.bak"]' });
    await open();

    expect(screen.getByRole('button', { name: 'Custom patterns (1)' })).toBeInTheDocument();
    const field = await openPatterns();
    expect(field.value).toBe('*.bak');

    fireEvent.change(field, { target: { value: '*' } });
    await settle(1000);
    expect(saved).toEqual([]);

    fireEvent.change(field, { target: { value: ' *.bak \n\nold_*\n*.bak' } });
    fireEvent.blur(field);
    await waitFor(() => expect(saved.at(-1)?.library_hidden_patterns).toBe('["*.bak","old_*"]'), { timeout: 3000 });
    expect(screen.getByRole('button', { name: 'Custom patterns (2)' })).toBeInTheDocument();
    expect(field.value).toBe('*.bak\nold_*');
  });

  it.each([
    ['archive/old', 'A pattern matches a name, not a path. Remove the / from archive/old.'],
    ['*.bak\n*.*', '*.* would hide ordinary files such as model.3mf. Add part of a name, such as *.bak.'],
    ['x'.repeat(256), `A pattern can have at most 255 characters: ${'x'.repeat(40)}…`],
    [Array.from({ length: 101 }, (_, i) => `p${i}`).join('\n'), 'At most 100 patterns are allowed.'],
  ])('refuses patterns the server would refuse (%#)', async (text, message) => {
    serve();
    await open();

    const field = await openPatterns();
    fireEvent.change(field, { target: { value: text } });
    fireEvent.blur(field);

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(field.value).toBe(text);
    await settle(800);
    expect(saved).toEqual([]);

    fireEvent.change(field, { target: { value: '*.bak' } });
    fireEvent.blur(field);
    await waitFor(() => expect(saved.at(-1)?.library_hidden_patterns).toBe('["*.bak"]'), { timeout: 3000 });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('is found by the settings search', () => {
    const entry = getSettingsSearchEntries().find((e) => e.labelKey === 'settings.hiddenFiles.title');
    expect(entry).toMatchObject({ tab: 'general', anchor: 'hidden-system-files' });
    expect(entry?.keywords).toContain('eadir');
  });
});
