import { StrictMode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach, onTestFinished } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { useQueryClient } from '@tanstack/react-query';
import { render } from '../utils';
import { EmbeddedCameraViewer } from '../../components/EmbeddedCameraViewer';

// A detached img keeps its MJPEG connection open (measured in Chromium): the
// backend stream, the chamber light it holds and the /camera/stop it blocks
// stay until the browser closes. Every img the viewer drops has its src removed.

async function settle() {
  await act(async () => {
    await Promise.resolve();
  });
}

function viewer() {
  return <EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={() => {}} />;
}

describe('EmbeddedCameraViewer stream lifetime', () => {
  beforeEach(() => {
    localStorage.clear();
    server.use(
      http.post('/api/v1/printers/:id/camera/stop', () => HttpResponse.json({ success: true })),
      http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('closes the stream when the viewer is minimized', async () => {
    render(viewer());
    await settle();
    const img = screen.getByAltText('Camera stream');
    expect(img.getAttribute('src')).toContain('/api/v1/printers/7/camera/stream');

    fireEvent.click(screen.getByTitle('Minimize'));
    await settle();

    expect(img.getAttribute('src')).toBeNull();
  });

  it('closes the current stream on close after the stream was restarted', async () => {
    const { unmount } = render(viewer());
    await settle();
    const first = screen.getByAltText('Camera stream');
    fireEvent.load(first);
    await waitFor(() => expect(screen.getByTitle('Refresh stream')).not.toBeDisabled());

    fireEvent.click(screen.getByTitle('Refresh stream'));
    await waitFor(() => expect(screen.getByAltText('Camera stream')).not.toBe(first));
    const current = screen.getByAltText('Camera stream');
    expect(current.getAttribute('src')).toContain('/camera/stream');

    unmount();
    await settle();

    expect(current.getAttribute('src')).toBeNull();
  });

  it('takes the error of a closed img for no stream failure', async () => {
    render(viewer());
    await settle();
    const img = screen.getByAltText('Camera stream');

    await act(async () => {
      img.setAttribute('src', ''); // what the reconnect and restart code does
      img.dispatchEvent(new Event('error'));
    });

    expect(screen.queryByText(/Reconnecting in/)).toBeNull();
  });

  it('stops its own stream by the viewer id it opened it with', async () => {
    const fetchMock = vi.spyOn(global, 'fetch');
    const { unmount } = render(viewer());
    await settle();
    const id = new URL((screen.getByAltText('Camera stream') as HTMLImageElement).src).searchParams.get('viewer');
    expect(id).toMatch(/^[A-Za-z0-9_-]{1,64}$/);

    unmount();

    const stop = fetchMock.mock.calls.map(([url]) => String(url)).find((url) => url.includes('/camera/stop'));
    expect(new URL(stop!, 'http://x').searchParams.get('viewer')).toBe(id);
  });

  it('names itself on the stop its Refresh sends', async () => {
    const fetchMock = vi.spyOn(global, 'fetch');
    render(viewer());
    await settle();
    const img = screen.getByAltText('Camera stream');
    const id = new URL((img as HTMLImageElement).src).searchParams.get('viewer');
    fireEvent.load(img);
    await waitFor(() => expect(screen.getByTitle('Refresh stream')).not.toBeDisabled());

    fireEvent.click(screen.getByTitle('Refresh stream'));

    const stop = fetchMock.mock.calls.map(([url]) => String(url)).find((url) => url.includes('/camera/stop'));
    expect(new URL(stop!, 'http://x').searchParams.get('viewer')).toBe(id);
    // Refresh reopens the stream 100 ms later: let that happen inside the test,
    // not after its environment is gone.
    await waitFor(() => expect(screen.getByAltText('Camera stream')).not.toBe(img));
  });

  it('keeps its stream under StrictMode', async () => {
    render(<StrictMode>{viewer()}</StrictMode>);
    await settle();

    expect(screen.getByAltText('Camera stream').getAttribute('src')).toContain('/api/v1/printers/7/camera/stream');
  });
});

// A sideways camera was laid out at the window's unswapped size and then
// turned: cut off in a wide window, boxed in by black bars in a tall one (#3362).
describe('EmbeddedCameraViewer with a camera turned sideways', () => {
  function sizeVideoArea(width: number, height: number) {
    const isVideoArea = (el: HTMLElement) => el.querySelector(':scope > img[alt="Camera stream"]') !== null;
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return isVideoArea(this) ? width : 0;
    });
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return isVideoArea(this) ? height : 0;
    });
  }

  beforeEach(() => {
    localStorage.clear();
    server.use(http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })));
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    [270, 400, 260, { maxWidth: '260px', maxHeight: '400px' }],
    [90, 260, 400, { maxWidth: '400px', maxHeight: '260px' }],
  ])('fits a camera turned %i degrees into a %ix%i window', async (rotation, width, height, expected) => {
    sizeVideoArea(width, height);
    server.use(http.get('/api/v1/printers/:id', () => HttpResponse.json({ id: 7, name: 'A1 Mini', camera_rotation: rotation })));

    render(viewer());

    const img = await screen.findByAltText('Camera stream');
    await waitFor(() => expect(img.style.transform).toContain(`rotate(${rotation}deg)`));
    await waitFor(() => expect(img).toHaveStyle(expected));
  });

  it('leaves an upright camera alone', async () => {
    sizeVideoArea(400, 260);
    server.use(http.get('/api/v1/printers/:id', () => HttpResponse.json({ id: 7, name: 'A1 Mini', camera_rotation: 180 })));

    render(viewer());

    const img = await screen.findByAltText('Camera stream');
    await waitFor(() => expect(img.style.transform).toContain('rotate(180deg)'));
    expect(img.style.maxWidth).toBe('');
    expect(img.style.maxHeight).toBe('');
  });
});

