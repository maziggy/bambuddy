/**
 * The timeline draws each lane's pending jobs chained end to end, so the order
 * it chains them in is a claim about what the scheduler will dispatch next.
 *
 * It used to chain by queue position alone, which meant turning
 * Shortest-Job-First on changed the scheduler and the pending list but left
 * the timeline drawing the pre-SJF queue forever (#3043).
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueueTimelineView } from '../../components/QueueTimelineView';
import type { PrintQueueItem, Printer } from '../../api/client';
import { assignBarRows } from '../../utils/timelineRows';

const HOUR = 3600;

const printers = [{ id: 1, name: 'Workshop X1C', model: 'X1C' }] as unknown as Printer[];

// The usual ASAP forecast chains behind an active print.
const running = {
  id: 100,
  printer_id: 1,
  status: 'printing',
  position: 0,
  archive_name: 'Running now',
  print_time_seconds: HOUR,
  started_at: new Date(Date.now() - 30 * 60 * 1000).toISOString(),
} as unknown as PrintQueueItem;

const pending = (
  id: number,
  name: string,
  position: number,
  printTimeSeconds: number,
  over: Partial<PrintQueueItem> = {},
) =>
  ({
    id,
    printer_id: 1,
    status: 'pending',
    position,
    archive_name: name,
    print_time_seconds: printTimeSeconds,
    scheduled_time: null,
    manual_start: false,
    waiting_reason: null,
    ...over,
  }) as unknown as PrintQueueItem;

const queueItems = [
  running,
  pending(1, 'Long job', 1, 2 * HOUR),
  pending(2, 'Short job', 2, HOUR / 2),
  pending(3, 'Medium job', 3, HOUR),
];

function renderTimeline(sjfEnabled: boolean) {
  render(
    <QueueTimelineView
      queueItems={queueItems}
      printers={printers}
      printerStatuses={{ 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } }}
      sjfEnabled={sjfEnabled}
      onItemClick={() => {}}
      t={(key: string) => key}
    />,
  );
}

/** Bar names, left to right. Bars are absolutely positioned, so the rendered
 *  offset is what the user reads -- not DOM order. The tooltip leads with the
 *  display name, which is cleaner to match on than the bar's own text (name
 *  and duration sit in adjacent divs with no separator between them). */
function barsLeftToRight(): string[] {
  return screen
    .getAllByRole('button')
    .filter(el => el.style.left.endsWith('%'))
    .sort((a, b) => parseFloat(a.style.left) - parseFloat(b.style.left))
    .map(el => (el.getAttribute('title') ?? '').split(' \u00b7 ')[0]);
}

