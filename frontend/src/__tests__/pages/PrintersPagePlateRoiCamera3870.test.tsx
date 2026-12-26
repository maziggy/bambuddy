/**
 * Plate-check detection area per camera (#3870): on a two-camera printer the ROI editor
 * names the camera whose area it shows and saves to that camera's field; a one-camera
 * printer (or one with an external camera) is unchanged.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { useQueryClient } from '@tanstack/react-query';

const permissions = { denied: new Set<string>() };

const mockUseAuth = {
  user: { id: 1, username: 'operator', permissions: [] as string[] },
  authEnabled: true,
  loading: false,
  isAdmin: false,
  login: vi.fn(),
  loginWithToken: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
  hasPermission: vi.fn((permission: string) => !permissions.denied.has(permission)),
  hasAnyPermission: vi.fn(() => true),
  canModify: vi.fn(() => true),
};

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => mockUseAuth };
});

import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';

const PRINTER_ID = 9;

const mockPrinter = {
  id: PRINTER_ID,
  name: 'Plate H2D',
  ip_address: '192.0.2.109',
  serial_number: '00M09A350100009',
  access_code: '12345678',
  model: 'H2D',
  enabled: true,
  plate_detection_enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'hardened_steel',
  auto_archive: true,
  external_camera_enabled: false,
  external_camera_url: null,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const status = (cameras: string[], active: string | null) => ({
  connected: true,
  state: 'IDLE',
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: { nozzle: 25, bed: 25, chamber: 25 },
  remaining_time: 0,
  filename: null,
  wifi_signal: -50,
  speed_level: 2,
  chamber_light: true,
  vt_tray: [],
  ams: [],
  cameras,
  active_camera: active,
});

const ref = (index: number, label: string, camera?: string | null) => ({
  index,
  label,
  timestamp: '2024-01-01T00:00:00Z',
  has_image: true,
  thumbnail_url: '',
  ...(camera === undefined ? {} : { camera }),
});

const mixedRefs = [ref(0, 'Textured', 'chamber'), ref(1, 'Old', null), ref(2, 'Overhead', 'birdseye')];

const emptyResult = {
  is_empty: true,
  confidence: 0.93,
  difference_percent: 1.2,
  message: 'Plate is empty',
  has_debug_image: false,
  needs_calibration: false,
  failure_reason: null,
  reference_count: 1,
  max_references: 5,
  roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 },
};

interface SetupOptions {
  cameras?: string[];
  active?: string | null;
  external?: boolean;
  refs?: unknown[];
  checkResult?: Record<string, unknown>;
  patches?: Record<string, unknown>[];
  printerExtra?: Record<string, unknown>;
  // Answers after the first save: the refetch of the printers list hangs.
  holdRefetchAfterSave?: boolean;
}

async function setup({
  cameras = ['chamber', 'birdseye'],
  active = 'birdseye',
  external = false,
  refs = mixedRefs,
  checkResult = emptyResult,
  patches = [],
  printerExtra = {},
  holdRefetchAfterSave = false,
}: SetupOptions = {}) {
  // The server's printer: a save changes what the next read returns.
  let printer = {
    ...(external
      ? { ...mockPrinter, external_camera_enabled: true, external_camera_url: 'rtsp://192.0.2.50/live' }
      : mockPrinter),
    ...printerExtra,
  };
  server.use(
    http.get('/api/v1/printers/', async () => {
      if (holdRefetchAfterSave && patches.length > 0) await new Promise(() => {});
      return HttpResponse.json([printer]);
    }),
    http.get('/api/v1/printers/:id', () => HttpResponse.json(printer)),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status(cameras, active))),
    http.get('/api/v1/printers/:id/camera/check-plate', () => HttpResponse.json(checkResult)),
    http.patch('/api/v1/printers/:id', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      patches.push(body);
      printer = { ...printer, ...body };
      return HttpResponse.json(printer);
    }),
    http.get('/api/v1/printers/:id/camera/plate-detection/references', () =>
      HttpResponse.json({ references: refs, max_references: 5 })
    ),
    http.get('/api/v1/printers/:id/camera/plate-detection/references/:index/thumbnail', () =>
      new HttpResponse(null, { status: 204 })
    ),
  );
  render(
    <>
      <PrintersPage />
      <StatusPush />
    </>,
  );
  const user = userEvent.setup();
  await user.click(await screen.findByTitle('Manage plate detection calibration'));
  await screen.findByText('Build Plate Check');
  return screen.getByText('Build Plate Check').closest('div.max-w-lg') as HTMLElement;
}

/** Stands in for the websocket: the printer reports the other live camera. */
function StatusPush() {
  const queryClient = useQueryClient();
  return (
    <button
      type="button"
      onClick={() =>
        queryClient.setQueryData(['printerStatus', PRINTER_ID], (old: Record<string, unknown>) => ({
          ...old,
          active_camera: 'chamber',
        }))
      }
    >
      push chamber
    </button>
  );
}

/** The ROI section's heading row (title, camera chip, Edit/Save). */
function roiHeading(modal: HTMLElement) {
  return within(modal).getByText('Detection Area (ROI)').closest('div.justify-between') as HTMLElement;
}

