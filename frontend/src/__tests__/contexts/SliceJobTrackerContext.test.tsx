/**
 * Tests for SliceJobTrackerProvider's persistent progress toast.
 *
 * The tracker shows a persistent loading toast (`slice-job-{id}`) that
 * updates every second with elapsed time + phase label, then is replaced
 * by a transient success/error toast on terminal state. Without the
 * persistent toast, long slices on large models produce a "is it still
 * running?" UX gap between the start toast and the completion toast.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ToastProvider } from '../../contexts/ToastContext';
import { SliceJobTrackerProvider, useSliceJobTracker } from '../../contexts/SliceJobTrackerContext';
import { api } from '../../api/client';

vi.mock('../../api/client', () => ({
  api: {
    getSliceJob: vi.fn(),
  },
}));

const mockApi = api as unknown as { getSliceJob: ReturnType<typeof vi.fn> };

// "Add to queue" (#3880) is only offered to users who may queue prints (and, for an archive, reprint it).
let mockCanQueue = true;
let mockCanReprint = true;
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => ({
      hasPermission: (p: string) =>
        p === 'queue:create' ? mockCanQueue : p.startsWith('archives:reprint') ? mockCanReprint : true,
    }),
  };
});

// The real print dialog is covered by its own tests; here we only need to see what it was opened for.
vi.mock('../../components/PrintModal', () => ({
  PrintModal: (props: { libraryFileId?: number; archiveId?: number; archiveName: string; mode: string }) => (
    <div data-testid="print-modal">
      {props.mode}|file={props.libraryFileId ?? ''}|archive={props.archiveId ?? ''}|{props.archiveName}
    </div>
  ),
}));

function Wrapper({ children }: { children: ReactNode }) {
  // A fresh QueryClient per test so invalidateQueries calls don't leak
  // between tests.
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <SliceJobTrackerProvider>{children}</SliceJobTrackerProvider>
      </ToastProvider>
    </QueryClientProvider>
  );
}

function TrackTrigger({ id, name }: { id: number; name: string }) {
  const { trackJob } = useSliceJobTracker();
  return (
    <button onClick={() => trackJob(id, 'libraryFile', name)}>
      track-{id}
    </button>
  );
}

describe('SliceJobTrackerProvider — persistent progress toast', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders a persistent toast immediately when a job is tracked', () => {
    // Job stays running indefinitely — completion path is its own test.
    mockApi.getSliceJob.mockResolvedValue({
      job_id: 1,
      status: 'running',
      kind: 'library_file',
      source_id: 100,
      source_name: 'BigCube.stl',
      created_at: new Date().toISOString(),
      started_at: new Date().toISOString(),
      completed_at: null,
    });

    render(
      <Wrapper>
        <TrackTrigger id={1} name="BigCube.stl" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-1').click();
    });

    // Initial frame: the "Queued" phase before the first poll lands. The
    // toast must be on screen at t=0 without waiting for any tick.
    expect(screen.getByText(/BigCube\.stl/)).toBeDefined();
    expect(screen.getByText(/0s/)).toBeDefined();
  });

  it('updates elapsed time each second while the job is running', async () => {
    let resolveFirstPoll: () => void = () => {};
    const firstPollLanded = new Promise<void>((resolve) => {
      resolveFirstPoll = resolve;
    });

    mockApi.getSliceJob.mockImplementation(async () => {
      resolveFirstPoll();
      return {
        job_id: 2,
        status: 'running',
        kind: 'library_file',
        source_id: 101,
        source_name: 'TallTower.stl',
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: null,
      };
    });

    render(
      <Wrapper>
        <TrackTrigger id={2} name="TallTower.stl" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-2').click();
    });

    // Advance fake time past the 1.5s poll so the phase flips
    // pending→running before we check the message.
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await firstPollLanded;
    // Let any pending promise microtasks drain on the test loop.
    await act(async () => {
      await Promise.resolve();
    });

    // Tick another 5 seconds — elapsed should now be ~6s total since
    // the start, and the toast must reflect it.
    act(() => {
      vi.advanceTimersByTime(5000);
    });

    // 1500ms (poll) + 5000ms (tick) = 6500ms ≈ 6s rounded down.
    expect(screen.getByText(/6s/)).toBeDefined();
    expect(screen.getByText(/TallTower\.stl/)).toBeDefined();
  });

  it('replaces the persistent toast with a transient success toast on completion', async () => {
    let pollCount = 0;
    mockApi.getSliceJob.mockImplementation(async () => {
      pollCount += 1;
      // First poll: running. Second poll: completed.
      if (pollCount === 1) {
        return {
          job_id: 3,
          status: 'running',
          kind: 'library_file',
          source_id: 102,
          source_name: 'Done.stl',
          created_at: new Date().toISOString(),
          started_at: new Date().toISOString(),
          completed_at: null,
        };
      }
      return {
        job_id: 3,
        status: 'completed',
        kind: 'library_file',
        source_id: 102,
        source_name: 'Done.stl',
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: new Date().toISOString(),
      };
    });

    render(
      <Wrapper>
        <TrackTrigger id={3} name="Done.stl" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-3').click();
    });

    // Drive both polls (each 1.5s). After the second, completeJob should
    // dismiss the persistent toast and show the transient success toast.
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // The progress toast text "Slicing Done.stl —" / "Queued: Done.stl"
    // should be gone; the success toast "Sliced Done.stl" should be up.
    expect(screen.queryByText(/Slicing Done\.stl —/)).toBeNull();
    expect(screen.queryByText(/Queued: Done\.stl/)).toBeNull();
    expect(screen.getByText(/Sliced Done\.stl/)).toBeDefined();
  });

  const platesResults = {
    library_file: { library_file_id: 7, library_file_ids: [7, 8, 9] },
    archive: { archive_id: 7, archive_ids: [7, 8, 9] },
  } as const;

  it.each(['library_file', 'archive'] as const)(
    'says how many files a one-file-per-plate slice of a %s made (#2818)',
    async (kind) => {
      let pollCount = 0;
      mockApi.getSliceJob.mockImplementation(async () => {
        pollCount += 1;
        const base = {
          job_id: 31,
          kind,
          source_id: 102,
          source_name: 'Multi.3mf',
          created_at: new Date().toISOString(),
          started_at: new Date().toISOString(),
        };
        if (pollCount === 1) return { ...base, status: 'running' as const, completed_at: null };
        return {
          ...base,
          status: 'completed' as const,
          completed_at: new Date().toISOString(),
          result: {
            ...platesResults[kind],
            name: 'Multi - plate 1.gcode.3mf',
            print_time_seconds: 600,
            filament_used_g: 5,
            filament_used_mm: 1600,
            used_embedded_settings: false,
          },
        };
      });

      render(
        <Wrapper>
          <TrackTrigger id={31} name="Multi.3mf" />
        </Wrapper>,
      );
      act(() => {
        screen.getByText('track-31').click();
      });
      await act(async () => {
        vi.advanceTimersByTime(1500);
      });
      await act(async () => {
        await Promise.resolve();
      });
      await act(async () => {
        vi.advanceTimersByTime(1500);
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(/Sliced Multi\.3mf into 3 files/)).toBeDefined();
    },
  );

  it('replaces the persistent toast with a transient error toast on failure', async () => {
    let pollCount = 0;
    mockApi.getSliceJob.mockImplementation(async () => {
      pollCount += 1;
      if (pollCount === 1) {
        return {
          job_id: 4,
          status: 'running',
          kind: 'library_file',
          source_id: 103,
          source_name: 'Broken.stl',
          created_at: new Date().toISOString(),
          started_at: new Date().toISOString(),
          completed_at: null,
        };
      }
      return {
        job_id: 4,
        status: 'failed',
        kind: 'library_file',
        source_id: 103,
        source_name: 'Broken.stl',
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: new Date().toISOString(),
        error_status: 500,
        error_detail: 'sidecar segfault',
      };
    });

    render(
      <Wrapper>
        <TrackTrigger id={4} name="Broken.stl" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-4').click();
    });

    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByText(/Slicing Broken\.stl —/)).toBeNull();
    // The failure detail must surface in the toast — generic "failed"
    // strings stripped of the sidecar reason were the original UX
    // complaint that motivated `_format_sidecar_error` on the backend.
    expect(screen.getByText(/sidecar segfault/)).toBeDefined();
  });

  // The backend now exposes a `progress` field on each slice-job poll
  // result, fed by the sidecar's --pipe channel. When a useful frame
  // is present the toast must show "{name} — {stage} ({percent}%) —
  // {elapsed}" so the user sees concrete progress instead of a wall of
  // elapsed time.
  it('weaves stage + percent into the toast when the sidecar reports progress', async () => {
    let pollCount = 0;
    mockApi.getSliceJob.mockImplementation(async () => {
      pollCount += 1;
      // First poll: running with a useful progress frame.
      if (pollCount === 1) {
        return {
          job_id: 7,
          status: 'running',
          kind: 'library_file',
          source_id: 200,
          source_name: 'Helmet.3mf',
          created_at: new Date().toISOString(),
          started_at: new Date().toISOString(),
          completed_at: null,
          progress: {
            stage: 'Generating G-code',
            total_percent: 75,
            plate_percent: 80,
            plate_index: 1,
            plate_count: 1,
            updated_at: Date.now(),
          },
        };
      }
      // Subsequent polls keep the same frame so the test loop stays stable.
      return {
        job_id: 7,
        status: 'running',
        kind: 'library_file',
        source_id: 200,
        source_name: 'Helmet.3mf',
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: null,
        progress: {
          stage: 'Generating G-code',
          total_percent: 75,
          plate_percent: 80,
          plate_index: 1,
          plate_count: 1,
          updated_at: Date.now(),
        },
      };
    });

    render(
      <Wrapper>
        <TrackTrigger id={7} name="Helmet.3mf" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-7').click();
    });

    // Drive the 1.5s poll so the progress frame lands in the ref, then
    // tick the 1s renderer so the toast picks it up.
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    // Toast contains the stage + percent + filename.
    const text = screen.getByText(/Generating G-code/);
    expect(text.textContent).toMatch(/Helmet\.3mf/);
    expect(text.textContent).toMatch(/75%/);
  });

  it('shows "Plate X of Y" prefix when the snapshot carries multi-plate loop fields (#1493)', async () => {
    // Cross-class slice-all wraps each per-plate sub-slice's progress
    // snapshot with multi_plate_index / multi_plate_count so the toast
    // surfaces loop position alongside the slicer's stage message.
    mockApi.getSliceJob.mockResolvedValue({
      job_id: 9,
      status: 'running',
      kind: 'library_file',
      source_id: 300,
      source_name: 'Mewtwo.3mf',
      created_at: new Date().toISOString(),
      started_at: new Date().toISOString(),
      completed_at: null,
      progress: {
        stage: 'Generating G-code',
        total_percent: 47,
        plate_percent: 47,
        plate_index: 2,
        plate_count: 5,
        updated_at: Date.now(),
        multi_plate_index: 2,
        multi_plate_count: 5,
      },
    });

    render(
      <Wrapper>
        <TrackTrigger id={9} name="Mewtwo.3mf" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-9').click();
    });

    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    // The augmented toast carries the "Plate 2 of 5" prefix.
    const text = screen.getByText(/Plate 2 of 5/);
    expect(text.textContent).toMatch(/Mewtwo\.3mf/);
    expect(text.textContent).toMatch(/Generating G-code/);
    expect(text.textContent).toMatch(/47%/);
  });

  it('does NOT add the "Plate X of Y" prefix when the loop fields are absent', async () => {
    // Sanity: a normal single-plate slice (no slice-all loop) still
    // renders the existing progress message, no "Plate" prefix.
    mockApi.getSliceJob.mockResolvedValue({
      job_id: 10,
      status: 'running',
      kind: 'library_file',
      source_id: 301,
      source_name: 'Single.3mf',
      created_at: new Date().toISOString(),
      started_at: new Date().toISOString(),
      completed_at: null,
      progress: {
        stage: 'Generating G-code',
        total_percent: 50,
        plate_percent: 50,
        plate_index: 1,
        plate_count: 1,
        updated_at: Date.now(),
      },
    });

    render(
      <Wrapper>
        <TrackTrigger id={10} name="Single.3mf" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-10').click();
    });

    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    expect(screen.queryByText(/Plate \d+ of \d+/)).toBeNull();
    const text = screen.getByText(/Generating G-code/);
    expect(text.textContent).toMatch(/Single\.3mf/);
  });

  it('falls back to elapsed-time message when progress is null', async () => {
    // Sidecar without --pipe support / pre-progress feature: state.progress
    // stays null and the toast shows the existing "Slicing X — 47s" text.
    mockApi.getSliceJob.mockResolvedValue({
      job_id: 8,
      status: 'running',
      kind: 'library_file',
      source_id: 201,
      source_name: 'OldSidecar.3mf',
      created_at: new Date().toISOString(),
      started_at: new Date().toISOString(),
      completed_at: null,
      progress: null,
    });

    render(
      <Wrapper>
        <TrackTrigger id={8} name="OldSidecar.3mf" />
      </Wrapper>,
    );

    act(() => {
      screen.getByText('track-8').click();
    });

    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });

    // The "Slicing X — Ns" / "Queued: X — Ns" fallback must still render
    // — the absence of progress mustn't blank the toast.
    expect(screen.getByText(/OldSidecar\.3mf/)).toBeDefined();
    // No progress percent is shown when null.
    expect(screen.queryByText(/%/)).toBeNull();
  });
});

describe('SliceJobTrackerProvider — one completion per job', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  /** A QueryClient whose invalidateQueries is counted. completeJob calls it
   * twice (library-files + archives), so the counter divided by two is the
   * number of times the terminal state was handled — a direct count that
   * doesn't depend on how long a transient toast happens to stay on screen. */
  function countingWrapper(counter: { n: number }) {
    return function Counting({ children }: { children: ReactNode }) {
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const original = queryClient.invalidateQueries.bind(queryClient);
      queryClient.invalidateQueries = ((...args: Parameters<typeof original>) => {
        counter.n += 1;
        return original(...args);
      }) as typeof queryClient.invalidateQueries;
      return (
        <QueryClientProvider client={queryClient}>
          <ToastProvider>
            <SliceJobTrackerProvider>{children}</SliceJobTrackerProvider>
          </ToastProvider>
        </QueryClientProvider>
      );
    };
  }

  it('handles completion once when the backend stalls for many poll intervals', async () => {
    // The reported symptom: a single slice produced a stream of "Sliced X"
    // toasts, more than ten of them, arriving one poll interval apart.
    //
    // setInterval does not await an async callback. Slicing a large project
    // blocks the backend for seconds (zip parsing and output assembly are
    // synchronous), so poll ticks piled up behind one stalled request —
    // each holding a snapshot taken while the job was still active. When
    // the backend recovered they all resolved 'completed' at once and each
    // one ran the completion path. A 20s stall against the 1.5s interval
    // stacks ~14 of them, which is the observed magnitude.
    const STALL_MS = 20_000;
    let polls = 0;
    mockApi.getSliceJob.mockImplementation(async () => {
      polls += 1;
      await new Promise((resolve) => setTimeout(resolve, STALL_MS));
      return {
        job_id: 30,
        status: 'completed',
        kind: 'library_file',
        source_id: 300,
        source_name: 'Stalled.3mf',
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: new Date().toISOString(),
      };
    });

    const counter = { n: 0 };
    const Counting = countingWrapper(counter);
    render(
      <Counting>
        <TrackTrigger id={30} name="Stalled.3mf" />
      </Counting>,
    );

    act(() => {
      screen.getByText('track-30').click();
    });

    // Well past the stall, so every tick that could have piled up has had
    // its chance to resolve.
    for (let i = 0; i < 200; i += 1) {
      await act(async () => {
        vi.advanceTimersByTime(200);
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
    }

    expect(counter.n / 2).toBe(1);
    // The in-flight guard also has to stop the pile-up itself, not just its
    // visible consequence: a stalled backend must not be handed a fresh
    // request every 1.5s. One poll starts, one more can start after it
    // resolves and the job is already gone.
    expect(polls).toBeLessThanOrEqual(2);
  });

  it('handles the slower of two jobs once when the first one restarts the poller', async () => {
    // The in-flight guard alone does not cover this. Two jobs are tracked;
    // the first completes while the second's request is still open. That
    // completion changes the tracked count, so the polling effect tears
    // down and starts a fresh interval — with its own in-flight flag —
    // while the previous round is still parked on the second job's await.
    // Both rounds then see 'completed' for it, and the job reports itself
    // twice unless the abandoned round notices it was cancelled or the
    // completion path refuses the repeat. Either guard alone closes this;
    // both are kept, so removing one still passes and removing both fails.
    mockApi.getSliceJob.mockImplementation(async (id: number) => {
      const base = {
        kind: 'library_file' as const,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        completed_at: new Date().toISOString(),
      };
      if (id === 40) {
        return { ...base, job_id: 40, status: 'completed', source_id: 400, source_name: 'Fast.3mf' };
      }
      await new Promise((resolve) => setTimeout(resolve, 6000));
      return { ...base, job_id: 41, status: 'completed', source_id: 401, source_name: 'Slow.3mf' };
    });

    const counter = { n: 0 };
    const Counting = countingWrapper(counter);
    render(
      <Counting>
        <TrackTrigger id={40} name="Fast.3mf" />
        <TrackTrigger id={41} name="Slow.3mf" />
      </Counting>,
    );

    act(() => {
      screen.getByText('track-40').click();
      screen.getByText('track-41').click();
    });

    for (let i = 0; i < 100; i += 1) {
      await act(async () => {
        vi.advanceTimersByTime(200);
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
    }

    // Exactly two completions: one per job, neither repeated.
    expect(counter.n / 2).toBe(2);
  });

  it('still completes a job tracked again under the same id', async () => {
    // The finished-id set must not turn into a permanent block list: a
    // re-tracked id has to reach the completion path again.
    mockApi.getSliceJob.mockResolvedValue({
      job_id: 32,
      status: 'completed',
      kind: 'library_file',
      source_id: 302,
      source_name: 'Again.3mf',
      created_at: new Date().toISOString(),
      started_at: new Date().toISOString(),
      completed_at: new Date().toISOString(),
    });

    const counter = { n: 0 };
    const Counting = countingWrapper(counter);
    render(
      <Counting>
        <TrackTrigger id={32} name="Again.3mf" />
      </Counting>,
    );

    for (let round = 0; round < 2; round += 1) {
      act(() => {
        screen.getByText('track-32').click();
      });
      for (let i = 0; i < 3; i += 1) {
        await act(async () => {
          vi.advanceTimersByTime(1500);
        });
        await act(async () => {
          await Promise.resolve();
          await Promise.resolve();
        });
      }
    }

    expect(counter.n / 2).toBe(2);
  });
});

describe('SliceJobTrackerProvider — "Add to queue" on the finished toast (#3880)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    mockCanQueue = true;
    mockCanReprint = true;
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  const completedWith = (result: Record<string, unknown> | undefined, kind: 'library_file' | 'archive' = 'library_file') => ({
    job_id: 7,
    status: 'completed',
    kind,
    source_id: 200,
    source_name: 'Part.3mf',
    created_at: new Date().toISOString(),
    started_at: new Date().toISOString(),
    completed_at: new Date().toISOString(),
    progress: null,
    result,
  });

  async function runToCompletion() {
    render(
      <Wrapper>
        <TrackTrigger id={7} name="Part.3mf" />
      </Wrapper>,
    );
    act(() => {
      screen.getByText('track-7').click();
    });
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
  }

  it('offers "Add to queue" and opens the print dialog for the file the slice produced', async () => {
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ library_file_id: 55, name: 'Part (H3C).gcode.3mf', print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }),
    );
    await runToCompletion();

    expect(screen.getByText(/Sliced Part\.3mf/)).toBeDefined();
    const button = screen.getByRole('button', { name: 'Add to queue' });
    expect(screen.queryByTestId('print-modal')).toBeNull();

    act(() => {
      button.click();
    });

    expect(screen.getByTestId('print-modal').textContent).toBe('create|file=55|archive=|Part (H3C).gcode.3mf');
    // Clicking the action also closes the toast.
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });

  it('keeps the finished toast up long enough to click (longer than a plain toast)', async () => {
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ library_file_id: 56, name: 'Part.gcode.3mf', print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }),
    );
    await runToCompletion();

    await act(async () => {
      vi.advanceTimersByTime(5000);
    });
    expect(screen.getByRole('button', { name: 'Add to queue' })).toBeDefined();
    await act(async () => {
      vi.advanceTimersByTime(6000);
    });
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });

  it('opens the dialog on the archive when an archive was re-sliced', async () => {
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ archive_id: 9, name: 'Old print.gcode.3mf', print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }, 'archive'),
    );
    await runToCompletion();

    act(() => {
      screen.getByRole('button', { name: 'Add to queue' }).click();
    });
    expect(screen.getByTestId('print-modal').textContent).toBe('create|file=|archive=9|Old print.gcode.3mf');
  });

  it('shows no "Add to queue" for a re-sliced archive without a reprint permission', async () => {
    mockCanReprint = false;
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ archive_id: 9, name: 'Old print.gcode.3mf', print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }, 'archive'),
    );
    await runToCompletion();

    expect(screen.getByText(/Sliced Part\.3mf/)).toBeDefined();
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });

  it('shows no "Add to queue" to a user without queue:create', async () => {
    mockCanQueue = false;
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ library_file_id: 57, name: 'Part.gcode.3mf', print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }),
    );
    await runToCompletion();

    expect(screen.getByText(/Sliced Part\.3mf/)).toBeDefined();
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });

  it.each([
    ['library_file', { library_file_id: 58, library_file_ids: [58, 59], name: 'Part - plate 1.gcode.3mf' }],
    ['archive', { archive_id: 81, archive_ids: [81, 82], name: 'Part - plate 1.gcode.3mf' }],
  ] as const)('shows no "Add to queue" for a %s sliced into one file per plate (#2818)', async (kind, ids) => {
    // The result's own id is only the first plate's file: queueing it would print plate 1 alone.
    mockApi.getSliceJob.mockResolvedValue(
      completedWith({ ...ids, print_time_seconds: 60, filament_used_g: 1, filament_used_mm: 1, used_embedded_settings: false }, kind),
    );
    await runToCompletion();

    expect(screen.getByText(/Sliced Part\.3mf into 2 files/)).toBeDefined();
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });

  it('shows no "Add to queue" when the job has no result to print', async () => {
    mockApi.getSliceJob.mockResolvedValue(completedWith(undefined));
    await runToCompletion();

    expect(screen.getByText(/Sliced Part\.3mf/)).toBeDefined();
    expect(screen.queryByRole('button', { name: 'Add to queue' })).toBeNull();
  });
});