describe('QueueTimelineView job ordering', () => {
  it('chains by queue position when SJF is off', () => {
    renderTimeline(false);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Short job', 'Medium job']);
  });

  it('chains shortest-first when SJF is on', () => {
    renderTimeline(true);
    expect(barsLeftToRight()).toEqual(['Running now', 'Short job', 'Medium job', 'Long job']);
  });

  it('keeps a jumped item ahead of a shorter one', () => {
    // The starvation guard is part of the scheduler's order too, so the
    // timeline has to draw it or it lies about the long job that is finally
    // about to run.
    render(
      <QueueTimelineView
        queueItems={[
          running,
          pending(1, 'Short job', 1, HOUR / 2),
          pending(2, 'Long job', 2, 2 * HOUR, { been_jumped: true }),
        ]}
        printers={printers}
        printerStatuses={{ 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
    // Position order would put the short job first, so this only passes if
    // been_jumped is actually consulted.
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Short job']);
  });
});

describe('QueueTimelineView filter empty state (#4120)', () => {
  it('keeps the lanes in place and shows an overlay when no jobs match', () => {
    const props = {
      queueItems,
      printers,
      printerStatuses: { 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } },
      sjfEnabled: false,
      onItemClick: () => {},
      t: (key: string) => key,
    };
    const { rerender } = render(<QueueTimelineView {...props} />);
    const lane = screen.getByText('Workshop X1C');

    rerender(<QueueTimelineView {...props} matchesFilter={() => false} />);
    const notice = screen.getByRole('status');
    expect(notice).toHaveTextContent('queue.timeline.noMatchingJobs');
    expect(notice).toHaveClass('absolute');
    expect(notice.parentElement).toContainElement(lane);
    expect(screen.getByText('Workshop X1C')).toBe(lane);
    expect(barsLeftToRight()).toEqual([]);
    expect(screen.queryByText('queue.timeline.nothingCommitted')).not.toBeInTheDocument();

    rerender(<QueueTimelineView {...props} />);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Short job', 'Medium job']);
    expect(screen.getByText('Workshop X1C')).toBe(lane);
  });
});

describe('QueueTimelineView before the printer list is available (#4120)', () => {
  it('distinguishes hidden pinned forecasts from genuinely absent schedules', () => {
    const props = {
      queueItems,
      printers: [],
      printerStatuses: { 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } },
      sjfEnabled: false,
      onItemClick: () => {},
      t: (key: string) => key,
    };
    const { rerender } = render(<QueueTimelineView {...props} matchesFilter={() => false} />);
    expect(screen.getByText('queue.timeline.noMatchingJobs')).toBeInTheDocument();
    expect(screen.queryByText('queue.timeline.noData')).not.toBeInTheDocument();

    // The pinned forecast still exists, but an empty printer list cannot
    // supply a printer lane. Once it arrives, keep the same filter notice
    // inside the actual grid.
    rerender(<QueueTimelineView {...props} printers={printers} matchesFilter={() => false} />);
    expect(screen.getByRole('status')).toHaveTextContent('queue.timeline.noMatchingJobs');
    expect(screen.getByText('Workshop X1C')).toBeInTheDocument();

    rerender(<QueueTimelineView {...props} queueItems={[]} />);
    expect(screen.getByText('queue.timeline.noData')).toBeInTheDocument();
    expect(screen.queryByText('queue.timeline.noMatchingJobs')).not.toBeInTheDocument();
  });
});

describe('QueueTimelineView and the scheduler waiting reasons (#3074)', () => {
  /** The scheduler now puts a reason on a pinned item too, and the commonest
   *  one by far -- "Busy: <printer>" -- describes the very chain this view
   *  forecasts. Dropping every item that has a reason would empty the timeline
   *  for anyone whose queue is pinned to specific printers. */
  function renderWith(items: PrintQueueItem[]) {
    render(
      <QueueTimelineView
        queueItems={items}
        printers={printers}
        printerStatuses={{ 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
  }

  it('still forecasts an item that is only waiting its turn', () => {
    renderWith([
      running,
      pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: 'Busy: X1C-01' }),
      pending(2, 'Medium job', 2, HOUR, { waiting_reason: 'Busy: X1C-01' }),
    ]);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job', 'Medium job']);
  });

  it('still forecasts one held behind a drying cycle', () => {
    renderWith([running, pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: 'Busy: X1C-01 (drying)' })]);
    expect(barsLeftToRight()).toEqual(['Running now', 'Long job']);
  });

  it('drops one that is waiting for the user', () => {
    // These do not start on their own, so a bar would be a promise the queue
    // cannot keep.
    for (const reason of [
      'Offline, no Auto On smart plug: X1C-01',
      'Waiting on Enclosure Door',
      'Waiting for filament: X1C-01 (needs PETG)',
      'Waiting for plate confirmation: X1C-01 | Waiting for filament: X1C-01 (needs PETG)',
    ]) {
      const { unmount } = render(
        <QueueTimelineView
          queueItems={[running, pending(1, 'Long job', 1, 2 * HOUR, { waiting_reason: reason })]}
          printers={printers}
          printerStatuses={{ 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } }}
          sjfEnabled={false}
          onItemClick={() => {}}
          t={(key: string) => key}
        />,
      );
      expect(barsLeftToRight()).toEqual(['Running now']);
      unmount();
    }
  });
});

