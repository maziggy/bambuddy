/**
 * Reading the scheduler's `waiting_reason` (#3074).
 *
 * The backend writes one sentence per held queue item and encodes one bit in
 * its shape: a reason made only of `Busy: ...` clauses means the job starts by
 * itself once a printer frees up, and anything else means somebody has to do
 * something — load filament, switch a printer on, confirm a plate. The
 * scheduler uses that bit to decide whether a hold is worth a notification
 * (`PrintScheduler._is_busy_only`), and the UI needs the same distinction to
 * decide whether a held item still belongs on a forecast. Plate clearance
 * is a separate, conditional timeline forecast (#4104).
 *
 * Kept in one place on this side too, so the two halves of the contract are one
 * grep apart.
 */

/** Does this reason mean "waiting its turn", rather than "waiting for you"? */
export function isBusyOnlyWaitingReason(reason: string | null | undefined): boolean {
  if (!reason) return false;
  return reason
    .split(' | ')
    .map(part => part.trim())
    .every(part => part.startsWith('Busy:'));
}

/** A conditional timeline forecast: the only user action needed is plate confirmation. */
export function isPlateConfirmationWaitingReason(reason: string | null | undefined): boolean {
  if (!reason) return false;
  const parts = reason.split(' | ').map(part => part.trim());
  const isPlate = (part: string) => part.startsWith('Waiting for plate confirmation:');
  return parts.some(isPlate) && parts.every(part => part.startsWith('Busy:') || isPlate(part));
}

const FILAMENT_PREFIX = 'Waiting for filament: ';
const HAS_PRIORITY_SUFFIX = ' · has priority';
const PRIORITY_IN_SUFFIX = /^(.*) · priority in (\d+) h$/s;

const NO_MATCH_PREFIX = 'No matching material/color. Waiting on ';
// A P3C job held until its filament is in a hotend (#4051, `_NOT_LOADED_PREFIX`).
const NOT_LOADED_PREFIX = 'Waiting for filament to be loaded: ';
const escapeRegExp = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
// A translatable clause: at the start of a part or after "; " (cross-model
// reasons are "<model>: <reason>" joined by "; "), with an optional model label.
// Its text runs to the next "; <label>: " or the end, because the filament list
// itself is "; "-joined.
const CLAUSE = new RegExp(
  `(^|; )((?:[^;]*?: )?)(${[FILAMENT_PREFIX, NOT_LOADED_PREFIX, NO_MATCH_PREFIX].map(escapeRegExp).join('|')})(.*?)(?=; [^;:|]+: |$)`,
  'gs',
);

const CLAUSE_KEYS: Record<string, string> = {
  [FILAMENT_PREFIX]: 'queue.waiting.filament',
  [NOT_LOADED_PREFIX]: 'queue.waiting.notLoaded',
  [NO_MATCH_PREFIX]: 'queue.waiting.noMatch',
};

const translateClauses = (t: Translate) => (part: string): string =>
  part.replace(CLAUSE, (_m, lead: string, label: string, prefix: string, what: string) =>
    `${lead}${label}${t(CLAUSE_KEYS[prefix], { what })}`,
  );

type Translate = (key: string, options?: Record<string, unknown>) => string;

/**
 * Render the scheduler's English `waiting_reason` in the user's language (#3587).
 *
 * Wire format: " | "-separated parts, optionally followed (at the very end of
 * the whole string) by " · priority in N h" or " · has priority". Only the
 * filament prefixes and that suffix are translated; every other
 * part (Busy, offline, matcher text) stays as the backend wrote it.
 */
export function formatWaitingReason(reason: string, t: Translate): string {
  let body = reason;
  let suffix = '';
  if (body.endsWith(HAS_PRIORITY_SUFFIX)) {
    body = body.slice(0, -HAS_PRIORITY_SUFFIX.length);
    suffix = t('queue.waiting.hasPriority');
  } else {
    const m = PRIORITY_IN_SUFFIX.exec(body);
    if (m) {
      body = m[1];
      suffix = t('queue.waiting.priorityIn', { hours: m[2] });
    }
  }
  const text = body
    .split(' | ')
    .map(translateClauses(t))
    .join(' | ');
  return suffix ? `${text} · ${suffix}` : text;
}

// A short spool in a "Waiting for filament: " clause (#3659), as the scheduler
// words it: "P1 (needs more filament)" for a printer of an "any model" job
// (`_SHORT_FILAMENT_NEED`), "PLA (20 g left, needs 300 g)" or "PLA (needs 300 g)"
// on a job's own printer (`_describe_deficit`). A filament not loaded at all
// reads "PLA #FFFFFF" or "P1 (needs PLA #FFFFFF)" and is not one.
const SHORT_SPOOL = /\(needs more filament\)|\(\d+ g left, needs \d+ g\)|\(needs \d+ g\)/;

// One short spool of a job on its own printer, as `_describe_deficit` words it.
const PINNED_SHORT_ENTRY = /[^,]*? \((?:\d+ g left, )?needs \d+ g\)/g;

/**
 * Does this reason say the job waits because a spool is too short (#3659)?
 *
 * Such a job can be released with "Print anyway", as a staged one can (#1496);
 * one whose filament is not loaded at all cannot. A job on its own printer
 * (`pinned`) names its missing filaments next to its short spools (#3966), and
 * "Print anyway" would print without them, so it only qualifies when every
 * filament it waits for is a short spool. A job for any printer of a model
 * qualifies with one short printer: a printer that lacks a filament is still
 * passed over for it.
 */
export function isShortFilamentWaitingReason(
  reason: string | null | undefined,
  { pinned = false }: { pinned?: boolean } = {},
): boolean {
  if (!reason) return false;
  const parts = reason.split(' | ').filter(part => part.includes(FILAMENT_PREFIX) && SHORT_SPOOL.test(part));
  if (!pinned) return parts.length > 0;
  return parts.some(part => {
    const body = part
      .slice(part.indexOf(FILAMENT_PREFIX) + FILAMENT_PREFIX.length)
      .replace(/ · (?:has priority|priority in \d+ h)$/, '');
    return body.replace(PINNED_SHORT_ENTRY, '').replace(/[,\s]/g, '') === '';
  });
}
