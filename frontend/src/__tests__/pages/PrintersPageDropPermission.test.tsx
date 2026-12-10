/**
 * The printer card's drop zone is gated on the permissions it actually uses (#2849).
 *
 * Dropping a file uploads it to the library and creates a queue item, so the
 * two permissions that matter are `library:upload` and `queue:create` -- the
 * same pair the card's Print button has always checked. The drop zone instead
 * checked `printers:control`, which the flow never exercises, so a user with
 * control but neither of the other two got the drop accepted, the file
 * uploaded, and then a 403 from the queue with an orphaned library row left
 * behind.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const permissions = { granted: ['library:upload', 'queue:create'] as string[] };

const mockUseAuth = {
  user: { id: 1, username: 'operator', permissions: [] as string[] },
  authEnabled: true,
  loading: false,
  isAdmin: false,
  login: vi.fn(),
  loginWithToken: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
  hasPermission: vi.fn((permission: string) => permissions.granted.includes(permission)),
  hasAnyPermission: vi.fn((...wanted: string[]) => wanted.some((p) => permissions.granted.includes(p))),
  canModify: vi.fn(() => true),
};

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';

const mockPrinter = {
  id: 1,
  name: 'X1C',
  ip_address: '192.168.1.100',
  serial_number: '01P00A000000001',
  access_code: '12345678',
  model: 'X1C',
  enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  location: 'Workshop',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const uploads: string[] = [];

function renderPage() {
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
    http.get('/api/v1/printers/:id/status', () =>
      HttpResponse.json({
        connected: true,
        state: 'RUNNING',
        progress: 40,
        layer_num: 10,
        total_layers: 100,
        temperatures: { nozzle: 220, bed: 60, chamber: 30 },
        remaining_time: 600,
        filename: 'running.gcode',
        wifi_signal: -29,
        speed_level: 2,
        vt_tray: [],
        ams: [],
      })
    ),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.post('/api/v1/library/files', () => {
      uploads.push('upload');
      return HttpResponse.json({ id: 7, filename: 'part.gcode', metadata: {} });
    }),
  );
  render(<PrintersPage />);
}

async function card(): Promise<HTMLElement> {
  await waitFor(() => expect(document.getElementById('printer-card-1')).not.toBeNull());
  return document.getElementById('printer-card-1') as HTMLElement;
}

const gcode = () => new File(['G28\n'], 'part.gcode', { type: 'text/plain' });

describe('PrintersPage — drop zone permissions (#2849)', () => {
  beforeEach(() => {
    uploads.length = 0;
    permissions.granted = ['library:upload', 'queue:create'];
  });

  it('accepts the drop when the user can upload and queue', async () => {
    renderPage();
    fireEvent.dragEnter(await card(), { dataTransfer: { files: [gcode()] } });

    expect(await screen.findByText('Drop to queue')).toBeInTheDocument();
  });

  it('refuses when the user cannot upload to the library', async () => {
    permissions.granted = ['queue:create'];
    renderPage();
    const el = await card();
    fireEvent.dragEnter(el, { dataTransfer: { files: [gcode()] } });

    expect(await screen.findByText('You do not have permission to upload files')).toBeInTheDocument();
    fireEvent.drop(el, { dataTransfer: { files: [gcode()] } });
    // Nothing is uploaded, so no orphaned library row is left behind.
    await waitFor(() => expect(uploads).toEqual([]));
  });

  it('refuses when the user cannot create queue items', async () => {
    // The case the old printers:control gate got wrong: the upload would have
    // succeeded and the queue POST then 403'd.
    permissions.granted = ['library:upload'];
    renderPage();
    const el = await card();
    fireEvent.dragEnter(el, { dataTransfer: { files: [gcode()] } });

    expect(await screen.findByText('You do not have permission to add to queue')).toBeInTheDocument();
    fireEvent.drop(el, { dataTransfer: { files: [gcode()] } });
    await waitFor(() => expect(uploads).toEqual([]));
  });

  it('is not granted by printers:control alone', async () => {
    permissions.granted = ['printers:control'];
    renderPage();
    fireEvent.dragEnter(await card(), { dataTransfer: { files: [gcode()] } });

    // printers:control grants neither, so the more specific upload message wins.
    expect(await screen.findByText('You do not have permission to upload files')).toBeInTheDocument();
    expect(screen.queryByText('Drop to queue')).toBeNull();
  });
});

describe('PrintersPage — dropping a 3MF on a printer card', () => {
  beforeEach(() => {
    uploads.length = 0;
    permissions.granted = ['library:upload', 'queue:create'];
  });

  const dropThreeMf = async (fileType: string) => {
    const deleted: string[] = [];
    renderPage();
    server.use(
      http.post('/api/v1/library/files', () =>
        HttpResponse.json({ id: 9, filename: 'Foo.3mf', file_type: fileType, metadata: {} }),
      ),
      http.delete('/api/v1/library/files/:id', ({ params }) => {
        deleted.push(params.id as string);
        return HttpResponse.json({ status: 'deleted' });
      }),
    );
    const el = await card();
    const file = new File(['PK'], 'Foo.3mf', { type: 'application/vnd.ms-package.3dmanufacturing-3dmodel+xml' });
    fireEvent.drop(el, { dataTransfer: { files: [file] } });
    return deleted;
  };

  it('takes a sliced Foo.3mf', async () => {
    const deleted = await dropThreeMf('gcode.3mf');

    // The print dialog opens for it.
    expect(await screen.findByText('Foo.3mf')).toBeInTheDocument();
    expect(screen.queryByText(/has no sliced G-code/)).not.toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it('removes an unsliced 3MF again and says why', async () => {
    const deleted = await dropThreeMf('3mf');

    expect(await screen.findByText(/has no sliced G-code/)).toBeInTheDocument();
    expect(deleted).toEqual(['9']);
  });
});

describe('PrintersPage — Direct Print removes its upload only for users who may delete it (#3880)', () => {
  // The queue refuses cleanup_library_after_dispatch without library:delete_own or
  // library:delete_all. Sending it regardless had the upload succeed, the queue answer
  // 403, and the file stay in the library.
  const queued: Record<string, unknown>[] = [];

  beforeEach(() => {
    uploads.length = 0;
    queued.length = 0;
  });

  const dropAndPrint = async () => {
    renderPage();
    server.use(
      http.post('/api/v1/queue/', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        queued.push(body);
        const mayDelete = permissions.granted.some((p) => p.startsWith('library:delete'));
        if (body.cleanup_library_after_dispatch && !mayDelete) {
          return HttpResponse.json({ detail: 'Removing the file once it prints requires library:delete_all' }, { status: 403 });
        }
        return HttpResponse.json({ id: 1, status: 'pending' });
      }),
    );
    fireEvent.drop(await card(), { dataTransfer: { files: [gcode()] } });
    expect(await screen.findByText('Print Job')).toBeInTheDocument();
    await waitFor(() => {
      const submit = document.querySelector('button[type="submit"]') as HTMLButtonElement | null;
      expect(submit).not.toBeNull();
      expect(submit!.disabled).toBe(false);
    });
    fireEvent.click(document.querySelector('button[type="submit"]') as HTMLButtonElement);
    await waitFor(() => expect(queued).toHaveLength(1));
    return queued[0];
  };

  it('removes the file once it prints when the user holds library:delete_own', async () => {
    permissions.granted = ['library:upload', 'queue:create', 'library:delete_own'];

    const body = await dropAndPrint();

    expect(body.cleanup_library_after_dispatch).toBe(true);
  });

  it('removes the file once it prints when the user holds library:delete_all', async () => {
    permissions.granted = ['library:upload', 'queue:create', 'library:delete_all'];

    const body = await dropAndPrint();

    expect(body.cleanup_library_after_dispatch).toBe(true);
  });

  it('queues without it when the user may not delete library files', async () => {
    permissions.granted = ['library:upload', 'queue:create'];

    const body = await dropAndPrint();

    expect(body.cleanup_library_after_dispatch).toBeFalsy();
    await waitFor(() => expect(screen.queryByText('Print Job')).toBeNull());
    expect(screen.queryByText(/requires library:delete_all/)).toBeNull();
  });
});
