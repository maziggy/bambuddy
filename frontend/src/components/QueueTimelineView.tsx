import { useState, useMemo, useEffect, useLayoutEffect, useRef } from 'react';
import { CalendarClock, ChevronLeft, ChevronRight, Clock, Layers, Printer as PrinterIcon } from 'lucide-react';
import { formatDuration, parseUTCDate } from '../utils/date';
import { compareQueueOrder, queueLaneKey } from '../utils/queueOrder';
import { isBusyOnlyWaitingReason } from '../utils/waitingReason';
import type { PrintQueueItem, Printer, ReservationOccurrence } from '../api/client';
import { queueItemThumbnailUrl } from '../utils/queueItemThumbnail';
import { assignBarRows } from '../utils/timelineRows';
import { Button } from './Button';

/** Gantt-style rolling timeline (2h to 24h, zoomable). One horizontal swimlane per printer
 *  (plus one per active target_model and one for unassigned items). Each
 *  pending or printing job is rendered as a colored bar positioned by its
 *  predicted start time, width = predicted duration. A vertical NOW line
 *  marks current time. Hover a bar for details, click to edit/stop. */

const HOUR_MS = 60 * 60 * 1000;
const MINUTE_MS = 60 * 1000;
// Zoom levels: the width of the window in hours, and the spacing of its axis
// ticks. A whole day of short jobs is a row of slivers, so the user zooms in
// to tell them apart (#3796).
const RANGES: { hours: number; tickMs: number }[] = [
  { hours: 2, tickMs: 15 * MINUTE_MS },
  { hours: 6, tickMs: 30 * MINUTE_MS },
  { hours: 12, tickMs: HOUR_MS },
  { hours: 24, tickMs: 2 * HOUR_MS },
];
const DEFAULT_RANGE_HOURS = 24;
const RANGE_STORAGE_KEY = 'queue.timelineRangeHours';
// Minimum bar width — short prints (a few minutes) would otherwise render as
// 1-2px slivers and be unclickable. 32px keeps them at thumb size.
const MIN_BAR_PX = 32;
// Lane height for the bar row + label.
const LANE_BAR_HEIGHT_PX = 40;
// Space between stacked bar rows, and above/below them in the lane.
const ROW_GAP_PX = 4;
const LANE_PADDING_PX = 8;

function loadRangeHours(): number {
  try {
    const saved = Number(localStorage.getItem(RANGE_STORAGE_KEY));
    if (RANGES.some((r) => r.hours === saved)) return saved;
  } catch {
    // Storage blocked: fall back to the default.
  }
  return DEFAULT_RANGE_HOURS;
}

function saveRangeHours(hours: number): void {
  try {
    localStorage.setItem(RANGE_STORAGE_KEY, String(hours));
  } catch {
    // Storage blocked: the choice lasts for this visit only.
  }
}


interface ScheduleEvent {
  item: PrintQueueItem;
  estimatedStart: Date;
  estimatedEnd: Date;
  progress?: number;
  type: 'printing' | 'queued';
}

interface QueueTimelineViewProps {
  queueItems: PrintQueueItem[];
  printers: Printer[];
  printerStatuses: Record<number, { progress?: number; remaining_time?: number; state?: string }>;
  /** `queue_shortest_first`. The bars chain in dispatch order, and dispatch
   *  order depends on it, so without it the timeline drew a queue the
   *  scheduler had no intention of running (#3043). */
  sjfEnabled: boolean;
  onItemClick: (item: PrintQueueItem) => void;
  /** Reservation windows (#2785), drawn as hatched bands behind the bars of
   *  each reserved printer's lane. */
  reservations?: ReservationOccurrence[];
  /** Opens the reservation manager; the button is hidden when omitted. */
  onManageReservations?: () => void;
  t: (key: string, options?: Record<string, unknown>) => string;
}

interface LaneDescriptor {
  key: string;
  label: string;
  /** null for model-based / unassigned lanes. */
  printerId: number | null;
  /** Set for model-based lanes (`Any X1C`). */
  targetModel: string | null;
}

function formatTick(date: Date, withMinutes: boolean): string {
  return withMinutes
    ? date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleTimeString(undefined, { hour: 'numeric' });
}

