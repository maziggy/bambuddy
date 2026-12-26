import type React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useQuery } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { AiDetectionModal } from '../../components/AiDetectionModal';
import { api, setAuthToken } from '../../api/client';

const limitDetection = {
  class: 'error',
  frame_count: 0,
  print_quality: null,
  error: 'Remote quota error',
  error_code: 'OE_FREE_USAGE_LIMIT_REACHED',
};

afterEach(() => setAuthToken(null));

describe('AiDetectionModal usage limit', () => {
  it('uses a structured printer error code and clears the notice when that printer recovers', async () => {
    const { rerender } = render(<AiDetectionModal printerName="X1 Carbon" detection={limitDetection} lastError={null} onClose={vi.fn()} />);

    expect(await screen.findByText('Usage limit reached.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Set up billing to continue' })).toHaveAttribute('href', 'https://octoeverywhere.com/gadgetapi');
    expect(screen.queryByText('Remote quota error')).not.toBeInTheDocument();

    rerender(<AiDetectionModal printerName="X1 Carbon" detection={{ class: 'safe', frame_count: 1, print_quality: 10, error: null, error_code: null }} lastError={null} onClose={vi.fn()} />);
    expect(screen.queryByText('Usage limit reached.')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /set up billing/i })).not.toBeInTheDocument();
    expect(screen.getByText('10/10')).toBeInTheDocument();
  });

  it('uses the global reason and code together when this printer has no error', async () => {
    render(<AiDetectionModal printerName="X1 Carbon" lastError="Remote global error" lastErrorCode="OE_FREE_USAGE_LIMIT_REACHED" onClose={vi.fn()} />);

    expect(await screen.findByText('Usage limit reached.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Set up billing to continue' })).toBeInTheDocument();
    expect(screen.queryByText('Remote global error')).not.toBeInTheDocument();
  });

  it('does not attach another printer’s usage-limit code to this printer’s camera error', async () => {
    render(<AiDetectionModal
      printerName="X1 Carbon"
      detection={{ ...limitDetection, error: 'Camera unavailable', error_code: null }}
      lastError="Another printer reached its usage limit"
      lastErrorCode="OE_FREE_USAGE_LIMIT_REACHED"
      onClose={vi.fn()}
    />);

    expect(await screen.findByText('Camera unavailable')).toBeInTheDocument();
    expect(screen.queryByText('Usage limit reached.')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /set up billing/i })).not.toBeInTheDocument();
  });

  it('does not infer a usage-limit error from unstructured text', async () => {
    render(<AiDetectionModal printerName="X1 Carbon" lastError="OE_FREE_USAGE_LIMIT_REACHED" onClose={vi.fn()} />);

    expect(await screen.findByText('OE_FREE_USAGE_LIMIT_REACHED')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /set up billing/i })).not.toBeInTheDocument();
  });

  it.each([
    [[], false],
    [['settings:read'], true],
  ])('respects settings:read permission for quota details and the billing setup link (%j)', async (permissions, canRead) => {
    setAuthToken('test-token', 'session');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () => HttpResponse.json({ id: 2, username: 'viewer', is_admin: false, permissions })),
    );
    render(<AiDetectionModal printerName="X1 Carbon" detection={limitDetection} lastError={null} onClose={vi.fn()} />);

    if (canRead) {
      expect(await screen.findByText('Usage limit reached.')).toBeInTheDocument();
      expect(screen.getByRole('link', { name: /set up billing/i })).toBeInTheDocument();
    } else {
      await waitFor(() => expect(screen.queryByText('Usage limit reached.')).not.toBeInTheDocument());
      expect(screen.queryByRole('link', { name: /set up billing/i })).not.toBeInTheDocument();
    }
    expect(screen.getByText('Not checking')).toBeInTheDocument();
  });
});

