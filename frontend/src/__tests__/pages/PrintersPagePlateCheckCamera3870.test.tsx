/**
 * Plate-check references per camera (#3870): a camera chip on every reference and a hint
 * naming the live camera on a two-camera printer; nothing new on a one-camera printer;
 * the no-reference result reads in the live camera's name.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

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

const noReferenceResult = {
  ...emptyResult,
  is_empty: false,
  needs_calibration: true,
  failure_reason: 'no_reference_for_camera',
  message: 'No reference for the birdseye camera yet - add one with the plate empty',
  reference_count: 0,
};

interface SetupOptions {
  cameras?: string[];
  active?: string | null;
  external?: boolean;
  refs?: unknown[];
  checkResult?: Record<string, unknown>;
  printerExtra?: Record<string, unknown>;
}

async function setup({
  cameras = ['chamber', 'birdseye'],
  active = 'birdseye',
  external = false,
  refs = mixedRefs,
  checkResult = emptyResult,
  printerExtra = {},
}: SetupOptions = {}) {
  const printer = {
    ...(external
      ? { ...mockPrinter, external_camera_enabled: true, external_camera_url: 'rtsp://192.0.2.50/live' }
      : mockPrinter),
    ...printerExtra,
  };
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status(cameras, active))),
    http.get('/api/v1/printers/:id/camera/check-plate', () => HttpResponse.json(checkResult)),
    http.get('/api/v1/printers/:id/camera/plate-detection/references', () =>
      HttpResponse.json({ references: refs, max_references: 5 })
    ),
    http.get('/api/v1/printers/:id/camera/plate-detection/references/:index/thumbnail', () =>
      new HttpResponse(null, { status: 204 })
    ),
  );
  render(<PrintersPage />);
  const user = userEvent.setup();
  await user.click(await screen.findByTitle('Manage plate detection calibration'));
  await screen.findByText('Build Plate Check');
  return screen.getByText('Build Plate Check').closest('div.max-w-lg') as HTMLElement;
}

describe('PrintersPage plate check: references per camera (#3870)', () => {
  beforeEach(() => {
    permissions.denied = new Set();
  });

  it('two cameras: every reference shows its camera, untagged as Chamber', async () => {
    const modal = await setup();
    // Within the reference grid: the detection area names its camera too (#3870).
    const grid = (await within(modal).findByAltText('Textured')).closest('div.grid') as HTMLElement;
    expect(within(grid).getAllByText('Chamber')).toHaveLength(2);
    expect(within(grid).getAllByText('BirdsEye')).toHaveLength(1);
  });

  it('two cameras: the badge names the live camera, the totals stay the shared slots', async () => {
    const modal = await setup({ active: 'birdseye' });
    expect(await within(modal).findByText('BirdsEye: 1 ref')).toBeInTheDocument();
    expect(within(modal).getByText('Saved References (3/5)')).toBeInTheDocument();
    expect(within(modal).getByRole('button', { name: 'Add Reference (3/5)' })).toBeInTheDocument();
  });

  it('one camera: the badge is the plain count', async () => {
    const modal = await setup({ cameras: [], active: null, checkResult: { ...emptyResult, reference_count: 3 } });
    expect(await within(modal).findByText('3/5 refs')).toBeInTheDocument();
  });

  it('two cameras: the hint names the live camera', async () => {
    const modal = await setup({ active: 'birdseye' });
    expect(
      await within(modal).findByText(
        'New references are taken from the BirdsEye view, the one live now (1 saved). 5 slots, shared by both cameras.'
      )
    ).toBeInTheDocument();
  });

  it('two cameras: the hint follows the live camera', async () => {
    const modal = await setup({ active: 'chamber' });
    expect(
      await within(modal).findByText(
        'New references are taken from the Chamber view, the one live now (2 saved). 5 slots, shared by both cameras.'
      )
    ).toBeInTheDocument();
  });

  it('one camera: no chips and no hint', async () => {
    const modal = await setup({ cameras: [], active: null });
    await within(modal).findByAltText('Textured');
    expect(within(modal).queryByText('Chamber')).toBeNull();
    expect(within(modal).queryByText('BirdsEye')).toBeNull();
    expect(within(modal).queryByText(/New references are taken from/)).toBeNull();
  });

  it('external camera: no chips and no hint', async () => {
    const modal = await setup({ external: true });
    await within(modal).findByAltText('Textured');
    expect(within(modal).queryByText('BirdsEye')).toBeNull();
    expect(within(modal).queryByText(/New references are taken from/)).toBeNull();
  });

  it('no reference for the live camera: the result names the camera and the hint stays', async () => {
    const modal = await setup({ active: 'birdseye', refs: [ref(0, 'Textured', 'chamber')], checkResult: noReferenceResult });
    expect(await within(modal).findByText('No reference for the BirdsEye view yet')).toBeInTheDocument();
    expect(
      within(modal).getByText(
        'New references are taken from the BirdsEye view, the one live now (0 saved). 5 slots, shared by both cameras.'
      )
    ).toBeInTheDocument();
    expect(within(modal).getByText('BirdsEye: 0 refs')).toBeInTheDocument();
  });

  it('two cameras: the live camera\'s references come first; the others are dimmed and say when they are used', async () => {
    const modal = await setup({ active: 'birdseye' });
    await within(modal).findByAltText('Textured');
    const tiles = Array.from(modal.querySelectorAll('[data-ref-camera]'));
    expect(tiles.map((el) => el.getAttribute('data-ref-camera'))).toEqual(['birdseye', 'chamber', 'chamber']);
    expect(tiles[0]).not.toHaveAttribute('title');
    expect(within(tiles[0] as HTMLElement).getByRole('img')).not.toHaveClass('opacity-50');
    expect(tiles[1]).toHaveAttribute('title', 'Used when Chamber is live');
    expect(within(tiles[1] as HTMLElement).getByRole('img')).toHaveClass('opacity-50');
  });

  it('two cameras: the camera is named in full under the thumbnail, above the label', async () => {
    const modal = await setup({ active: 'birdseye' });
    const img = await within(modal).findByAltText('Overhead');
    const tile = img.closest('[data-ref-camera]') as HTMLElement;
    const camera = within(tile).getByText('BirdsEye');
    expect(camera).not.toHaveClass('truncate');
    expect(camera.nextElementSibling).toHaveAttribute('title', 'Overhead - Click to edit');
    // Not on the thumbnail any more, where it was cut short.
    expect(tile.querySelector('span.absolute')).toBeNull();
  });

  it('the header names the camera the check read, not one switched to since', async () => {
    const modal = await setup({ active: 'chamber', checkResult: { ...emptyResult, camera: 'birdseye', reference_count: 1 } });
    expect(await within(modal).findByText('BirdsEye: 1 ref')).toBeInTheDocument();
    // New references come from the camera live now.
    expect(within(modal).getByText(/New references are taken from the Chamber view/)).toBeInTheDocument();
  });

  it('switched since the check: the list follows the check\'s camera, the hint the live one', async () => {
    const modal = await setup({ active: 'chamber', checkResult: { ...emptyResult, camera: 'birdseye', reference_count: 1 } });
    await within(modal).findByAltText('Textured');
    const tiles = Array.from(modal.querySelectorAll('[data-ref-camera]'));
    expect(tiles.map((el) => el.getAttribute('data-ref-camera'))).toEqual(['birdseye', 'chamber', 'chamber']);
    expect(within(tiles[0] as HTMLElement).getByRole('img')).not.toHaveClass('opacity-50');
    expect(tiles[1]).toHaveAttribute('title', 'Used when Chamber is live');
    expect(within(modal).getByText(/New references are taken from the Chamber view/)).toBeInTheDocument();
  });

  it('follows the check: per-camera references where it names a camera, even with an external camera saved', async () => {
    // An external camera saved without a type: external to the live view, not to the plate check.
    const modal = await setup({ external: true, active: 'birdseye', checkResult: { ...emptyResult, camera: 'birdseye' } });
    expect(await within(modal).findByText('BirdsEye: 1 ref')).toBeInTheDocument();
    expect(within(modal).getByText(/New references are taken from the BirdsEye view/)).toBeInTheDocument();
  });

  it('follows the check: none where it read one camera, even on a two-camera printer', async () => {
    const modal = await setup({ active: 'birdseye', checkResult: { ...emptyResult, camera: null, reference_count: 3 } });
    expect(await within(modal).findByText('3/5 refs')).toBeInTheDocument();
    expect(within(modal).queryByText(/New references are taken from/)).toBeNull();
    expect(modal.querySelector('[data-ref-camera]')).toBeNull();
  });
});
