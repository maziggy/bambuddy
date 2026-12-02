/**
 * Hidden and system files of external folders in the File Manager (#3142):
 * the checkbox when linking and the toggle in the folder menu afterwards.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { QueryClient } from '@tanstack/react-query';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { FileManagerPage } from '../../pages/FileManagerPage';
import { setAuthToken } from '../../api/client';

const SHOW = 'Show hidden and system files';
const HIDE = 'Hide hidden and system files';
const HINT = 'Dotfiles and the system files listed in Settings → File Manager';
const HIDE_HINT =
  "This folder's hidden and system files are only hidden, nothing is removed. Shown again, they come back with their notes, photos and tags.";

const folder = (overrides: Record<string, unknown>) => ({
  parent_id: null,
  file_count: 0,
  project_id: null,
  archive_id: null,
  project_name: null,
  archive_name: null,
  is_external: true,
  external_readonly: true,
  external_show_hidden: false,
  is_external_root: true,
  children: [],
  ...overrides,
});

const mockFolders = [
  folder({ id: 1, name: 'Managed', is_external: false, external_path: null, is_external_root: false }),
  folder({
    id: 2,
    name: 'NasRoot',
    external_path: '/mnt/nas',
    children: [folder({ id: 5, name: 'NasSub', parent_id: 2, external_path: '/mnt/nas/NasSub', is_external_root: false })],
  }),
  folder({ id: 3, name: 'ShownRoot', external_path: '/mnt/usb', external_show_hidden: true }),
];

function mockAuthUser(permissions: string[]) {
  setAuthToken('test-token', 'session');
  server.use(
    http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
    http.get('*/api/v1/auth/me', () =>
      HttpResponse.json({ id: 7, username: 'operator1', is_admin: false, permissions }),
    ),
  );
}

async function openFolderMenu(user: ReturnType<typeof userEvent.setup>, name: string) {
  const row = (await screen.findByText(name)).closest('div.group') as HTMLElement;
  await user.click(within(row).getByTitle('Actions'));
  return row;
}