describe('EmbeddedCameraViewer pop-out (#2737)', () => {
  beforeEach(() => {
    server.use(
      http.post('/api/v1/printers/:id/camera/stop', () => HttpResponse.json({ success: true })),
      http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('opens the camera window and closes the overlay', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    const onClose = vi.fn();
    render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={onClose} />);
    await settle();

    fireEvent.click(screen.getByRole('button', { name: 'Open in its own window' }));

    expect(open).toHaveBeenCalledWith('/camera/7', 'camera-7', expect.any(String));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('offers no window to pop out to in a home-screen web app (#3419)', async () => {
    Object.defineProperty(navigator, 'standalone', { value: true, configurable: true });
    try {
      render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={vi.fn()} />);
      await settle();

      expect(screen.queryByRole('button', { name: 'Open in its own window' })).toBeNull();
    } finally {
      delete (navigator as Navigator & { standalone?: boolean }).standalone;
    }
  });

  it('keeps the overlay when a popup blocker stopped the window', async () => {
    vi.spyOn(window, 'open').mockReturnValue(null);
    const onClose = vi.fn();
    render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={onClose} />);
    await settle();

    fireEvent.click(screen.getByRole('button', { name: 'Open in its own window' }));

    expect(onClose).not.toHaveBeenCalled();
  });
});

describe('EmbeddedCameraViewer first position', () => {
  const originalWidth = window.innerWidth;

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: originalWidth });
    vi.mocked(localStorage.getItem).mockReset();
  });

  it('moves below the header when the window narrows into the compact layout', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    server.use(http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })));
    vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
      key === 'embeddedCameraState_7' ? JSON.stringify({ x: 900, y: 20, width: 400, height: 300 }) : null,
    );
    const listeners: Array<(e: { matches: boolean }) => void> = [];
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      ...originalMatchMedia(query),
      matches: false,
      addEventListener: (_: string, cb: (e: { matches: boolean }) => void) => listeners.push(cb),
      removeEventListener: () => {},
    })) as typeof window.matchMedia;
    try {
      const { container } = render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={() => {}} />);
      await settle();
      const box = container.querySelector('.fixed') as HTMLElement;
      expect(box.style.top).toBe('20px');

      await act(async () => listeners.forEach(cb => cb({ matches: true })));

      expect(parseInt(box.style.top, 10)).toBeGreaterThanOrEqual(56);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('cannot be dragged over the compact header', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 390 });
    server.use(http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })));
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = ((query: string) => ({ ...originalMatchMedia(query), matches: /max-width/.test(query) })) as typeof window.matchMedia;
    try {
      const { container } = render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={() => {}} />);
      await settle();
      const box = container.querySelector('.fixed') as HTMLElement;

      fireEvent.mouseDown(screen.getByText('P1S'), { clientX: 100, clientY: 80 });
      fireEvent.mouseMove(document, { clientX: 100, clientY: 0 });
      fireEvent.mouseUp(document);
      expect(parseInt(box.style.top, 10)).toBeGreaterThanOrEqual(56);

      // And by touch, as on a phone.
      fireEvent.touchStart(screen.getByText('P1S'), { touches: [{ clientX: 100, clientY: 80 }] });
      fireEvent.touchMove(document, { touches: [{ clientX: 100, clientY: 0 }] });
      fireEvent.touchEnd(document);
      expect(parseInt(box.style.top, 10)).toBeGreaterThanOrEqual(56);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('keeps a position saved before the update below the compact header', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 390 });
    server.use(http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })));
    // The old default, saved by every viewer half a second after it opened.
    vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
      key === 'embeddedCameraState_7' ? JSON.stringify({ x: -30, y: 20, width: 400, height: 300 }) : null,
    );

    const { container } = render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={() => {}} />);
    await settle();

    const box = container.querySelector('.fixed') as HTMLElement;
    expect(parseInt(box.style.top, 10)).toBeGreaterThanOrEqual(56);
  });

  it('opens below the compact header and inside a phone-sized window (#2737)', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 390 });
    server.use(http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })));

    const { container } = render(<EmbeddedCameraViewer printerId={7} printerName="P1S" onClose={() => {}} />);
    await settle();

    const box = container.querySelector('.fixed') as HTMLElement;
    // The 56px header holds the camera launcher and the bug report.
    expect(parseInt(box.style.top, 10)).toBeGreaterThanOrEqual(56);
    expect(parseInt(box.style.left, 10)).toBeGreaterThanOrEqual(0);
    expect(parseInt(box.style.left, 10) + parseInt(box.style.width, 10)).toBeLessThanOrEqual(390);
  });
});

