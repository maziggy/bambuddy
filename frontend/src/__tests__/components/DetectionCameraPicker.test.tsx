/**
 * The camera failure detection reads, per printer, in the Failure Detection
 * settings (#3870).
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { act, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useQuery } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import { api, setAuthToken, type Printer, type PrinterStatus } from '../../api/client';
import { DetectionCameraPicker } from '../../components/DetectionCameraPicker';

const TWO_CAMERAS = { connected: true, cameras: ['chamber', 'birdseye'], active_camera: 'chamber' } as PrinterStatus;

function printer(extra: Partial<Printer> = {}): Printer {
  return {
    id: 3,
    name: 'H2D',
    external_camera_enabled: false,
    external_camera_url: null,
    detection_camera: null,
    ...extra,
  } as Printer;
}

/** The picker the way the settings have it: the printer from the ['printers'] query. */
function FromPrintersQuery() {
  const { data: printers } = useQuery({ queryKey: ['printers'], queryFn: api.getPrinters });
  return printers ? <DetectionCameraPicker printer={printers[0]} status={TWO_CAMERAS} /> : null;
}

function withPermissions(permissions: string[]) {
  setAuthToken('test-token', 'session');
  server.use(
    http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
    http.get('*/api/v1/auth/me', () =>
      HttpResponse.json({ id: 2, username: 'operator', is_admin: false, permissions }),
    ),
  );
}

