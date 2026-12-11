/**
 * A Cam Wall tile shows a queue job heating its printer (#3839): a wall of
 * printers said Finished for the ones working towards their next job.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, screen } from '@testing-library/react';
import { render } from '../utils';
import { CameraTile } from '../../components/CameraTile';

async function settle() {
  await act(async () => {
    await Promise.resolve();
  });
}

const tile = (props: Partial<Parameters<typeof CameraTile>[0]> = {}) => (
  <CameraTile
    printerId={2}
    printerName="H3C"
    mode="off"
    snapshotIntervalMs={5000}
    connected
    statusMode="full"
    printerState="FINISH"
    printName="previous print"
    {...props}
  />
);

describe('CameraTile — queue preheat (#3839)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-02T12:20:00Z'));
    vi.spyOn(global, 'fetch').mockResolvedValue(new Response(null, { status: 200 }));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('says Preheating, with the job heating for, not Finished', async () => {
    render(tile({ queuePreheat: { stage: 'preheat', soak_seconds: 300, soak_ends_at: null, job_name: 'window-vent plate 14' } }));
    await settle();

    expect(screen.getByText('Preheating')).toBeInTheDocument();
    expect(screen.queryByText('Finished')).not.toBeInTheDocument();
    expect(screen.getByText('window-vent plate 14')).toBeInTheDocument();
    expect(screen.queryByText('previous print')).not.toBeInTheDocument();
  });

  it('counts down the heat soak, from the kiosk feed too (no job name)', async () => {
    render(tile({ queuePreheat: { stage: 'soak', soak_seconds: 300, soak_ends_at: '2026-12-02T12:23:12Z' } }));
    await settle();

    expect(screen.getByText('Heat soak')).toBeInTheDocument();
    expect(screen.getByTestId('camwall-soak-left')).toHaveTextContent('3:12 left');

    await act(async () => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByTestId('camwall-soak-left')).toHaveTextContent('3:10 left');
  });

  it('a running print wins over a stale stage', async () => {
    render(tile({ printerState: 'RUNNING', queuePreheat: { stage: 'soak', soak_seconds: 300, soak_ends_at: '2026-12-02T12:23:12Z' } }));
    await settle();

    expect(screen.getByText('Printing')).toBeInTheDocument();
    expect(screen.queryByText('Heat soak')).not.toBeInTheDocument();
  });

  it('an HMS error still shows as an error', async () => {
    render(tile({ hmsErrorCount: 1, queuePreheat: { stage: 'preheat', soak_seconds: 300, soak_ends_at: null } }));
    await settle();

    expect(screen.queryByText('Preheating')).not.toBeInTheDocument();
  });
});
