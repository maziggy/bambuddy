/**
 * The Chamber / BirdsEye switch and the camera label on the video (#3870).
 */

import { describe, it, expect, beforeEach, afterEach, vi, onTestFinished } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import { api, setAuthToken, type PrinterStatus } from '../../api/client';
import { CameraSwitch, CameraSwitchingOverlay, LiveCameraLabel } from '../../components/CameraSwitch';
import { useCameraSwitching } from '../../hooks/useLiveviewCamera';

const TWO_CAMERAS = { connected: true, cameras: ['chamber', 'birdseye'], active_camera: 'birdseye' };

/** The status the way the viewers have it: from the ['printerStatus', id] query. */
function Harness({
  variant = 'segmented',
  externalCamera = false,
  labelSwitches = false,
}: {
  variant?: 'segmented' | 'icon' | 'chip' | 'none';
  externalCamera?: boolean;
  labelSwitches?: boolean;
}) {
  const { data: status } = useQuery({ queryKey: ['printerStatus', 7], queryFn: () => api.getPrinterStatus(7) });
  return (
    <>
      {variant !== 'none' && <CameraSwitch printerId={7} status={status} externalCamera={externalCamera} variant={variant} />}
      <LiveCameraLabel status={status} externalCamera={externalCamera} switchPrinterId={labelSwitches ? 7 : undefined} />
    </>
  );
}

function serveStatus(status: Partial<PrinterStatus> | Record<string, unknown>) {
  server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)));
}

/** A switch endpoint that answers when the test says so. */
function gatedSwitch(answer: () => Response) {
  const calls: string[] = [];
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  server.use(
    http.post('/api/v1/printers/:id/camera/liveview', async ({ request }) => {
      calls.push(new URL(request.url).searchParams.get('camera') ?? '');
      await gate;
      return answer();
    }),
  );
  return { calls, release: () => act(async () => release()) };
}

