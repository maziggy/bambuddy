import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, CalendarClock } from 'lucide-react';
import type { ReservationOccurrence } from '../api/client';
import { formatETA, parseUTCDate } from '../utils/date';

type TimeFormat = 'system' | '12h' | '24h';

interface Props {
  printerId: number;
  /** Reservation windows from /printer-reservations/occurrences, any printers. */
  occurrences?: ReservationOccurrence[];
  /** A print started outside Bambuddy runs in this reservation (from the printer status). */
  warning?: { label: string; end: string } | null;
  timeFormat?: TimeFormat;
}

function untilText(end: Date, now: number, timeFormat: TimeFormat, t: (key: string) => string): string {
  return formatETA(Math.max((end.getTime() - now) / 60000, 0), timeFormat, t, now);
}

/**
 * "Reserved for X until ..." on a printer card for the whole reservation
 * window, printing or not (#2785). Turns into a warning when a print started
 * outside Bambuddy runs in the reservation.
 */
export function PrinterReservationNotice({ printerId, occurrences, warning, timeFormat = 'system' }: Props) {
  const { t } = useTranslation();
  // Re-render each minute so the badge comes and goes with the window, not
  // only when the printer's status changes.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(id);
  }, []);

  if (warning) {
    const end = parseUTCDate(warning.end);
    const until = end ? untilText(end, now, timeFormat, t) : '';
    return (
      <div
        className="mt-2 flex items-center gap-2 rounded-lg border border-red-300 bg-red-50 px-2 py-1.5 text-xs text-red-700 dark:border-red-500/30 dark:bg-red-500/15 dark:text-red-400"
        data-testid="reservation-warning"
        role="status"
      >
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0">
          {warning.label
            ? t('queue.reservations.externalPrintWarning', { name: warning.label, until })
            : t('queue.reservations.externalPrintWarningNoLabel', { until })}
        </span>
      </div>
    );
  }

  const active = (occurrences ?? []).find((occ) => {
    if (!occ.printer_ids.includes(printerId)) return false;
    const start = parseUTCDate(occ.start)?.getTime();
    const end = parseUTCDate(occ.end)?.getTime();
    return start != null && end != null && start <= now && now < end;
  });
  if (!active) return null;

  const end = parseUTCDate(active.end) as Date;
  const until = untilText(end, now, timeFormat, t);
  const name = active.label || active.created_by_username || '';
  return (
    <div
      className="mt-2 flex items-center gap-2 rounded-lg border border-amber-300 bg-amber-50 px-2 py-1.5 text-xs text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/15 dark:text-amber-400"
      data-testid="reservation-badge"
    >
      <CalendarClock className="h-3.5 w-3.5 shrink-0" />
      <span className="min-w-0 truncate">
        {name
          ? t('queue.reservations.reservedFor', { name, until })
          : t('queue.reservations.reservedUntil', { until })}
      </span>
    </div>
  );
}