function formatTooltipTime(date: Date): string {
  return date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

export function QueueTimelineView({
  queueItems,
  printers,
  printerStatuses,
  sjfEnabled,
  onItemClick,
  reservations,
  onManageReservations,
  t,
}: QueueTimelineViewProps) {
  // Tick "now" every minute so the NOW line and ETA labels stay live.
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const interval = setInterval(() => setNow(new Date()), 60_000);
    return () => clearInterval(interval);
  }, []);

  // Window width (zoom), remembered per browser.
  const [rangeHours, setRangeHours] = useState(loadRangeHours);
  const range = RANGES.find((r) => r.hours === rangeHours) ?? RANGES[RANGES.length - 1];
  const rangeMs = range.hours * HOUR_MS;
  // The arrows move the window by half its width.
  const stepMs = rangeMs / 2;
  const selectRange = (hours: number) => {
    setRangeHours(hours);
    saveRangeHours(hours);
    // An offset stepped at one zoom would put a narrower window hours away
    // from now and from every bar, so a new zoom starts at now.
    setWindowOffsetMs(0);
  };
  const formatRange = (hours: number) => t('queue.timeline.window.hours', { count: hours });

  // User can shift the window forward/back. Default = current time, so the
  // timeline reads "next N hours from now."
  const [windowOffsetMs, setWindowOffsetMs] = useState(0);

  // Round the window start down to the previous tick so the axis ticks land
  // on whole hours (or quarter/half hours when zoomed in).
  const rangeStartMs = useMemo(() => {
    const target = now.getTime() + windowOffsetMs;
    return Math.floor(target / range.tickMs) * range.tickMs;
  }, [now, windowOffsetMs, range.tickMs]);
  const rangeEndMs = rangeStartMs + rangeMs;
  const nowMs = now.getTime();

  // Build schedule events. Only committed schedules are rendered:
  //  • currently printing → always
  //  • pending with explicit scheduled_time → at that time
  //  • pending ASAP that chain behind a print actually running on the same
  //    lane → forecast
  // Staged (manual_start) and blocked items are not on the timeline because
  // they won't auto-dispatch — they'd be misleading bars. "Blocked" is not the
  // same as "has a waiting_reason": since #3074 an item queued behind a running
  // print carries one too ("Busy: X1C-01"), and that is the chain this view
  // exists to forecast. Only a reason that needs the user takes an item off.
  // Idle-printer ASAP queues also stay off until something starts on them.
  const events = useMemo<ScheduleEvent[]>(() => {
    const result: ScheduleEvent[] = [];
    const pendingByLaneKey = new Map<string, PrintQueueItem[]>();
    // Lanes that have an active print right now — only these qualify for
    // ASAP chain forecasting.
    const lanesWithActive = new Set<string>();
    // Chain-end timestamp per lane (where the next pending item's bar starts).
    const chainEndByLane = new Map<string, number>();

    for (const item of queueItems) {
      if (item.status === 'printing') {
        const status = item.printer_id != null ? printerStatuses[item.printer_id] : undefined;
        const start = parseUTCDate(item.started_at) || new Date();
        let endTime: Date;
        if (status?.remaining_time != null && status.remaining_time > 0) {
          endTime = new Date(nowMs + status.remaining_time * 60 * 1000);
        } else if (item.print_time_seconds) {
          const progress = status?.progress || 0;
          const remainingFraction = Math.max(0, 1 - progress / 100);
          endTime = new Date(nowMs + item.print_time_seconds * remainingFraction * 1000);
        } else {
          endTime = new Date(nowMs + HOUR_MS);
        }
        result.push({
          item,
          estimatedStart: start,
          estimatedEnd: endTime,
          progress: status?.progress ?? undefined,
          type: 'printing',
        });
        const lk = queueLaneKey(item);
        lanesWithActive.add(lk);
        chainEndByLane.set(lk, Math.max(chainEndByLane.get(lk) ?? nowMs, endTime.getTime()));
      } else if (item.status === 'pending') {
        // Skip un-committed pending shapes — staged items and blocked items
        // won't auto-dispatch, so a bar would lie. An item merely waiting its
        // turn behind a print does auto-dispatch, and is the whole point of the
        // chain forecast below.
        if (item.manual_start) continue;
        if (item.waiting_reason && !isBusyOnlyWaitingReason(item.waiting_reason)) continue;
        const lk = queueLaneKey(item);
        if (!pendingByLaneKey.has(lk)) pendingByLaneKey.set(lk, []);
        pendingByLaneKey.get(lk)!.push(item);
      }
    }

    const sixMonthsFromNow = Date.now() + 180 * 24 * HOUR_MS;
    for (const [lk, items] of pendingByLaneKey) {
      items.sort((a, b) => compareQueueOrder(a, b, sjfEnabled));
      const hasActive = lanesWithActive.has(lk);
      // A lane is timelineable when EITHER it has an active print (chain
      // forecast off its end) OR its first pending item is scheduled (a
      // committed anchor exists). Otherwise every chained ASAP item is just
      // a guess — drop the whole lane to keep the view honest.
      const firstScheduled = items[0] ? parseUTCDate(items[0].scheduled_time) : null;
      const firstScheduledOk = firstScheduled && firstScheduled.getTime() <= sixMonthsFromNow;
      if (!hasActive && !firstScheduledOk) continue;

      let chainEnd = chainEndByLane.get(lk) ?? nowMs;
      for (const item of items) {
        const scheduled = parseUTCDate(item.scheduled_time);
        if (scheduled && scheduled.getTime() <= sixMonthsFromNow) {
          chainEnd = Math.max(chainEnd, scheduled.getTime());
        }
        const duration = (item.print_time_seconds || 3600) * 1000;
        result.push({
          item,
          estimatedStart: new Date(chainEnd),
          estimatedEnd: new Date(chainEnd + duration),
          type: 'queued',
        });
        chainEnd += duration;
      }
    }
    return result;
  }, [queueItems, printerStatuses, nowMs, sjfEnabled]);

  // Lanes: every printer + every distinct target_model with queue activity
  // + an "unassigned" lane if needed. Printers that have NO events queued
  // still get a lane so users see idle capacity.
  const lanes = useMemo<LaneDescriptor[]>(() => {
    const list: LaneDescriptor[] = [];
    for (const p of printers) {
      list.push({
        key: `printer:${p.id}`,
        label: p.name,
        printerId: p.id,
        targetModel: null,
      });
    }
    const modelLanesAdded = new Set<string>();
    let hasUnassigned = false;
    for (const ev of events) {
      if (ev.item.printer_id != null) continue;
      if (ev.item.target_model) {
        const k = `model:${ev.item.target_model}`;
        if (!modelLanesAdded.has(k)) {
          modelLanesAdded.add(k);
          list.push({
            key: k,
            label: `${t('queue.filter.any')} ${ev.item.target_model}`,
            printerId: null,
            targetModel: ev.item.target_model,
          });
        }
      } else {
        hasUnassigned = true;
      }
    }
    if (hasUnassigned) {
      list.push({
        key: 'unassigned',
        label: t('queue.filter.unassigned'),
        printerId: null,
        targetModel: null,
      });
    }
    return list;
  }, [printers, events, t]);

  const hasLanes = lanes.length > 0;
  // Width of the time track in px, for laying bars out in rows.
  const axisTrackRef = useRef<HTMLDivElement | null>(null);
  const [trackWidthPx, setTrackWidthPx] = useState(0);
  useLayoutEffect(() => {
    const el = axisTrackRef.current;
    if (!el) return;
    setTrackWidthPx(el.clientWidth);
    const observer = new ResizeObserver(() => setTrackWidthPx(el.clientWidth));
    observer.observe(el);
    return () => observer.disconnect();
    // The track div only exists while there are lanes to draw.
  }, [hasLanes]);

  const eventsByLane = useMemo(() => {
    const map = new Map<string, ScheduleEvent[]>();
    for (const ev of events) {
      let key: string;
      if (ev.item.printer_id != null) key = `printer:${ev.item.printer_id}`;
      else if (ev.item.target_model) key = `model:${ev.item.target_model}`;
      else key = 'unassigned';
      if (!map.has(key)) map.set(key, []);
      map.get(key)!.push(ev);
    }
    return map;
  }, [events]);

  const hourTicks = useMemo(() => {
    const ticks: { ms: number; pct: number; label: string }[] = [];
    const withMinutes = range.tickMs < HOUR_MS;
    for (let offset = 0; offset <= rangeMs; offset += range.tickMs) {
      const ms = rangeStartMs + offset;
      ticks.push({
        ms,
        pct: (offset / rangeMs) * 100,
        label: formatTick(new Date(ms), withMinutes),
      });
    }
    return ticks;
  }, [rangeStartMs, rangeMs, range.tickMs]);

  // Bars per lane: the visible ones, clipped to the window, each on a row.
  const barsByLane = useMemo(() => {
    const map = new Map<string, { ev: ScheduleEvent; leftPct: number; widthPct: number; row: number }[]>();
    for (const [key, laneEvents] of eventsByLane) {
      const bars: { ev: ScheduleEvent; leftPct: number; widthPct: number; row: number }[] = [];
      for (const ev of laneEvents) {
        const startMs = Math.max(rangeStartMs, ev.estimatedStart.getTime());
        const endMs = Math.min(rangeEndMs, ev.estimatedEnd.getTime());
        if (endMs <= rangeStartMs || startMs >= rangeEndMs) continue;
        bars.push({
          ev,
          leftPct: ((startMs - rangeStartMs) / rangeMs) * 100,
          widthPct: ((endMs - startMs) / rangeMs) * 100,
          row: 0,
        });
      }
      const rows = assignBarRows(bars, trackWidthPx, MIN_BAR_PX);
      bars.forEach((bar, i) => {
        bar.row = rows[i];
      });
      map.set(key, bars);
    }
    return map;
  }, [eventsByLane, rangeStartMs, rangeEndMs, rangeMs, trackWidthPx]);

  const nowPct = ((nowMs - rangeStartMs) / rangeMs) * 100;
  const nowInView = nowPct >= 0 && nowPct <= 100;

  // Aggregated "all done by" across the entire (un-windowed) event set.
  const allDoneBy = useMemo(() => {
    let latest = 0;
    for (const ev of events) latest = Math.max(latest, ev.estimatedEnd.getTime());
    return latest > 0 ? new Date(latest) : null;
  }, [events]);

  const trackRef = useRef<HTMLDivElement | null>(null);

  // Reservation windows per printer lane, parsed once.
  const reservationsByPrinter = useMemo(() => {
    const map = new Map<number, { key: string; start: number; end: number; occ: ReservationOccurrence }[]>();
    for (const occ of reservations ?? []) {
      const start = parseUTCDate(occ.start)?.getTime();
      const end = parseUTCDate(occ.end)?.getTime();
      if (start == null || end == null) continue;
      for (const pid of occ.printer_ids) {
        if (!map.has(pid)) map.set(pid, []);
        map.get(pid)!.push({ key: `${occ.reservation_id}:${start}`, start, end, occ });
      }
    }
    return map;
  }, [reservations]);

  return (
    <div>
      {/* Window controls */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-5">
        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setWindowOffsetMs((v) => v - stepMs)}
            className="p-1.5"
            title={t('queue.timeline.window.back', { duration: formatRange(range.hours / 2) })}
          >
            <ChevronLeft className="w-4 h-4" />
          </Button>
          <span className="text-sm font-medium text-white min-w-[180px] text-center">
            {new Date(rangeStartMs).toLocaleString(undefined, {
              weekday: 'short',
              month: 'short',
              day: 'numeric',
              hour: '2-digit',
              minute: '2-digit',
            })}
            {' → '}
            {new Date(rangeEndMs).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}
          </span>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setWindowOffsetMs((v) => v + stepMs)}
            className="p-1.5"
            title={t('queue.timeline.window.forward', { duration: formatRange(range.hours / 2) })}
          >
            <ChevronRight className="w-4 h-4" />
          </Button>
          {windowOffsetMs !== 0 && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setWindowOffsetMs(0)}
              className="text-xs text-bambu-green"
            >
              {t('queue.timeline.window.now')}
            </Button>
          )}
          <div
            role="group"
            aria-label={t('queue.timeline.window.zoom')}
            title={t('queue.timeline.window.zoom')}
            className="flex items-center rounded-lg border border-bambu-dark-tertiary overflow-hidden ml-1"
          >
            {RANGES.map((r) => (
              <button
                key={r.hours}
                type="button"
                onClick={() => selectRange(r.hours)}
                aria-pressed={r.hours === range.hours}
                className={`px-2 py-1 text-xs transition-colors ${
                  r.hours === range.hours
                    ? 'bg-bambu-green/20 text-bambu-green'
                    : 'text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary'
                }`}
              >
                {formatRange(r.hours)}
              </button>
            ))}
          </div>
          {onManageReservations && (
            <Button variant="ghost" size="sm" onClick={onManageReservations} className="text-xs">
              <CalendarClock className="w-3.5 h-3.5" />
              {t('queue.reservations.manage')}
            </Button>
          )}
        </div>
        {allDoneBy && (
          <span className="text-xs text-bambu-gray flex items-center gap-1.5">
            <Clock className="w-3.5 h-3.5" />
            {t('queue.timeline.allDoneBy', {
              time: allDoneBy.toLocaleString(undefined, {
                weekday: 'short',
                hour: '2-digit',
                minute: '2-digit',
              }),
            })}
          </span>
        )}
      </div>

      {/* Empty-state notice when the fleet is idle and no queued item is
          committed (no scheduled_time / no active print to chain off).
          Without this, users see striped lanes with no bars and assume the
          timeline is broken — common confusion from the GHSA-r2qv era. */}
      {lanes.length > 0 && events.length === 0 && (
        <div className="mb-4 p-3 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark/40 text-xs text-bambu-gray">
          {t('queue.timeline.nothingCommitted')}
        </div>
      )}

      {lanes.length === 0 ? (
        <div className="flex flex-col items-center justify-center py-16 text-bambu-gray">
          <Layers className="w-12 h-12 mb-3 opacity-30" />
          <p className="text-sm">{t('queue.timeline.noData')}</p>
        </div>
      ) : (
        <div className="bg-bambu-dark-secondary rounded-xl border border-bambu-dark-tertiary overflow-hidden">
          {/* Hour axis */}
          <div className="flex border-b border-bambu-dark-tertiary">
            <div className="w-32 sm:w-40 shrink-0 px-3 py-2 text-xs font-medium text-bambu-gray border-r border-bambu-dark-tertiary">
              {t('queue.timeline.printerColumnHeader')}
            </div>
            <div ref={axisTrackRef} className="relative flex-1 h-9">
              {hourTicks.map((tick) => (
                <div
                  key={tick.ms}
                  className="absolute top-0 bottom-0 border-l border-bambu-dark-tertiary/40 text-[10px] sm:text-xs text-bambu-gray pl-1 flex items-center"
                  style={{ left: `${tick.pct}%` }}
                >
                  {tick.label}
                </div>
              ))}
            </div>
          </div>

          {/* Lanes */}
          <div ref={trackRef} className="relative">
            {lanes.map((lane) => {
              const laneBars = barsByLane.get(lane.key) ?? [];
              const rowCount = laneBars.reduce((n, bar) => Math.max(n, bar.row + 1), 1);
              return (
                <div key={lane.key} className="flex border-b border-bambu-dark-tertiary/40 last:border-b-0">
                  <div className="w-32 sm:w-40 shrink-0 px-3 py-3 border-r border-bambu-dark-tertiary flex items-center gap-2">
                    <PrinterIcon className={`w-3.5 h-3.5 shrink-0 ${
                      lane.printerId == null && lane.targetModel == null
                        ? 'text-orange-600 dark:text-orange-400'
                        : lane.targetModel
                          ? 'text-blue-600 dark:text-blue-400'
                          : 'text-bambu-green'
                    }`} />
                    <span className="text-sm text-white truncate">{lane.label}</span>
                  </div>
                  <div
                    className="relative flex-1"
                    style={{
                      height:
                        rowCount * LANE_BAR_HEIGHT_PX + (rowCount - 1) * ROW_GAP_PX + 2 * LANE_PADDING_PX,
                    }}
                  >
                    {/* Hour grid lines */}
                    {hourTicks.map((tick) => (
                      <div
                        key={tick.ms}
                        className="absolute top-0 bottom-0 border-l border-bambu-dark-tertiary/30"
                        style={{ left: `${tick.pct}%` }}
                      />
                    ))}

                    {/* Idle background — diagonal stripes hint that the lane
                        is sittable. Rendered behind bars so they overlay it. */}
                    <div
                      className="absolute inset-0 opacity-30"
                      style={{
                        backgroundImage:
                          'repeating-linear-gradient(45deg, transparent, transparent 6px, rgba(255,255,255,0.04) 6px, rgba(255,255,255,0.04) 12px)',
                      }}
                      aria-hidden
                    />

                    {/* Reservation bands (#2785) — behind the job bars, so
                        a print overlapping one shows on top of it. */}
                    {lane.printerId != null &&
                      (reservationsByPrinter.get(lane.printerId) ?? []).map((band) => {
                        const startMs = Math.max(rangeStartMs, band.start);
                        const endMs = Math.min(rangeEndMs, band.end);
                        if (endMs <= startMs) return null;
                        const leftPct = ((startMs - rangeStartMs) / rangeMs) * 100;
                        const widthPct = ((endMs - startMs) / rangeMs) * 100;
                        const title = [
                          t('queue.reservations.reserved'),
                          band.occ.label || null,
                          band.occ.created_by_username || null,
                          `${formatTooltipTime(new Date(band.start))} → ${formatTooltipTime(new Date(band.end))}`,
                        ].filter(Boolean).join(' · ');
                        return (
                          <div
                            key={band.key}
                            data-testid="reservation-band"
                            title={title}
                            className="absolute top-1 bottom-1 rounded border border-dashed border-amber-500/60 bg-amber-500/10 overflow-hidden px-1.5 flex items-end"
                            style={{
                              left: `${leftPct}%`,
                              width: `${widthPct}%`,
                              backgroundImage:
                                'repeating-linear-gradient(135deg, transparent, transparent 5px, rgba(245,158,11,0.12) 5px, rgba(245,158,11,0.12) 10px)',
                            }}
                          >
                            <span className="text-[10px] text-amber-600 dark:text-amber-300 truncate leading-tight">
                              {band.occ.label || t('queue.reservations.reserved')}
                            </span>
                          </div>
                        );
                      })}

                    {/* Job bars */}
                    {laneBars.map(({ ev, leftPct, widthPct, row }) => {
                      const displayName = ev.item.archive_name
                        || ev.item.library_file_name
                        || `#${ev.item.id}`;
                      const thumbnailUrl = queueItemThumbnailUrl(ev.item);
                      const isPrinting = ev.type === 'printing';
                      const isBatched = ev.item.batch_id != null;
                      const tooltipParts = [
                        displayName,
                        `${formatTooltipTime(ev.estimatedStart)} → ${formatTooltipTime(ev.estimatedEnd)}`,
                        ev.item.print_time_seconds ? formatDuration(ev.item.print_time_seconds) : null,
                        isPrinting && ev.progress != null ? `${Math.round(ev.progress)}%` : null,
                        ev.item.batch_name ? `batch: ${ev.item.batch_name}` : null,
                      ].filter(Boolean).join(' · ');
                      return (
                        <button
                          key={ev.item.id}
                          onClick={() => onItemClick(ev.item)}
                          title={tooltipParts}
                          className={`absolute rounded-md transition-all hover:brightness-110 hover:z-10 overflow-hidden flex items-center gap-1.5 px-1.5 text-left ${
                            isPrinting
                              ? 'bg-blue-500/30 border border-blue-400/60'
                              : isBatched
                                ? 'bg-cyan-500/20 border border-cyan-400/50'
                                : 'bg-bambu-green/20 border border-bambu-green/40'
                          }`}
                          style={{
                            left: `${leftPct}%`,
                            width: `max(${MIN_BAR_PX}px, ${widthPct}%)`,
                            top: LANE_PADDING_PX + row * (LANE_BAR_HEIGHT_PX + ROW_GAP_PX),
                            height: LANE_BAR_HEIGHT_PX,
                          }}
                        >
                          {thumbnailUrl && (
                            <img
                              src={thumbnailUrl}
                              alt=""
                              className="w-7 h-7 rounded object-cover shrink-0 bg-bambu-dark"
                            />
                          )}
                          <div className="min-w-0 flex-1">
                            <div className="text-xs text-white font-medium truncate leading-tight">
                              {displayName}
                            </div>
                            <div className="text-[10px] text-bambu-gray truncate leading-tight">
                              {ev.item.print_time_seconds ? formatDuration(ev.item.print_time_seconds) : ''}
                              {isPrinting && ev.progress != null ? ` · ${Math.round(ev.progress)}%` : ''}
                            </div>
                          </div>
                          {isPrinting && ev.progress != null && (
                            <div
                              className="absolute bottom-0 left-0 h-0.5 bg-blue-300"
                              style={{ width: `${ev.progress}%` }}
                              aria-hidden
                            />
                          )}
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            })}

            {/* NOW line — drawn on top of all lanes. Use the same
                label-column offset (w-32 sm:w-40) as the lanes so the line
                aligns exactly with the time track. */}
            {nowInView && (
              <div className="absolute top-0 bottom-0 pointer-events-none z-20 flex inset-x-0">
                <div className="w-32 sm:w-40 shrink-0" />
                <div className="relative flex-1">
                  <div
                    className="absolute top-0 bottom-0 w-0.5 bg-red-400 shadow-[0_0_8px_rgba(248,113,113,0.6)]"
                    style={{ left: `${nowPct}%` }}
                  >
                    <div className="absolute -top-1 -left-1 w-2.5 h-2.5 bg-red-400 rounded-full" />
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
