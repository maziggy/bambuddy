/**
 * Print time of a queued job with alternatives (#3823).
 *
 * Until a printer takes one of its versions, such a job runs none of them in
 * particular (a file on it may only be one the scheduler checked against a
 * printer), and the backend reports the longest of its versions' times as the
 * job's time.
 * The queue row then says "up to" when the versions differ, and lists each
 * model's time in a tooltip.
 */

interface TimedQueueItem {
  print_time_seconds?: number | null;
  printer_id?: number | null;
  variants?: Array<{ target_model: string; print_time_seconds?: number | null }>;
}

export interface AlternativeTimes {
  /** Each version's model and time, in the job's priority order. */
  times: Array<{ model: string; seconds: number | null }>;
  /** The versions' times are not all the same, so the job's time is a maximum. */
  differs: boolean;
}

/**
 * The versions' times of a job that still waits for a printer to take one of
 * them, which is one with versions and no printer, as on the queue page; null
 * for any other job, and for one a printer has taken (its file's time is then
 * the job's).
 */
export function alternativeTimes(item: TimedQueueItem): AlternativeTimes | null {
  const variants = item.variants ?? [];
  if (variants.length === 0 || item.printer_id != null) return null;
  const times = variants.map((v) => ({ model: v.target_model, seconds: v.print_time_seconds || null }));
  const known = times.map((t) => t.seconds).filter((s): s is number => s != null);
  if (known.length === 0) return null;
  // An alternative without a time makes the job's time a maximum too: it may run longer.
  const differs = known.length < times.length || known.some((s) => s !== known[0]);
  return { times, differs };
}

/**
 * Compares two jobs by print time for the queue's "Print time" sort, shortest
 * first. Jobs without a time sort last, in either direction, so flipping the
 * sort brings the longest jobs to the top rather than the unknown ones.
 */
export function comparePrintTime(
  a: TimedQueueItem,
  b: TimedQueueItem,
  ascending: boolean,
): number {
  const aTime = a.print_time_seconds || null;
  const bTime = b.print_time_seconds || null;
  if (aTime == null || bTime == null) {
    if (aTime == null && bTime == null) return 0;
    return aTime == null ? 1 : -1;
  }
  return ascending ? aTime - bTime : bTime - aTime;
}