describe('AiDetectionModal paused for the camera (#3870)', () => {
  // A non-settings viewer gets the code but not the backend's reason string.
  const paused = { class: 'error', frame_count: 0, print_quality: null, error: null, error_code: 'camera_not_live' };
  const status = { connected: true, cameras: ['chamber', 'birdseye'], active_camera: 'birdseye' } as const;

  function renderPaused(extra: Partial<React.ComponentProps<typeof AiDetectionModal>> = {}) {
    return render(
      <AiDetectionModal
        printerName="H2D"
        printerId={3}
        status={{ ...status, cameras: [...status.cameras] }}
        detectionCamera={null}
        detection={paused}
        lastError={null}
        onClose={vi.fn()}
        {...extra}
      />,
    );
  }

  function withPermissions(permissions: string[]) {
    setAuthToken('test-token', 'session');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () => HttpResponse.json({ id: 2, username: 'viewer', is_admin: false, permissions })),
    );
  }

  it('says detection is paused, not failing, and switches back to its camera in one click', async () => {
    const calls: string[] = [];
    server.use(
      http.post('/api/v1/printers/:id/camera/liveview', ({ request }) => {
        calls.push(new URL(request.url).searchParams.get('camera') ?? '');
        return HttpResponse.json({ active_camera: 'chamber' });
      }),
    );
    renderPaused();

    expect(await screen.findByText('Detection is paused')).toBeInTheDocument();
    expect(
      screen.getByText('It reads the Chamber camera, but BirdsEye is live. It resumes once Chamber is live again.'),
    ).toBeInTheDocument();
    // Names its subject: a bare "Paused" read as the print's state.
    expect(screen.getByText('Detection paused')).toBeInTheDocument();
    expect(screen.queryByText('Last error')).not.toBeInTheDocument();
    // The switch is everyone's: said before the click, not only in the toast.
    expect(screen.getByText('Bambu Studio and Handy switch too.')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Switch to Chamber' }));
    await waitFor(() => expect(calls).toEqual(['chamber']));
  });

  it('says detection resumes once the switch put its camera back live', async () => {
    // The status the way the printer card has it, from the query the switch writes to.
    function FromStatusQuery() {
      const { data } = useQuery({ queryKey: ['printerStatus', 3], queryFn: () => api.getPrinterStatus(3) });
      return (
        <AiDetectionModal printerName="H2D" printerId={3} status={data} detectionCamera={null} detection={paused} lastError={null} onClose={vi.fn()} />
      );
    }
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ ...status, cameras: [...status.cameras] })),
      http.post('/api/v1/printers/:id/camera/liveview', () => HttpResponse.json({ active_camera: 'chamber' })),
    );
    render(<FromStatusQuery />);

    const button = await screen.findByRole('button', { name: 'Switch to Chamber' });
    button.focus();
    await userEvent.keyboard('{Enter}');

    // Detection still reports the pause until its next check: the modal says
    // it is resuming, not paused, in its title and status row.
    expect(await screen.findByText('Chamber is live again. Detection resumes with its next check.')).toBeInTheDocument();
    expect(screen.getByText('Resuming detection')).toBeInTheDocument();
    expect(screen.queryByText('Detection is paused')).not.toBeInTheDocument();
    expect(screen.getByText('Resuming…')).toBeInTheDocument();
    expect(screen.queryByText('Detection paused')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Switch to/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/but BirdsEye is live/)).not.toBeInTheDocument();
    // The button the keyboard was on is gone: focus is on the notice's heading.
    expect(screen.getByText('Resuming detection')).toHaveFocus();
  });

  it('has detection read the live camera instead, for a user who may edit printers', async () => {
    const patches: Record<string, unknown>[] = [];
    server.use(
      http.patch('/api/v1/printers/:id', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        patches.push(body);
        return HttpResponse.json({ id: 3, name: 'H2D', detection_camera: body.detection_camera });
      }),
    );
    const { rerender } = renderPaused();

    await userEvent.click(await screen.findByRole('button', { name: 'Use BirdsEye for detection instead' }));
    await waitFor(() => expect(patches).toEqual([{ detection_camera: 'birdseye' }]));

    // The card passes the saved camera back in from the printers query.
    rerender(
      <AiDetectionModal
        printerName="H2D"
        printerId={3}
        status={{ ...status, cameras: [...status.cameras] }}
        detectionCamera="birdseye"
        detection={paused}
        lastError={null}
        onClose={vi.fn()}
      />,
    );
    expect(
      await screen.findByText('Detection now reads the BirdsEye camera. It resumes with its next check.'),
    ).toBeInTheDocument();
    expect(screen.getByText('Resuming detection')).toBeInTheDocument();
  });

  it('words a later pause resolved by switching back as resuming, not as reading the live camera', async () => {
    server.use(
      http.patch('/api/v1/printers/:id', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: 3, name: 'H2D', detection_camera: body.detection_camera });
      }),
    );
    const { rerender } = renderPaused();
    await userEvent.click(await screen.findByRole('button', { name: 'Use BirdsEye for detection instead' }));

    const withLive = (active_camera: 'chamber' | 'birdseye') => (
      <AiDetectionModal
        printerName="H2D"
        printerId={3}
        status={{ ...status, cameras: [...status.cameras], active_camera }}
        detectionCamera="birdseye"
        detection={paused}
        lastError={null}
        onClose={vi.fn()}
      />
    );
    rerender(withLive('birdseye'));
    expect(
      await screen.findByText('Detection now reads the BirdsEye camera. It resumes with its next check.'),
    ).toBeInTheDocument();

    // Someone switches to the chamber camera: paused again, then back on BirdsEye.
    rerender(withLive('chamber'));
    expect(
      await screen.findByText('It reads the BirdsEye camera, but Chamber is live. It resumes once BirdsEye is live again.'),
    ).toBeInTheDocument();
    rerender(withLive('birdseye'));
    expect(await screen.findByText('BirdsEye is live again. Detection resumes with its next check.')).toBeInTheDocument();
    expect(screen.queryByText(/Detection now reads/)).not.toBeInTheDocument();
  });

  it('leaves out the "problem below" hint: the pause is no problem, and the notice below says why', async () => {
    renderPaused();
    expect(await screen.findByText('Detection is paused')).toBeInTheDocument();
    expect(screen.queryByText(/Detection resumes automatically once the problem below is fixed/)).not.toBeInTheDocument();
  });

  it('saves the detection camera once, however often the button is clicked while it saves', async () => {
    const patches: Record<string, unknown>[] = [];
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.patch('/api/v1/printers/:id', async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        patches.push(body);
        await answered;
        return HttpResponse.json({ id: 3, name: 'H2D', detection_camera: body.detection_camera });
      }),
    );
    renderPaused();
    const button = await screen.findByRole('button', { name: 'Use BirdsEye for detection instead' });

    await userEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute('aria-busy', 'true'));
    await userEvent.click(button);
    release();

    await waitFor(() => expect(button).not.toHaveAttribute('aria-busy'));
    await new Promise((r) => setTimeout(r, 50));
    expect(patches).toEqual([{ detection_camera: 'birdseye' }]);
  });

  it('offers no detection camera change without printers:update', async () => {
    withPermissions(['printers:read', 'camera:view', 'printers:control']);
    renderPaused();
    await screen.findByRole('button', { name: 'Switch to Chamber' });
    expect(screen.queryByRole('button', { name: /for detection instead/ })).not.toBeInTheDocument();
  });

  it('names the cameras the other way round for a printer set to BirdsEye', async () => {
    renderPaused({ detectionCamera: 'birdseye', status: { connected: true, cameras: ['chamber', 'birdseye'], active_camera: 'chamber' } });
    expect(
      await screen.findByText('It reads the BirdsEye camera, but Chamber is live. It resumes once BirdsEye is live again.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Switch to BirdsEye' })).toBeInTheDocument();
  });

  it('shows the notice to a viewer without settings:read, saying who can switch back without printers:control', async () => {
    withPermissions(['printers:read', 'camera:view']);
    renderPaused();

    expect(await screen.findByText('Detection is paused')).toBeInTheDocument();
    // A sentence, not a disabled button whose reason only a tooltip gave.
    expect(await screen.findByText('You do not have permission to control printers')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Switch to Chamber' })).not.toBeInTheDocument();
  });

  it('enables the switch with printers:control', async () => {
    withPermissions(['printers:read', 'camera:view', 'printers:control']);
    renderPaused();

    const button = await screen.findByRole('button', { name: 'Switch to Chamber' });
    await waitFor(() => expect(button).not.toBeDisabled());
  });
});