async function saveArea(modal: HTMLElement) {
  const user = userEvent.setup();
  await user.click(within(roiHeading(modal)).getByRole('button', { name: 'Edit' }));
  await user.click(within(roiHeading(modal)).getByRole('button', { name: 'Save' }));
}

describe('PrintersPage plate check: detection area per camera (#3870)', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  it('BirdsEye live and set: shows its values, unnamed (the header names the live camera once)', async () => {
    const modal = await setup({
      checkResult: { ...emptyResult, camera: 'birdseye' },
      printerExtra: { plate_detection_roi_birdseye: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } },
    });
    await within(modal).findByText('Detection Area (ROI)');
    expect(within(roiHeading(modal)).queryByText('BirdsEye')).toBeNull();
    expect(within(modal).getByText('Current: X=10%, Y=20%, W=60%, H=50%')).toBeInTheDocument();
  });

  it('BirdsEye never set: once saved, shows the saved values, not the default line', async () => {
    const modal = await setup({ checkResult: { ...emptyResult, camera: 'birdseye' } });
    await within(modal).findByText('Default area, not set for BirdsEye yet');
    await saveArea(modal);
    expect(await within(modal).findByText('Current: X=10%, Y=20%, W=60%, H=50%')).toBeInTheDocument();
    expect(within(modal).queryByText('Default area, not set for BirdsEye yet')).toBeNull();
  });

  it('BirdsEye never set: shows the saved values at once, before the printers list is read again', async () => {
    const modal = await setup({ checkResult: { ...emptyResult, camera: 'birdseye' }, holdRefetchAfterSave: true });
    await within(modal).findByText('Default area, not set for BirdsEye yet');
    await saveArea(modal);
    expect(await within(modal).findByText('Current: X=10%, Y=20%, W=60%, H=50%')).toBeInTheDocument();
    expect(within(modal).queryByText('Default area, not set for BirdsEye yet')).toBeNull();
  });

  it('the editor keeps the camera it started with when the live view switches meanwhile', async () => {
    // A check without a camera field: the area is the live camera's.
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ active: 'birdseye', patches });
    await within(modal).findByText('Detection Area (ROI)');
    const user = userEvent.setup();
    await user.click(within(roiHeading(modal)).getByRole('button', { name: 'Edit' }));

    // Someone switches to the chamber camera while the area is being edited.
    await user.click(screen.getByRole('button', { name: 'push chamber' }));

    // The editor says whose area it is, now that it is not the live camera's...
    expect(await within(roiHeading(modal)).findByText('BirdsEye')).toBeInTheDocument();
    // ...and saves it there.
    await user.click(within(roiHeading(modal)).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi_birdseye: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('BirdsEye never set: says it is the default, not a current value', async () => {
    const modal = await setup({ checkResult: { ...emptyResult, camera: 'birdseye' } });
    await within(modal).findByText('Detection Area (ROI)');
    expect(within(modal).getByText('Default area, not set for BirdsEye yet')).toBeInTheDocument();
    expect(within(modal).queryByText(/^Current:/)).toBeNull();
  });

  it('BirdsEye live: Save sends the BirdsEye area only', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ checkResult: { ...emptyResult, camera: 'birdseye' }, patches });
    await within(modal).findByText('Detection Area (ROI)');
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi_birdseye: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('Chamber live: the area is named Chamber and Save sends the chamber area', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ active: 'chamber', checkResult: { ...emptyResult, camera: 'chamber' }, patches });
    await within(modal).findByText('Detection Area (ROI)');
    // The live camera's: no chip. A never-set chamber area is the printer's plain area.
    expect(within(roiHeading(modal)).queryByText('Chamber')).toBeNull();
    expect(within(modal).getByText('Current: X=10%, Y=20%, W=60%, H=50%')).toBeInTheDocument();
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('the area follows the camera the check read, not one switched to since, and names it then', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ active: 'birdseye', checkResult: { ...emptyResult, camera: 'chamber' }, patches });
    await within(modal).findByText('Detection Area (ROI)');
    expect(within(roiHeading(modal)).getByText('Chamber')).toBeInTheDocument();
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('two cameras, a check without a camera field: the live camera\'s area, Save sends it', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ active: 'birdseye', patches });
    await within(modal).findByText('Detection Area (ROI)');
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi_birdseye: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('a check that read one camera (null) on a two-camera printer: the plain area', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ active: 'birdseye', checkResult: { ...emptyResult, camera: null }, patches });
    await within(modal).findByText('Detection Area (ROI)');
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('one camera: no camera name and Save sends the plain area', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ cameras: [], active: null, patches });
    await within(modal).findByText('Detection Area (ROI)');
    expect(within(roiHeading(modal)).queryByText('Chamber')).toBeNull();
    expect(within(modal).getByText('Current: X=10%, Y=20%, W=60%, H=50%')).toBeInTheDocument();
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });

  it('external camera: no camera name and Save sends the plain area', async () => {
    const patches: Record<string, unknown>[] = [];
    const modal = await setup({ external: true, patches });
    await within(modal).findByText('Detection Area (ROI)');
    expect(within(roiHeading(modal)).queryByText('BirdsEye')).toBeNull();
    await saveArea(modal);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ plate_detection_roi: { x: 0.1, y: 0.2, w: 0.6, h: 0.5 } });
  });
});