describe('FileManagerPage - hidden and system files', () => {
  let calls: Array<[string, number, unknown]>;
  let fileListings: number;

  beforeEach(() => {
    localStorage.clear();
    calls = [];
    fileListings = 0;
    server.use(
      http.get('/api/v1/library/folders', () => HttpResponse.json(mockFolders)),
      http.get('/api/v1/library/files', () => {
        fileListings += 1;
        return HttpResponse.json([]);
      }),
      http.get('/api/v1/library/stats', () =>
        HttpResponse.json({ total_files: 0, total_folders: 4, total_size_bytes: 0, disk_free_bytes: 1e12, disk_total_bytes: 1e12 }),
      ),
      http.get('/api/v1/projects/', () => HttpResponse.json([])),
      http.get('/api/v1/archives/', () => HttpResponse.json([])),
      http.patch('/api/v1/library/folders/:id/external', async ({ request, params }) => {
        const body = (await request.json()) as { show_hidden: boolean };
        calls.push(['patch', Number(params.id), body]);
        return HttpResponse.json({ status: 'success', external_show_hidden: body.show_hidden });
      }),
      http.post('/api/v1/library/folders/:id/scan', ({ params }) => {
        calls.push(['scan', Number(params.id), null]);
        return HttpResponse.json({ status: 'success', added: 4, removed: 0 });
      }),
      http.post('/api/v1/library/folders/external', async ({ request }) => {
        calls.push(['link', 0, await request.json()]);
        return HttpResponse.json({ id: 2, name: 'NasRoot', is_external: true });
      }),
    );
  });

  afterEach(() => {
    setAuthToken(null);
    vi.restoreAllMocks();
  });

  it('shows hidden files of a linked folder and rescans it', async () => {
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'NasRoot');
    const item = within(row).getByRole('button', { name: SHOW });
    expect(item).toHaveAttribute('title', HINT);
    await user.click(item);

    await waitFor(() => expect(calls).toEqual([['patch', 2, { show_hidden: true }], ['scan', 2, null]]));
    expect(await screen.findByText(/4 added/)).toBeInTheDocument();
  });

  it('hides them again without a rescan, after asking', async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'ShownRoot');
    expect(within(row).queryByRole('button', { name: SHOW })).not.toBeInTheDocument();
    const item = within(row).getByRole('button', { name: HIDE });
    expect(item).toHaveAttribute('title', HIDE_HINT);
    await user.click(item);

    // It asks first, saying nothing is removed, and sends nothing yet.
    const dialog = await screen.findByText(`${HIDE}: ShownRoot`);
    expect(screen.getByText(HIDE_HINT)).toBeInTheDocument();
    expect(calls).toEqual([]);
    const listed = fileListings;
    await user.click(screen.getByRole('button', { name: HIDE }));

    // The listings apply it at once: the files are fetched again, no scan,
    // and the README and project and archive listings are stale too.
    await waitFor(() => expect(calls).toEqual([['patch', 3, { show_hidden: false }]]));
    await waitFor(() => expect(fileListings).toBeGreaterThan(listed));
    for (const key of ['folder-readme', 'project-folders', 'project-files', 'archive-folders']) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] });
    }
    expect(dialog).not.toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(calls).toEqual([['patch', 3, { show_hidden: false }]]);
  });

  it('drops the selection when hiding, so Delete cannot reach a file no longer listed', async () => {
    const file = (id: number, filename: string) => ({
      id,
      folder_id: 3,
      is_external: true,
      filename,
      file_type: 'stl',
      file_size: 1024,
      thumbnail_path: null,
      print_count: 0,
      duplicate_count: 0,
      created_by_id: null,
      created_by_username: null,
      created_at: '2024-01-01T00:00:00Z',
      fs_modified_at: null,
      print_name: null,
      print_time_seconds: null,
      filament_used_grams: null,
      sliced_for_model: null,
      tags: [],
      variant_group_id: null,
      variant_count: 0,
      variant_group_name: null,
      variant_position: null,
      variant_elsewhere: false,
      folder_name: 'ShownRoot',
    });
    let hidden = false;
    server.use(
      http.get('/api/v1/library/files', () =>
        HttpResponse.json(hidden ? [file(51, 'part.stl')] : [file(50, '.draft.stl'), file(51, 'part.stl')]),
      ),
      http.patch('/api/v1/library/folders/:id/external', async ({ request, params }) => {
        const body = (await request.json()) as { show_hidden: boolean };
        calls.push(['patch', Number(params.id), body]);
        hidden = !body.show_hidden;
        return HttpResponse.json({ status: 'success', external_show_hidden: body.show_hidden });
      }),
    );
    const user = userEvent.setup();
    render(<FileManagerPage />);
    await screen.findByText('.draft.stl');
    await user.click(screen.getByRole('button', { name: /Select all/i }));
    expect(await screen.findByText('2 selected')).toBeInTheDocument();

    const row = await openFolderMenu(user, 'ShownRoot');
    await user.click(within(row).getByRole('button', { name: HIDE }));
    await screen.findByText(`${HIDE}: ShownRoot`);
    await user.click(screen.getByRole('button', { name: HIDE }));

    await waitFor(() => expect(screen.queryByText('.draft.stl')).not.toBeInTheDocument());
    expect(screen.getByText('part.stl')).toBeInTheDocument();
    expect(screen.queryByText(/ selected$/)).not.toBeInTheDocument();
  });

  it('sends nothing when hiding is cancelled', async () => {
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'ShownRoot');
    await user.click(within(row).getByRole('button', { name: HIDE }));
    await screen.findByText(`${HIDE}: ShownRoot`);
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    await waitFor(() => expect(screen.queryByText(`${HIDE}: ShownRoot`)).not.toBeInTheDocument());
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(calls).toEqual([]);
  });

  it('does not scan when the change is refused', async () => {
    server.use(
      http.patch('/api/v1/library/folders/:id/external', () => HttpResponse.json({ detail: 'Nope' }, { status: 403 })),
    );
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'NasRoot');
    await user.click(within(row).getByRole('button', { name: SHOW }));

    expect(await screen.findByText('Nope')).toBeInTheDocument();
    expect(calls).toEqual([]);
  });

  it.each(['NasSub', 'Managed'])('is not offered on %s', async (name) => {
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, name);
    expect(within(row).getByRole('button', { name: 'Rename' })).toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: SHOW })).not.toBeInTheDocument();
  });

  it('takes the permission linking takes', async () => {
    mockAuthUser(['library:read_all', 'library:update_all', 'library:upload']);
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'NasRoot');
    expect(within(row).getByRole('button', { name: 'Rename' })).toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: SHOW })).not.toBeInTheDocument();
  });

  it('needs library:upload too, for the scan that Show runs', async () => {
    mockAuthUser(['library:read_all', 'library:update_all', 'settings:update']);
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'NasRoot');
    expect(within(row).getByRole('button', { name: 'Rename' })).toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: SHOW })).not.toBeInTheDocument();
  });

  it('is not offered again until the scan is done', async () => {
    let finishScan: () => void = () => {};
    server.use(
      http.post('/api/v1/library/folders/:id/scan', async ({ params }) => {
        calls.push(['scan', Number(params.id), null]);
        await new Promise<void>((resolve) => {
          finishScan = resolve;
        });
        return HttpResponse.json({ status: 'success', added: 4, removed: 0 });
      }),
    );
    const user = userEvent.setup();
    render(<FileManagerPage />);

    let row = await openFolderMenu(user, 'NasRoot');
    await user.click(within(row).getByRole('button', { name: SHOW }));
    await waitFor(() => expect(calls).toEqual([['patch', 2, { show_hidden: true }], ['scan', 2, null]]));

    row = await openFolderMenu(user, 'ShownRoot');
    expect(within(row).getByRole('button', { name: 'Rename' })).toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: HIDE })).not.toBeInTheDocument();
    await user.keyboard('{Escape}');

    finishScan();
    expect(await screen.findByText(/4 added/)).toBeInTheDocument();
    row = await openFolderMenu(user, 'ShownRoot');
    expect(within(row).getByRole('button', { name: HIDE })).toBeInTheDocument();
  });

  it('is offered with settings:update', async () => {
    mockAuthUser(['library:read_all', 'library:upload', 'settings:update']);
    const user = userEvent.setup();
    render(<FileManagerPage />);

    const row = await openFolderMenu(user, 'NasRoot');
    expect(within(row).getByRole('button', { name: SHOW })).toBeInTheDocument();
  });

  it('labels the checkbox when linking a folder', async () => {
    const user = userEvent.setup();
    render(<FileManagerPage />);

    await user.click(await screen.findByText('Link External'));
    const checkbox = screen.getByRole('checkbox', { name: SHOW });
    expect(checkbox).not.toBeChecked();
    expect(screen.getByText(HINT)).toBeInTheDocument();
    await user.click(checkbox);
    await user.type(screen.getByPlaceholderText('e.g., NAS Prints'), 'Toys');
    await user.type(screen.getByPlaceholderText('/mnt/nas/3d-prints'), '/external/toys');
    await user.click(screen.getByRole('button', { name: 'Link Folder' }));

    await waitFor(() =>
      expect(calls[0]).toEqual([
        'link',
        0,
        { name: 'Toys', external_path: '/external/toys', readonly: true, show_hidden: true },
      ]),
    );
  });
});