describe('CameraSwitch', () => {
  beforeEach(() => serveStatus(TWO_CAMERAS));

  it.each([
    ['no camera list', { connected: true, cameras: [], active_camera: null }, false],
    ['one camera', { connected: true, cameras: ['chamber'], active_camera: 'chamber' }, false],
    ['an external camera', TWO_CAMERAS, true],
    ['a disconnected printer', { ...TWO_CAMERAS, connected: false }, false],
  ])('renders nothing for %s', async (_name, status, external) => {
    serveStatus(status);
    render(<Harness externalCamera={external} />);
    // Let the status arrive first: nothing may appear once it has.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(screen.queryByRole('group', { name: 'Live view camera' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Chamber|BirdsEye/ })).toBeNull();
    expect(screen.queryByTestId('live-camera-label')).toBeNull();
  });

  it('shows both cameras with the live one pressed', async () => {
    render(<Harness />);
    const group = await screen.findByRole('group', { name: 'Live view camera' });
    expect(within(group).getByRole('button', { name: 'BirdsEye' })).toHaveAttribute('aria-pressed', 'true');
    expect(within(group).getByRole('button', { name: 'Chamber' })).toHaveAttribute('aria-pressed', 'false');
    // The global effect, for screen readers too.
    expect(group).toHaveAccessibleDescription("Switches the printer's live view. Bambu Studio and Handy switch too.");
    expect(group).toHaveAttribute('title', "Switches the printer's live view. Bambu Studio and Handy switch too.");
  });

  it('switches on a click: spinner and both aria-disabled until the printer confirms, then the new one is live', async () => {
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
    render(<Harness />);
    const chamber = await screen.findByRole('button', { name: 'Chamber' });
    const birdseye = screen.getByRole('button', { name: 'BirdsEye' });

    chamber.focus();
    fireEvent.click(chamber);

    await waitFor(() => expect(chamber).toHaveAttribute('aria-disabled', 'true'));
    expect(birdseye).toHaveAttribute('aria-disabled', 'true');
    // aria-disabled, not disabled: the keyboard user keeps focus on the button.
    expect(chamber).not.toBeDisabled();
    expect(chamber).toHaveFocus();
    // A click while it runs starts nothing.
    fireEvent.click(birdseye);
    expect(chamber.querySelector('.animate-spin')).not.toBeNull();
    // A running switch, not a dead slot: named, busy, not dimmed like a disabled button.
    expect(chamber).toHaveTextContent('Chamber');
    expect(chamber).toHaveAttribute('aria-busy', 'true');
    expect(chamber.className).not.toMatch(/disabled:opacity-50/);
    expect(birdseye).not.toHaveAttribute('aria-busy');
    // No optimistic flip: the printer has not confirmed yet.
    expect(birdseye).toHaveAttribute('aria-pressed', 'true');
    expect(chamber).toHaveAttribute('aria-pressed', 'false');
    expect(endpoint.calls).toEqual(['chamber']);

    await endpoint.release();

    await waitFor(() => expect(chamber).toHaveAttribute('aria-pressed', 'true'));
    expect(birdseye).toHaveAttribute('aria-pressed', 'false');
    expect(chamber.querySelector('.animate-spin')).toBeNull();
    expect(chamber).not.toHaveAttribute('aria-busy');
    expect(chamber).not.toHaveAttribute('aria-disabled');
    expect(chamber).toHaveFocus();
    expect(await screen.findByText('Live view: Chamber. Bambu Studio and Handy switched too.')).toBeInTheDocument();
    // The label on the video follows.
    expect(screen.getByTestId('live-camera-label')).toHaveTextContent('Chamber');
  });

  it('keeps the live camera when the printer does not confirm, says it may be busy and offers to try again', async () => {
    let answers = 0;
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', ({ request }) => {
        calls.push(new URL(request.url).searchParams.get('camera') ?? '');
        answers += 1;
        return answers === 1
          ? HttpResponse.json({ detail: 'The printer did not confirm the camera switch' }, { status: 504 })
          : HttpResponse.json({ active_camera: 'chamber' });
      }),
    );
    render(<Harness />);
    const chamber = await screen.findByRole('button', { name: 'Chamber' });

    fireEvent.click(chamber);

    expect(
      await screen.findByText('The printer did not confirm the camera switch. It may be busy; try again in a moment.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'BirdsEye' })).toHaveAttribute('aria-pressed', 'true');
    expect(chamber).toHaveAttribute('aria-pressed', 'false');
    expect(chamber).not.toHaveAttribute('aria-disabled');

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(chamber).toHaveAttribute('aria-pressed', 'true'));
    expect(calls).toEqual(['chamber', 'chamber']);
  });

  it('keeps a more specific server reason', async () => {
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', () =>
        HttpResponse.json({ detail: 'Printer not connected' }, { status: 400 }),
      ),
    );
    render(<Harness />);
    fireEvent.click(await screen.findByRole('button', { name: 'Chamber' }));
    expect(await screen.findByText('Printer not connected')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('words a rejected camera name (422) plainly, not as the validation message', async () => {
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', () =>
        HttpResponse.json(
          { detail: [{ loc: ['query', 'camera'], msg: "Input should be 'chamber' or 'birdseye'", type: 'literal_error' }] },
          { status: 422 },
        ),
      ),
    );
    render(<Harness />);
    fireEvent.click(await screen.findByRole('button', { name: 'Chamber' }));
    expect(await screen.findByText('Could not switch the camera')).toBeInTheDocument();
    expect(screen.queryByText(/Input should be/)).toBeNull();
  });

  it('marks its group with a camera glyph, apart from Live / Snapshot', async () => {
    render(<Harness />);
    const group = await screen.findByRole('group', { name: 'Live view camera' });
    expect(group.querySelector('svg[aria-hidden="true"]')).not.toBeNull();
  });

  it('does nothing on a click on the live camera', async () => {
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'birdseye' }));
    render(<Harness />);
    fireEvent.click(await screen.findByRole('button', { name: 'BirdsEye' }));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(endpoint.calls).toEqual([]);
  });

  describe('icon variant', () => {
    it('switches to the other camera, named in its label', async () => {
      const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
      render(<Harness variant="icon" />);
      const button = await screen.findByRole('button', { name: 'Switch to Chamber' });
      expect(screen.queryByRole('group')).toBeNull();
      // One translated sentence pair, not two joined in English.
      expect(button).toHaveAttribute('title', 'Switch to Chamber. Bambu Studio and Handy switch too.');

      fireEvent.click(button);
      await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'true'));
      const spinner = button.querySelector('.animate-spin');
      expect(spinner).not.toBeNull();
      // Reduced motion: the spinner stands still; it is decoration for a screen reader.
      expect(spinner).toHaveClass('motion-reduce:animate-none');
      expect(spinner).toHaveAttribute('aria-hidden', 'true');
      expect(button).toHaveAttribute('aria-busy', 'true');
      expect(endpoint.calls).toEqual(['chamber']);

      await endpoint.release();
      expect(await screen.findByRole('button', { name: 'Switch to BirdsEye' })).not.toHaveAttribute('aria-disabled');
    });
  });

  describe('chip variant (the minimized viewer bar)', () => {
    it('names the live camera and switches to the other', async () => {
      const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
      render(<Harness variant="chip" />);
      const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
      expect(chip).toHaveTextContent('BirdsEye');

      fireEvent.click(chip);
      await waitFor(() => expect(chip).toHaveAttribute('aria-busy', 'true'));
      await endpoint.release();
      expect(await screen.findByRole('button', { name: 'Switch to BirdsEye' })).toHaveTextContent('Chamber');
    });
  });
});