describe('EmbeddedCameraViewer with camera:view_own only (#3854)', () => {
  let allowed = true;

  beforeEach(async () => {
    allowed = true;
    localStorage.clear();
    const { setAuthToken } = await import('../../api/client');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({
          id: 3,
          username: 'friend',
          role: 'user',
          is_active: true,
          is_admin: false,
          groups: [],
          permissions: ['camera:view_own', 'printers:read'],
          created_at: '2026-01-01T00:00:00Z',
        }),
      ),
      http.post('*/api/v1/printers/camera/stream-token', () => HttpResponse.json({ token: 'tok' })),
      http.post('/api/v1/printers/:id/camera/stop', () => HttpResponse.json({ success: true })),
      http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })),
      http.get('/api/v1/printers/:id/camera/access', () => HttpResponse.json({ allowed })),
    );
    setAuthToken('test-token', 'session');
  });

  afterEach(async () => {
    const { setAuthToken } = await import('../../api/client');
    setAuthToken(null);
    vi.restoreAllMocks();
  });

  it('offers no diagnostics, which need camera:view', async () => {
    render(viewer());
    await screen.findByTitle('Refresh stream');
    // Wait for the user's permissions, then the stethoscope is gone.
    await waitFor(() => expect(screen.queryByTitle('Diagnose')).toBeNull());
  });

  it('says the print is over instead of reconnecting', async () => {
    render(viewer());
    await waitFor(() => expect(screen.queryByTitle('Diagnose')).toBeNull());
    allowed = false;
    const img = screen.getByAltText('Camera stream');

    await act(async () => {
      img.dispatchEvent(new Event('error'));
    });

    expect(
      await screen.findByText('You can only watch the camera while a print you queued is running here'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Reconnecting in/)).toBeNull();
  });

  it('still reconnects while the print is theirs', async () => {
    render(viewer());
    await waitFor(() => expect(screen.queryByTitle('Diagnose')).toBeNull());
    const img = screen.getByAltText('Camera stream');

    await act(async () => {
      img.dispatchEvent(new Event('error'));
    });

    expect(await screen.findByText(/Reconnecting in/)).toBeInTheDocument();
  });
});