describe('DetectionCameraPicker', () => {
  let patches: Record<string, unknown>[];

  beforeEach(() => {
    patches = [];
    server.use(
      http.patch('/api/v1/printers/:id', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        patches.push(body);
        return HttpResponse.json({ ...printer(), ...body });
      }),
    );
  });

  afterEach(() => setAuthToken(null));

  it.each([
    ['one camera', printer(), { connected: true, cameras: ['chamber'], active_camera: 'chamber' } as PrinterStatus],
    ['no camera list', printer(), { connected: true, cameras: [], active_camera: null } as PrinterStatus],
    [
      'an external camera',
      printer({ external_camera_enabled: true, external_camera_url: 'http://cam.local/stream' }),
      TWO_CAMERAS,
    ],
  ])('is not shown for a printer with %s', async (_name, p, status) => {
    render(<DetectionCameraPicker printer={p} status={status} />);
    await act(async () => {});
    expect(screen.queryByLabelText('Camera')).not.toBeInTheDocument();
  });

  it('shows the saved camera, chamber when none is saved, with its helper text', async () => {
    const { rerender } = render(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} />);
    const select = await screen.findByLabelText('Camera');
    expect(select).toHaveValue('chamber');
    expect(select).toHaveAccessibleDescription(
      'Detection reads this camera and pauses while the other one is live. Applies to both detection services.',
    );

    rerender(<DetectionCameraPicker printer={printer({ detection_camera: 'birdseye' })} status={TWO_CAMERAS} />);
    expect(screen.getByLabelText('Camera')).toHaveValue('birdseye');
  });

  it('saves a change to the printer and keeps showing it', async () => {
    let saved = printer();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([saved])),
      http.patch('/api/v1/printers/:id', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        patches.push(body);
        saved = { ...saved, ...body };
        return HttpResponse.json(saved);
      }),
    );
    render(<FromPrintersQuery />);
    const select = await screen.findByLabelText('Camera');
    await waitFor(() => expect(select).not.toBeDisabled());

    await userEvent.selectOptions(select, 'birdseye');

    await waitFor(() => expect(patches).toEqual([{ detection_camera: 'birdseye' }]));
    expect(select).toHaveValue('birdseye');
  });

  it('says detection is paused now when the chosen camera is not the live one', async () => {
    const { rerender } = render(
      <DetectionCameraPicker printer={printer()} status={{ ...TWO_CAMERAS, active_camera: 'birdseye' }} watched />,
    );
    expect(await screen.findByText('Paused now: BirdsEye is live.')).toBeInTheDocument();

    rerender(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} watched />);
    expect(screen.queryByText(/Paused now/)).not.toBeInTheDocument();

    // Not watched by the provider: nothing is paused.
    rerender(<DetectionCameraPicker printer={printer()} status={{ ...TWO_CAMERAS, active_camera: 'birdseye' }} />);
    expect(screen.queryByText(/Paused now/)).not.toBeInTheDocument();
  });

  it('switches back from where it says detection is paused (#3870)', async () => {
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', ({ request }) => {
        calls.push(new URL(request.url).searchParams.get('camera') ?? '');
        return HttpResponse.json({ active_camera: 'chamber' });
      }),
    );
    render(<DetectionCameraPicker printer={printer()} status={{ ...TWO_CAMERAS, active_camera: 'birdseye' }} watched />);
    await screen.findByText(/Paused now: BirdsEye is live\./);
    await userEvent.click(screen.getByRole('button', { name: 'Switch to Chamber' }));
    await waitFor(() => expect(calls).toEqual(['chamber']));
  });

  it('moves focus to the camera select once the switch back is done', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ ...TWO_CAMERAS, active_camera: 'birdseye' })),
      http.post('/api/v1/printers/:id/camera/liveview', () => HttpResponse.json({ active_camera: 'chamber' })),
    );
    // The status the way the settings have it, from the query the switch writes to.
    function FromStatusQuery() {
      const { data } = useQuery({ queryKey: ['printerStatus', 3], queryFn: () => api.getPrinterStatus(3) });
      return data ? <DetectionCameraPicker printer={printer()} status={data} watched /> : null;
    }
    render(<FromStatusQuery />);
    const button = await screen.findByRole('button', { name: 'Switch to Chamber' });
    button.focus();
    await userEvent.keyboard('{Enter}');

    await waitFor(() => expect(screen.queryByText(/Paused now/)).not.toBeInTheDocument());
    expect(screen.getByLabelText('Camera')).toHaveFocus();
  });

  it('offers no switch back without printers:control', async () => {
    withPermissions(['settings:read', 'printers:read', 'printers:update']);
    render(<DetectionCameraPicker printer={printer()} status={{ ...TWO_CAMERAS, active_camera: 'birdseye' }} watched />);
    await screen.findByText(/Paused now: BirdsEye is live\./);
    await waitFor(() => expect(screen.getByLabelText('Camera')).not.toBeDisabled());
    expect(screen.queryByRole('button', { name: 'Switch to Chamber' })).toBeNull();
  });

  describe('switch to it at print start (#3870)', () => {
    it('is off by default, saves when turned on and explains what it does', async () => {
      let saved = printer();
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([saved])),
        http.patch('/api/v1/printers/:id', async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          patches.push(body);
          saved = { ...saved, ...body };
          return HttpResponse.json(saved);
        }),
      );
      render(<FromPrintersQuery />);
      const toggle = await screen.findByRole('switch', { name: 'Switch to the detection camera when a print starts' });
      expect(toggle).toHaveAttribute('aria-checked', 'false');
      expect(toggle).toHaveAccessibleDescription('Uses the camera picked above. Bambu Studio and Handy switch too.');
      await waitFor(() => expect(toggle).not.toBeDisabled());

      await userEvent.click(toggle);

      await waitFor(() => expect(patches).toEqual([{ detection_camera_at_print_start: true }]));
      await waitFor(() => expect(toggle).toHaveAttribute('aria-checked', 'true'));
    });

    it('shows a saved opt-in as on', async () => {
      render(<DetectionCameraPicker printer={printer({ detection_camera_at_print_start: true })} status={TWO_CAMERAS} />);
      expect(await screen.findByRole('switch', { name: /when a print starts/ })).toHaveAttribute('aria-checked', 'true');
    });

    it('follows the picker: read-only without printers:update, disabled while detection is off', async () => {
      withPermissions(['settings:read', 'settings:update', 'printers:read']);
      const { rerender } = render(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} />);
      const toggle = await screen.findByRole('switch', { name: /when a print starts/ });
      await waitFor(() => expect(toggle).toBeDisabled());
      expect(toggle.closest('[title]')).toHaveAttribute('title', 'You do not have permission to edit printers');

      setAuthToken(null);
      rerender(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} disabled />);
      expect(screen.getByRole('switch', { name: /when a print starts/ })).toBeDisabled();
    });

    it('is not shown where the picker is not (one camera)', async () => {
      render(
        <DetectionCameraPicker
          printer={printer()}
          status={{ connected: true, cameras: ['chamber'], active_camera: 'chamber' } as PrinterStatus}
        />,
      );
      await act(async () => {});
      expect(screen.queryByRole('switch')).toBeNull();
    });
  });

  it('is read-only without permission to update printers', async () => {
    withPermissions(['settings:read', 'settings:update', 'printers:read']);
    render(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} />);
    const select = await screen.findByLabelText('Camera');
    await waitFor(() => expect(select).toBeDisabled());
    // On a wrapper: a disabled select shows no title of its own.
    expect(select.closest('[title]')).toHaveAttribute('title', 'You do not have permission to edit printers');
  });

  it('says why it is disabled while detection is off', async () => {
    render(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} disabled />);
    const select = await screen.findByLabelText('Camera');
    expect(select).toBeDisabled();
    expect(select.closest('[title]')).toHaveAttribute('title', 'Turn on detection to change the camera.');
  });

  it('is editable with permission to update printers', async () => {
    withPermissions(['settings:read', 'printers:read', 'printers:update']);
    render(<DetectionCameraPicker printer={printer()} status={TWO_CAMERAS} />);
    const select = await screen.findByLabelText('Camera');
    await waitFor(() => expect(select).not.toBeDisabled());
    expect(select.closest('[title]')).toBeNull();
  });
});