describe('LiveCameraLabel', () => {
  it('names the live camera on a two-camera printer, readable on a bright picture', async () => {
    serveStatus(TWO_CAMERAS);
    render(<LiveCameraLabel status={TWO_CAMERAS as PrinterStatus} />);
    const label = screen.getByTestId('live-camera-label');
    expect(label).toHaveTextContent('BirdsEye');
    expect(within(label).getByText('BirdsEye')).toHaveClass('bg-black/70', 'text-white');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('is the switch where the viewer says so: a tap goes to the other camera', async () => {
    serveStatus(TWO_CAMERAS);
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
    render(<Harness variant="none" labelSwitches />);
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(chip).toHaveTextContent('BirdsEye');
    // Named for what it does, described by what it shows.
    expect(chip).toHaveAccessibleDescription('BirdsEye is live');
    // A touch target: the padding around the chip, not the chip, is the hit area.
    expect(chip).toHaveClass('p-2', '-m-2');

    fireEvent.click(chip);
    await waitFor(() => expect(chip).toHaveAttribute('aria-busy', 'true'));
    expect(chip).toHaveAttribute('aria-disabled', 'true');
    await endpoint.release();
    expect(await screen.findByRole('button', { name: 'Switch to BirdsEye' })).toHaveTextContent('Chamber');
  });

  it('is still the switch while the printer reports a live camera Bambuddy does not know', async () => {
    // A phone or a narrow viewer has no other switch: it must not vanish.
    serveStatus({ ...TWO_CAMERAS, active_camera: null });
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
    render(<Harness variant="none" labelSwitches />);
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(chip).toHaveTextContent('Camera');
    expect(chip).not.toHaveAttribute('aria-describedby');

    fireEvent.click(chip);
    await waitFor(() => expect(endpoint.calls).toEqual(['chamber']));
    await endpoint.release();
    expect(await screen.findByRole('button', { name: 'Switch to BirdsEye' })).toHaveTextContent('Chamber');
  });

  it('names no camera on the minimized bar\'s chip while the live one is not known', async () => {
    serveStatus({ ...TWO_CAMERAS, active_camera: null });
    render(<Harness variant="chip" />);
    const chip = await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(chip).toHaveTextContent('Camera');
    expect(chip).not.toHaveTextContent('Chamber');
  });

  it.each([
    ['one camera', { connected: true, cameras: ['chamber'], active_camera: 'chamber' }, false],
    ['an external camera', TWO_CAMERAS, true],
    ['no live camera known', { ...TWO_CAMERAS, active_camera: null }, false],
  ])('shows nothing for %s', (_name, status, external) => {
    render(<LiveCameraLabel status={status as PrinterStatus} externalCamera={external} />);
    expect(screen.queryByTestId('live-camera-label')).toBeNull();
  });
});

describe('without printers:control', () => {
  beforeEach(() => {
    serveStatus(TWO_CAMERAS);
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({
          id: 3,
          username: 'viewer',
          role: 'user',
          is_active: true,
          is_admin: false,
          groups: [],
          permissions: ['camera:view', 'printers:read'],
          created_at: '2026-01-01T00:00:00Z',
        }),
      ),
      http.post('*/api/v1/printers/camera/stream-token', () => HttpResponse.json({ token: 'tok' })),
    );
    setAuthToken('test-token', 'session');
  });

  afterEach(() => setAuthToken(null));

  it.each(['segmented', 'icon', 'chip'] as const)(
    'shows no %s control, only the label on the video',
    async (variant) => {
      render(<Harness variant={variant} labelSwitches />);
      // The label is information: everyone sees it, as text, not a button.
      await waitFor(() => expect(screen.getByTestId('live-camera-label')).toHaveTextContent('BirdsEye'));
      await act(async () => {
        await new Promise((r) => setTimeout(r, 50));
      });
      expect(screen.queryByRole('group', { name: 'Live view camera' })).toBeNull();
      expect(screen.queryByRole('button')).toBeNull();
    },
  );
  it('shows no "Camera" label while the live camera is not known: it names nothing', async () => {
    serveStatus({ ...TWO_CAMERAS, active_camera: null });
    render(<Harness variant="none" labelSwitches />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(screen.queryByText('Camera')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });
});

/** A viewer the way CameraPage, the floating viewer and a tile use the switch. */
function Viewer({
  id,
  reopen = () => {},
  externalCamera = false,
}: {
  id: number;
  reopen?: () => void;
  externalCamera?: boolean;
}) {
  const { data: status } = useQuery({ queryKey: ['printerStatus', id], queryFn: () => api.getPrinterStatus(id) });
  const { switchingTo, elsewhere, frameShown } = useCameraSwitching(
    id,
    status?.active_camera,
    reopen,
    true,
    externalCamera,
  );
  return (
    <>
      <CameraSwitch printerId={id} status={status} variant="segmented" />
      {switchingTo && <CameraSwitchingOverlay camera={switchingTo} elsewhere={elsewhere} />}
      <button type="button" onClick={frameShown}>
        frame
      </button>
      <StatusPush id={id} />
    </>
  );
}

/** Stands in for the websocket: writes a status push into the query. */
function StatusPush({ id }: { id: number }) {
  const queryClient = useQueryClient();
  const push = (active: string | null) =>
    queryClient.setQueryData(['printerStatus', id], (old: Record<string, unknown>) => ({
      ...old,
      active_camera: active,
      cameras: active ? ['chamber', 'birdseye'] : [],
    }));
  return (
    <>
      <button type="button" onClick={() => push('chamber')}>
        push chamber
      </button>
      <button type="button" onClick={() => push('birdseye')}>
        push birdseye
      </button>
      <button type="button" onClick={() => push(null)}>
        push disconnected
      </button>
      <button type="button" onClick={() => queryClient.refetchQueries({ queryKey: ['printerStatus', id] })}>
        refetch status
      </button>
    </>
  );
}

const settle = () =>
  act(async () => {
    await new Promise((r) => setTimeout(r, 30));
  });

// Each test its own printer: the "said once" memory of a switch made elsewhere
// is per printer and outlives a test.
describe('a switch made elsewhere (#3870)', () => {
  beforeEach(() => serveStatus(TWO_CAMERAS));

  it('shows the overlay worded for it, reopens the stream and says so once in a neutral toast', async () => {
    let reopened = 0;
    render(<Viewer id={101} reopen={() => (reopened += 1)} />);
    await screen.findByRole('group', { name: 'Live view camera' });
    expect(screen.queryByRole('status')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));

    expect(await screen.findByText('Switched to Chamber elsewhere')).toBeInTheDocument();
    expect(
      screen.getByText('Live view changed to Chamber.'),
    ).toBeInTheDocument();
    expect(reopened).toBe(1);

    // Until the new camera's first frame.
    fireEvent.click(screen.getByRole('button', { name: 'frame' }));
    await waitFor(() => expect(screen.queryByText('Switched to Chamber elsewhere')).toBeNull());
  });

  it('does not take a switch from this page for one made elsewhere', async () => {
    server.use(http.post('/api/v1/printers/:id/camera/liveview', () => HttpResponse.json({ active_camera: 'chamber' })));
    render(<Viewer id={102} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Chamber' }));

    expect(await screen.findByText('Live view: Chamber. Bambu Studio and Handy switched too.')).toBeInTheDocument();
    expect(screen.getByText('Switching to Chamber…')).toBeInTheDocument();
    expect(screen.queryByText(/elsewhere/)).toBeNull();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();
  });

  it('is not fooled by a reconnect: no camera, then the same one again', async () => {
    let reopened = 0;
    render(<Viewer id={103} reopen={() => (reopened += 1)} />);
    await screen.findByRole('group', { name: 'Live view camera' });
    fireEvent.click(screen.getByRole('button', { name: 'push disconnected' }));
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'push birdseye' }));
    await settle();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();
    expect(screen.queryByText(/elsewhere/)).toBeNull();
    expect(reopened).toBe(0);
  });

  it('takes a status push that beats the answer for this page\'s switch, and still reports a later one elsewhere', async () => {
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
    render(<Viewer id={104} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Chamber' }));
    await waitFor(() => expect(endpoint.calls).toEqual(['chamber']));

    // The printer's report reaches the websocket before the HTTP answer.
    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    await settle();
    await endpoint.release();
    expect(await screen.findByText('Live view: Chamber. Bambu Studio and Handy switched too.')).toBeInTheDocument();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();

    // Then someone else switches away and back: both are theirs.
    fireEvent.click(screen.getByRole('button', { name: 'push birdseye' }));
    expect(await screen.findByText('Live view changed to BirdsEye.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    expect(await screen.findByText('Live view changed to Chamber.')).toBeInTheDocument();
  });

  it('takes a late switch after an unconfirmed one as this page\'s: the error gives way to the success message', async () => {
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', ({ request }) => {
        calls.push(new URL(request.url).searchParams.get('camera') ?? '');
        return HttpResponse.json({ detail: 'The printer did not confirm the camera switch' }, { status: 504 });
      }),
    );
    render(<Viewer id={105} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Chamber' }));
    const tryAgain = await screen.findByRole('button', { name: 'Try again' });

    // The printer switches after all, a moment after the 504.
    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    await settle();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();

    // The error and its Try again (nothing left to switch) give way to the
    // usual success message.
    expect(await screen.findByText('Live view: Chamber. Bambu Studio and Handy switched too.')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/did not confirm/)).toBeNull());
    expect(tryAgain).not.toBeInTheDocument();
    expect(calls).toEqual(['chamber']);
  });

  it('ignores the live view on a printer whose viewer shows an external camera', async () => {
    let reopened = 0;
    render(<Viewer id={107} externalCamera reopen={() => (reopened += 1)} />);
    await screen.findByRole('button', { name: 'push chamber' });
    await settle();

    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    await settle();

    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();
    expect(reopened).toBe(0);
  });

  it('does not take a status fetch from before this page\'s switch for a switch back made elsewhere', async () => {
    // The status the GET read before the switch, answered after it.
    let releaseGet: () => void = () => {};
    let gets = 0;
    server.use(
      http.get('/api/v1/printers/:id/status', async () => {
        gets += 1;
        if (gets > 1) {
          await new Promise<void>((resolve) => {
            releaseGet = resolve;
          });
        }
        return HttpResponse.json(TWO_CAMERAS);
      }),
    );
    const endpoint = gatedSwitch(() => HttpResponse.json({ active_camera: 'chamber' }));
    render(<Viewer id={108} />);
    const chamber = await screen.findByRole('button', { name: 'Chamber' });
    fireEvent.click(screen.getByRole('button', { name: 'refetch status' }));
    await waitFor(() => expect(gets).toBe(2));

    fireEvent.click(chamber);
    await waitFor(() => expect(endpoint.calls).toEqual(['chamber']));
    await endpoint.release();
    expect(await screen.findByText('Live view: Chamber. Bambu Studio and Handy switched too.')).toBeInTheDocument();

    await act(async () => releaseGet());
    await settle();
    expect(screen.queryByText(/elsewhere/)).toBeNull();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();
    expect(chamber).toHaveAttribute('aria-pressed', 'true');
  });

  it('says nothing from a surface that shows no video', async () => {
    function Hidden() {
      const { data: status } = useQuery({ queryKey: ['printerStatus', 106], queryFn: () => api.getPrinterStatus(106) });
      const { switchingTo } = useCameraSwitching(106, status?.active_camera, () => {}, false);
      return (
        <>
          {switchingTo && <CameraSwitchingOverlay camera={switchingTo} />}
          <StatusPush id={106} />
          <span>{status?.active_camera}</span>
        </>
      );
    }
    render(<Hidden />);
    await screen.findByText('birdseye');
    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    await screen.findByText('chamber');
    await settle();
    expect(screen.queryByText(/Live view changed to/)).toBeNull();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('says so in one toast for the printer, not one per viewer of it on the page (#3870)', async () => {
    // A Cam Wall tile and the floating viewer of one printer, side by side.
    function SecondViewer() {
      const { data: status } = useQuery({ queryKey: ['printerStatus', 109], queryFn: () => api.getPrinterStatus(109) });
      const { switchingTo, elsewhere } = useCameraSwitching(109, status?.active_camera, () => {});
      return switchingTo ? <CameraSwitchingOverlay camera={switchingTo} elsewhere={elsewhere} /> : null;
    }
    render(
      <>
        <Viewer id={109} />
        <SecondViewer />
      </>,
    );
    await screen.findByRole('group', { name: 'Live view camera' });
    await settle();

    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));

    // Both viewers show the switch on their picture...
    await waitFor(() => expect(screen.getAllByText('Switched to Chamber elsewhere')).toHaveLength(2));
    await settle();
    // ...and the page says it once.
    expect(screen.getAllByText('Live view changed to Chamber.')).toHaveLength(1);
  });

  it('takes the overlay down after 8 s when the new camera\'s first frame never arrives (#3870)', async () => {
    render(<Viewer id={110} />);
    await screen.findByRole('group', { name: 'Live view camera' });
    await settle();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    onTestFinished(() => {
      vi.useRealTimers();
    });

    fireEvent.click(screen.getByRole('button', { name: 'push chamber' }));
    expect(await screen.findByText('Switched to Chamber elsewhere')).toBeInTheDocument();

    // No frame: still up a while...
    await act(async () => {
      vi.advanceTimersByTime(7000);
    });
    expect(screen.getByText('Switched to Chamber elsewhere')).toBeInTheDocument();
    // ...but not for ever.
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    expect(screen.queryByText('Switched to Chamber elsewhere')).toBeNull();
  });

  it('words the overlay text white, readable over the picture', () => {
    render(<CameraSwitchingOverlay camera="birdseye" />);
    expect(screen.getByText('Switching to BirdsEye…')).toHaveClass('text-white');
  });
});