// Chamber / BirdsEye in the overlay viewer (#3870).
describe('EmbeddedCameraViewer live-view camera (#3870)', () => {
  const savedViewer = (width: number) =>
    vi.mocked(localStorage.getItem).mockImplementation((key: string) =>
      key === 'embeddedCameraState_7' ? JSON.stringify({ x: 0, y: 64, width, height: 400 }) : null,
    );

  let stops = 0;

  afterEach(() => {
    vi.mocked(localStorage.getItem).mockReset();
  });

  beforeEach(() => {
    localStorage.clear();
    // Wide enough for the group; in a narrower one the label is the switch.
    savedViewer(600);
    stops = 0;
    server.use(
      http.post('/api/v1/printers/:id/camera/stop', () => {
        stops += 1;
        return HttpResponse.json({ success: true });
      }),
      http.get('/api/v1/printers/:id/camera/status', () => HttpResponse.json({ active: true, stalled: false })),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', cameras: ['chamber', 'birdseye'], active_camera: 'birdseye' }),
      ),
      http.post('/api/v1/printers/:id/camera/liveview', () => HttpResponse.json({ active_camera: 'chamber' })),
    );
  });

  it('shows the switch in its header and the live camera on the video', async () => {
    render(viewer());
    const group = await screen.findByRole('group', { name: 'Live view camera' });
    expect(within(group).getByRole('button', { name: 'BirdsEye' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('live-camera-label')).toHaveTextContent('BirdsEye');
    // A plain label beside the header's group.
    expect(within(screen.getByTestId('live-camera-label')).queryByRole('button')).toBeNull();
  });

  it('makes the label on the video the switch in a narrow viewer, where the group would crowd out the name', async () => {
    savedViewer(400);
    render(viewer());
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(screen.getByTestId('live-camera-label')).toContainElement(chip);
    expect(screen.queryByRole('group', { name: 'Live view camera' })).toBeNull();
    expect(screen.getAllByRole('button', { name: /Switch to/ })).toHaveLength(1);
  });

  it('names the live camera on the switch when minimized, with no video to label', async () => {
    render(viewer());
    await screen.findByRole('group', { name: 'Live view camera' });
    fireEvent.click(screen.getByTitle('Minimize'));
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(chip).toHaveTextContent('BirdsEye');
    expect(screen.queryByRole('group', { name: 'Live view camera' })).toBeNull();
  });

  it('grows the minimized bar by the chip\'s real width, so a long camera name leaves the close button in view', async () => {
    // Russian "Внутренняя ⇄" is 93 px, wider than the English chip (#3870).
    const width = vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return this.dataset.testid === 'minimized-camera-chip' ? 93 : 0;
    });
    onTestFinished(() => width.mockRestore());
    render(viewer());
    await screen.findByRole('group', { name: 'Live view camera' });
    fireEvent.click(screen.getByTitle('Minimize'));
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });

    const bar = chip.closest('.fixed') as HTMLElement;
    // 200 for the name and buttons, the chip, and the gap beside it.
    await waitFor(() => expect(bar.style.width).toBe(`${200 + 93 + 4}px`));
  });

  it('covers the video from the click until the new camera\'s first frame', async () => {
    render(viewer());
    const group = await screen.findByRole('group', { name: 'Live view camera' });
    const first = screen.getByAltText('Camera stream');
    fireEvent.load(first);

    fireEvent.click(within(group).getByRole('button', { name: 'Chamber' }));
    expect(await screen.findByText('Switching to Chamber…')).toBeInTheDocument();

    // Reopened once confirmed: the old img fires no load for the new camera.
    await waitFor(() => expect(screen.getByAltText('Camera stream')).not.toBe(first));
    expect(screen.getByText('Switching to Chamber…')).toBeInTheDocument();
    fireEvent.load(screen.getByAltText('Camera stream'));
    await waitFor(() => expect(screen.queryByText('Switching to Chamber…')).toBeNull());
    // Reopened, not stopped: the backend restarted the stream itself.
    expect(stops).toBe(0);
  });

  it('says nothing about a switch made elsewhere while minimized, with no video to show it on', async () => {
    // Stands in for the websocket: the printer reports the other camera.
    function StatusPush() {
      const queryClient = useQueryClient();
      return (
        <button
          type="button"
          onClick={() =>
            queryClient.setQueryData(['printerStatus', 7], (old: Record<string, unknown>) => ({ ...old, active_camera: 'chamber' }))
          }
        >
          push chamber
        </button>
      );
    }
    render(
      <>
        {viewer()}
        <StatusPush />
      </>,
    );
    await screen.findByRole('group', { name: 'Live view camera' });
    fireEvent.click(screen.getByTitle('Minimize'));
    expect(await screen.findByRole('button', { name: 'Switch to Chamber' })).toHaveTextContent('BirdsEye');

    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));

    // The bar follows the camera, but no toast says it changed.
    expect(await screen.findByRole('button', { name: 'Switch to BirdsEye' })).toHaveTextContent('Chamber');
    await settle();
    expect(screen.queryByText('Live view changed to Chamber.')).toBeNull();
  });

  it('drops the overlay at once when the printer does not confirm', async () => {
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', () =>
        HttpResponse.json({ detail: 'The printer did not confirm the camera switch' }, { status: 504 }),
      ),
    );
    render(viewer());
    const group = await screen.findByRole('group', { name: 'Live view camera' });
    const img = screen.getByAltText('Camera stream');
    fireEvent.load(img);

    fireEvent.click(within(group).getByRole('button', { name: 'Chamber' }));

    expect(
      await screen.findByText('The printer did not confirm the camera switch. It may be busy; try again in a moment.'),
    ).toBeInTheDocument();
    expect(screen.queryByText('Switching to Chamber…')).toBeNull();
    expect(screen.getByAltText('Camera stream')).toBe(img);
    expect(stops).toBe(0);
  });
});