describe('QueueTimelineView plate clearance (#4104)', () => {
  const NOW = new Date('2026-12-26T13:15:00Z');
  const DAY_MS = 24 * HOUR * 1000;
  const rangeStartMs = Math.floor(NOW.getTime() / (2 * HOUR * 1000)) * (2 * HOUR * 1000);
  const nowPct = ((NOW.getTime() - rangeStartMs) / DAY_MS) * 100;
  const waiting = 'Waiting for plate confirmation: X1C-01';
  const label = 'queue.timeline.waitingForPlateConfirmation';

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function renderItems(
    items: PrintQueueItem[],
    { sjfEnabled = false, printerList = printers, statuses = { 1: { connected: true, state: 'IDLE' } } }: {
      sjfEnabled?: boolean;
      printerList?: Printer[];
      statuses?: Parameters<typeof QueueTimelineView>[0]['printerStatuses'];
    } = {},
  ) {
    return render(
      <QueueTimelineView
        queueItems={items}
        printers={printerList}
        printerStatuses={statuses}
        sjfEnabled={sjfEnabled}
        onItemClick={() => {}}
        t={(key: string) => key}
      />,
    );
  }

  function startPct(name: string): number {
    return parseFloat(screen.getByText(name).closest('button')!.style.left);
  }

  it.each(['IDLE', 'FINISH', 'FAILED'])('starts the chain at now and labels the connected %s printer', state => {
    renderItems([
      pending(1, 'First job', 1, 2 * HOUR, { waiting_reason: waiting }),
      pending(2, 'Second job', 2, HOUR, { waiting_reason: 'Busy: X1C-01' }),
      pending(3, 'Third job', 3, HOUR, { waiting_reason: waiting }),
    ], { statuses: { 1: { connected: true, state } } });
    expect(barsLeftToRight()).toEqual(['First job', 'Second job', 'Third job']);
    expect(startPct('First job')).toBeCloseTo(nowPct);
    expect(startPct('Second job')).toBeCloseTo(nowPct + 2 / 24 * 100);
    expect(startPct('Third job')).toBeCloseTo(nowPct + 3 / 24 * 100);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('accepts a pinned job with busy and plate-confirmation clauses', () => {
    renderItems([pending(1, 'Mixed job', 1, HOUR, {
      waiting_reason: `Busy: X1C-01 | ${waiting}`,
    })]);
    expect(startPct('Mixed job')).toBeCloseTo(nowPct);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('does not show a plate-confirmation label or change the anchor for an active print', () => {
    renderItems([
      { ...running, started_at: new Date(NOW.getTime() - 30 * 60 * 1000).toISOString() },
      pending(1, 'Next job', 1, HOUR, { waiting_reason: waiting }),
    ], { statuses: { 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } } });
    expect(barsLeftToRight()).toEqual(['Running now', 'Next job']);
    expect(startPct('Next job')).toBeCloseTo(nowPct + 0.5 / 24 * 100);
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it.each(['RUNNING', 'PAUSE', 'PREPARE', 'SLICING'])('chains behind a %s print started outside the queue', state => {
    renderItems([
      pending(1, 'First job', 1, HOUR, { waiting_reason: waiting }),
      pending(2, 'Second job', 2, HOUR, { waiting_reason: waiting }),
    ], { statuses: { 1: { connected: true, state, remaining_time: 30 } } });
    // The external print has no queue row to render, only a live ETA.
    expect(barsLeftToRight()).toEqual(['First job', 'Second job']);
    expect(startPct('First job')).toBeCloseTo(nowPct + 0.5 / 24 * 100);
    expect(startPct('Second job')).toBeCloseTo(nowPct + 1.5 / 24 * 100);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it.each(['IDLE', 'RUNNING'])('does not forecast an offline printer with stale %s telemetry', state => {
    renderItems([
      pending(1, 'Scheduled job', 1, HOUR, {
        scheduled_time: new Date(NOW.getTime() + HOUR * 1000).toISOString(),
      }),
      pending(2, 'Plate job', 2, HOUR, { waiting_reason: waiting }),
    ], { statuses: { 1: { connected: false, state, remaining_time: 30 } } });
    expect(screen.queryByText('Scheduled job')).not.toBeInTheDocument();
    expect(screen.queryByText('Plate job')).not.toBeInTheDocument();
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it('does not forecast a connected printer in INIT', () => {
    renderItems([
      pending(1, 'Scheduled job', 1, HOUR, {
        scheduled_time: new Date(NOW.getTime() + HOUR * 1000).toISOString(),
      }),
      pending(2, 'Plate job', 2, HOUR, { waiting_reason: waiting }),
    ], { statuses: { 1: { connected: true, state: 'INIT', remaining_time: 30 } } });
    expect(screen.queryByText('Scheduled job')).not.toBeInTheDocument();
    expect(screen.queryByText('Plate job')).not.toBeInTheDocument();
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it('waits for live printer status rather than assuming it is idle', () => {
    renderItems([pending(1, 'Plate job', 1, HOUR, { waiting_reason: waiting })], { statuses: {} });
    expect(screen.queryByText('Plate job')).not.toBeInTheDocument();
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it('does not forecast from now when an external print has no remaining time', () => {
    renderItems([pending(1, 'Plate job', 1, HOUR, { waiting_reason: waiting })], {
      statuses: { 1: { connected: true, state: 'RUNNING', remaining_time: 0 } },
    });
    expect(screen.queryByText('Plate job')).not.toBeInTheDocument();
  });

  it('skips a future scheduled job until it is due in a plate-waiting lane', () => {
    renderItems([
      pending(1, 'Scheduled first in queue', 1, HOUR, {
        scheduled_time: new Date(NOW.getTime() + 2 * HOUR * 1000).toISOString(),
      }),
      pending(2, 'First plate job', 2, 2 * HOUR, { waiting_reason: waiting }),
      pending(3, 'Second plate job', 3, HOUR, { waiting_reason: waiting }),
    ]);
    // Once the first ready job ends, the scheduled job is due and has priority.
    expect(barsLeftToRight()).toEqual(['First plate job', 'Scheduled first in queue', 'Second plate job']);
    expect(startPct('First plate job')).toBeCloseTo(nowPct);
    expect(startPct('Scheduled first in queue')).toBeCloseTo(nowPct + 2 / 24 * 100);
    expect(startPct('Second plate job')).toBeCloseTo(nowPct + 3 / 24 * 100);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  // #4173: the same rule while the printer is still printing.
  const printingStatus = { 1: { connected: true, progress: 50, remaining_time: 30, state: 'RUNNING' } };
  const runningNow = () => ({ ...running, started_at: new Date(NOW.getTime() - 30 * 60 * 1000).toISOString() });

  it('puts a ready job before a later scheduled one behind a running print (#4173)', () => {
    renderItems([
      runningNow(),
      pending(1, 'AeroPod', 1, 84 * 60, { scheduled_time: new Date(NOW.getTime() + 4 * HOUR * 1000).toISOString() }),
      pending(2, 'Apex', 2, 57 * 60),
    ], { statuses: printingStatus });
    expect(barsLeftToRight()).toEqual(['Running now', 'Apex', 'AeroPod']);
    // Apex right after the running print's 30 minutes, AeroPod at its time.
    expect(startPct('Apex')).toBeCloseTo(nowPct + 0.5 / 24 * 100);
    expect(startPct('AeroPod')).toBeCloseTo(nowPct + 4 / 24 * 100);
  });

  it('preserves the reordered forecast when earlier jobs are hidden (#4120, #4173)', () => {
    const props = {
      queueItems: [
        runningNow(),
        pending(1, 'Scheduled job', 1, HOUR, { scheduled_time: new Date(NOW.getTime() + HOUR * 1000).toISOString() }),
        pending(2, 'Ready job', 2, HOUR),
      ],
      printers,
      printerStatuses: printingStatus,
      sjfEnabled: false,
      onItemClick: () => {},
      t: (key: string) => key,
    };
    const { rerender } = render(<QueueTimelineView {...props} />);
    expect(barsLeftToRight()).toEqual(['Running now', 'Ready job', 'Scheduled job']);
    // The ready job starts before the scheduled job is due and finishes after it.
    expect(startPct('Ready job')).toBeCloseTo(nowPct + 0.5 / 24 * 100);
    expect(startPct('Scheduled job')).toBeCloseTo(nowPct + 1.5 / 24 * 100);

    rerender(<QueueTimelineView {...props} matchesFilter={item => item.id === 1} />);
    expect(barsLeftToRight()).toEqual(['Scheduled job']);
    expect(startPct('Scheduled job')).toBeCloseTo(nowPct + 1.5 / 24 * 100);

    rerender(<QueueTimelineView {...props} matchesFilter={item => item.id === 2} />);
    expect(barsLeftToRight()).toEqual(['Ready job']);
    expect(startPct('Ready job')).toBeCloseTo(nowPct + 0.5 / 24 * 100);

    rerender(<QueueTimelineView {...props} />);
    expect(barsLeftToRight()).toEqual(['Running now', 'Ready job', 'Scheduled job']);
  });

  it('keeps a scheduled job first once it is due behind a running print (#4173)', () => {
    renderItems([
      runningNow(),
      pending(1, 'Due job', 1, HOUR, { scheduled_time: new Date(NOW.getTime() + 15 * 60 * 1000).toISOString() }),
      pending(2, 'Ready job', 2, HOUR),
    ], { statuses: printingStatus });
    expect(barsLeftToRight()).toEqual(['Running now', 'Due job', 'Ready job']);
    expect(startPct('Due job')).toBeCloseTo(nowPct + 0.5 / 24 * 100);
  });

  it('waits for the earliest scheduled job behind a running print when none is ready (#4173)', () => {
    renderItems([
      runningNow(),
      pending(1, 'Later', 1, HOUR, { scheduled_time: new Date(NOW.getTime() + 5 * HOUR * 1000).toISOString() }),
      pending(2, 'Earlier', 2, HOUR, { scheduled_time: new Date(NOW.getTime() + 2 * HOUR * 1000).toISOString() }),
    ], { statuses: printingStatus });
    expect(barsLeftToRight()).toEqual(['Running now', 'Earlier', 'Later']);
    expect(startPct('Earlier')).toBeCloseTo(nowPct + 2 / 24 * 100);
    expect(startPct('Later')).toBeCloseTo(nowPct + 5 / 24 * 100);
  });

  it('starts with the earliest scheduled job when none is ready', () => {
    renderItems([
      pending(1, 'Later scheduled job', 1, HOUR, {
        waiting_reason: waiting,
        scheduled_time: new Date(NOW.getTime() + 4 * HOUR * 1000).toISOString(),
      }),
      pending(2, 'Earlier scheduled job', 2, HOUR, {
        waiting_reason: waiting,
        scheduled_time: new Date(NOW.getTime() + 2 * HOUR * 1000).toISOString(),
      }),
    ]);
    expect(barsLeftToRight()).toEqual(['Earlier scheduled job', 'Later scheduled job']);
    expect(startPct('Earlier scheduled job')).toBeCloseTo(nowPct + 2 / 24 * 100);
    expect(startPct('Later scheduled job')).toBeCloseTo(nowPct + 4 / 24 * 100);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('forecasts independently for two printers waiting for their plates', () => {
    renderItems([
      pending(1, 'Printer one job', 1, HOUR, { waiting_reason: waiting }),
      pending(2, 'Printer two job', 2, HOUR, { printer_id: 2, waiting_reason: 'Waiting for plate confirmation: X1C-02' }),
    ], {
      printerList: [...printers, { ...printers[0], id: 2, name: 'Workshop X1C 2' }],
      statuses: { 1: { connected: true, state: 'FINISH' }, 2: { connected: true, state: 'IDLE' } },
    });
    expect(startPct('Printer one job')).toBeCloseTo(nowPct);
    expect(startPct('Printer two job')).toBeCloseTo(nowPct);
    expect(screen.getAllByText(label)).toHaveLength(2);
  });

  it('does not extend the exception to model-based or unassigned jobs', () => {
    const scheduled_time = new Date(NOW.getTime() + HOUR * 1000).toISOString();
    renderItems([
      pending(1, 'Any X1C plate job', 1, HOUR, { printer_id: null, target_model: 'X1C', waiting_reason: waiting, scheduled_time }),
      pending(2, 'Unassigned plate job', 2, HOUR, { printer_id: null, waiting_reason: waiting, scheduled_time }),
      pending(3, 'Any X1C scheduled job', 3, HOUR, { printer_id: null, target_model: 'X1C', scheduled_time }),
    ]);
    expect(barsLeftToRight()).toEqual(['Any X1C scheduled job']);
    expect(startPct('Any X1C scheduled job')).toBeCloseTo(nowPct + 1 / 24 * 100);
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it.each([null, 'Busy: X1C-01'])('keeps an idle ASAP queue without plate confirmation off the timeline (%s)', reason => {
    renderItems([pending(1, 'Idle ASAP job', 1, HOUR, { waiting_reason: reason })]);
    expect(screen.queryByText('Idle ASAP job')).not.toBeInTheDocument();
    expect(screen.queryByText(label)).not.toBeInTheDocument();
  });

  it('keeps manually staged jobs off the plate-conditional forecast', () => {
    renderItems([
      pending(1, 'First job', 1, HOUR, { waiting_reason: waiting }),
      pending(2, 'Manual job', 2, HOUR, { waiting_reason: waiting, manual_start: true }),
    ]);
    expect(barsLeftToRight()).toEqual(['First job']);
  });

  it('respects explicit scheduled times even while awaiting plate confirmation', () => {
    renderItems([
      pending(1, 'Scheduled job', 1, HOUR, {
        waiting_reason: waiting,
        scheduled_time: new Date(NOW.getTime() + 2 * HOUR * 1000).toISOString(),
      }),
      pending(2, 'Later job', 2, HOUR, {
        waiting_reason: waiting,
        scheduled_time: new Date(NOW.getTime() + 4 * HOUR * 1000).toISOString(),
      }),
    ]);
    expect(startPct('Scheduled job')).toBeCloseTo(nowPct + 2 / 24 * 100);
    expect(startPct('Later job')).toBeCloseTo(nowPct + 4 / 24 * 100);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('keeps shortest-first and the starvation guard in the plate-conditional chain', () => {
    renderItems([
      pending(1, 'Medium job', 1, HOUR, { waiting_reason: waiting }),
      pending(2, 'Short job', 2, HOUR / 2, { waiting_reason: waiting }),
      pending(3, 'Jumped job', 3, 2 * HOUR, { waiting_reason: waiting, been_jumped: true }),
    ], { sjfEnabled: true });
    expect(barsLeftToRight()).toEqual(['Jumped job', 'Short job', 'Medium job']);
    expect(startPct('Jumped job')).toBeCloseTo(nowPct);
  });
});

describe('QueueTimelineView short jobs and zoom (#3796)', () => {
  /** jsdom lays nothing out, so the track is given a width here: 480px for a
   *  24h window, about what the reporter's screenshot shows. */
  const TRACK_PX = 480;
  let clientWidth: PropertyDescriptor | undefined;

  beforeEach(() => {
    clientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => TRACK_PX });
  });

  afterEach(() => {
    if (clientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', clientWidth);
    // setup.ts stubs localStorage with bare vi.fn()s.
    vi.mocked(localStorage.getItem).mockReset();
    vi.mocked(localStorage.setItem).mockReset();
  });

  // Five-minute jobs back to back: each is 1.7px of a 24h window but drawn 32px.
  const shortJobs = [
    running,
    pending(1, 'Short A', 1, 5 * 60),
    pending(2, 'Short B', 2, 5 * 60),
    pending(3, 'Short C', 3, 5 * 60),
  ];

  function renderItems(items: PrintQueueItem[], remainingMinutes = 30) {
    return render(
      <QueueTimelineView
        queueItems={items}
        printers={printers}
        printerStatuses={{ 1: { connected: true, progress: 50, remaining_time: remainingMinutes, state: 'RUNNING' } }}
        sjfEnabled={false}
        onItemClick={() => {}}
        t={(key: string, options?: Record<string, unknown>) => {
          if (key === 'queue.timeline.window.hours') return `${options?.count}h`;
          return options?.duration ? `${key}:${options.duration}` : key;
        }}
      />,
    );
  }

  /** [left px, right px, top] of each bar as drawn, keyed by name. */
  function drawnBars(): Record<string, { left: number; right: number; top: number }> {
    const out: Record<string, { left: number; right: number; top: number }> = {};
    for (const el of screen.getAllByRole('button').filter(b => b.style.left.endsWith('%'))) {
      const left = (parseFloat(el.style.left) / 100) * TRACK_PX;
      const pct = /max\(32px, ([\d.e-]+)%\)/.exec(el.style.width);
      const right = left + Math.max(32, pct ? (parseFloat(pct[1]) / 100) * TRACK_PX : 0);
      out[(el.getAttribute('title') ?? '').split(' \u00b7 ')[0]] = { left, right, top: parseFloat(el.style.top) };
    }
    return out;
  }

  function overlapping(bars: Record<string, { left: number; right: number; top: number }>): string[][] {
    const names = Object.keys(bars);
    const hits: string[][] = [];
    for (const a of names) {
      for (const b of names) {
        const x = bars[a];
        const y = bars[b];
        if (a < b && x.top === y.top && x.left < y.right - 0.5 && y.left < x.right - 0.5) hits.push([a, b]);
      }
    }
    return hits;
  }

  it('draws no short job over another', () => {
    renderItems(shortJobs);
    const bars = drawnBars();
    expect(Object.keys(bars).sort()).toEqual(['Running now', 'Short A', 'Short B', 'Short C']);
    expect(overlapping(bars)).toEqual([]);
    // They had to move to rows of their own to get there.
    expect(new Set(Object.values(bars).map(b => b.top)).size).toBeGreaterThan(1);
  });

  it('keeps jobs that do not touch on one row', () => {
    // Each bar at least 2h, so 40px of the 480px day: wider than the minimum.
    renderItems([running, pending(1, 'Long job', 1, 2 * HOUR), pending(2, 'Longer job', 2, 3 * HOUR)], 180);
    expect(new Set(Object.values(drawnBars()).map(b => b.top))).toEqual(new Set([8]));
  });

  it('zooms in to a shorter window and remembers it', () => {
    const { unmount } = renderItems(shortJobs);
    expect(screen.getByRole('button', { name: '24h' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTitle('queue.timeline.window.back:12h')).toBeInTheDocument();
    const gap = (bars: ReturnType<typeof drawnBars>) => bars['Short C'].left - bars['Short A'].left;
    const wideGap = gap(drawnBars());

    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    expect(screen.getByRole('button', { name: '2h' })).toHaveAttribute('aria-pressed', 'true');
    // The arrows step half the window.
    expect(screen.getByTitle('queue.timeline.window.forward:1h')).toBeInTheDocument();
    // Ten minutes between A and C now take 12 times the pixels.
    expect(gap(drawnBars())).toBeCloseTo(wideGap * 12, 3);
    expect(localStorage.setItem).toHaveBeenCalledWith('queue.timelineRangeHours', '2');
    unmount();

    vi.mocked(localStorage.getItem).mockImplementation(key => (key === 'queue.timelineRangeHours' ? '2' : null));
    renderItems(shortJobs);
    expect(screen.getByRole('button', { name: '2h' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('steps a zoomed window by half its width', () => {
    renderItems(shortJobs);
    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    const before = parseFloat(screen.getByTitle(/^Short A/).style.left);
    fireEvent.click(screen.getByTitle('queue.timeline.window.back:1h'));
    // One hour back in a two-hour window moves every bar half the track right.
    expect(parseFloat(screen.getByTitle(/^Short A/).style.left)).toBeCloseTo(before + 50, 3);
  });

  it('starts a new zoom at now', () => {
    renderItems(shortJobs);
    // Twelve hours back at 24h; kept, it would show a 2h window ending 10h ago.
    fireEvent.click(screen.getByTitle('queue.timeline.window.back:12h'));
    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    expect(screen.getByTitle(/^Short A/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'queue.timeline.window.now' })).not.toBeInTheDocument();
  });
});

describe('assignBarRows', () => {
  it('stacks a bar that starts under the minimum width of the one before', () => {
    // 1% of 400px is 4px; the first bar is drawn 32px wide.
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 400, 32)).toEqual([0, 1]);
  });

  it('reuses a row once the bar on it has ended as drawn', () => {
    expect(
      assignBarRows(
        [
          { leftPct: 0, widthPct: 1 },
          { leftPct: 1, widthPct: 1 },
          { leftPct: 8, widthPct: 1 },
        ],
        400,
        32,
      ),
    ).toEqual([0, 1, 0]);
  });

  it('keeps back-to-back bars wider than the minimum on one row', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 25 }, { leftPct: 25, widthPct: 25 }], 400, 32)).toEqual([0, 0]);
  });

  it('leaves every bar on row 0 before the track is measured', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 0, 32)).toEqual([0, 0]);
  });
});
