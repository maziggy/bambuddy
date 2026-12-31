// The AMS drying popover's dryer slots, recommendation and running-cycle view (#3892).
//
// PrintersPage owns the popover (position, start controls, mutations); these
// render what goes in it. The recommendation is the backend's drying plan, the
// one auto-drying also uses, so the popover never works out a mixed dryer on
// its own.

import { useTranslation } from 'react-i18next';
import { History, Hourglass, Pencil, Unlink } from 'lucide-react';
import type { DryingPlan } from '../api/client';
import { FilamentSlotCircle } from './FilamentSlotCircle';
import { formatDateOnly, formatDurationFromHours, parseUTCDate } from '../utils/date';
import { formatDryingDetails, formatDryingMinutes, isDriedRecently } from '../utils/dryingPlan';
import { formatDecimal } from '../utils/number';

/** One slot of the dryer as the popover draws it. */
export interface DryerTile {
  slot: number;  // 0-based slot in the unit
  material: string | null;  // tray_type; null for an empty slot
  colorHex: string | null;
  colorName: string | null;
  /** How the slot's spool is named in the popover's text ("PLA Basic Gray"). */
  label: string;
  emptyKind?: 'physical' | 'reset' | null;
  /**
   * The printer reports the slot empty, but an inventory spool is assigned to
   * it: put in without feeding the filament. The tile shows that spool, and
   * the drying plan counts it.
   */
  notLoaded?: boolean;
  /**
   * The printer reports the slot empty and the filament on the external input
   * of the same hotend: fed through its bypass inlet, the spool in the slot.
   * The tile shows that input's tray, the drying plan counts it as loaded.
   */
  bypass?: boolean;
  /** The last drying of the inventory spool assigned to the slot. */
  lastDried?: { at: string; temp: number | null; hours: number | null } | null;
  /** The temperature the drying plan gives this slot's spool on its own; null when it has no settings, undefined without a plan. */
  planTemp?: number | null;
  /** Opens the assign dialog for the slot (for a bypass row, its external input); absent when it cannot be assigned from here. */
  onAssign?: () => void;
  /** Takes the assigned spool off the slot (for a bypass row, its external input), where the card offers Unassign; absent otherwise. Never set together with onAssign. */
  onUnassign?: () => void;
  /** An unassign is running: the button waits, as a second one would fail. */
  unassigning?: boolean;
}

type TFn = (key: string, opts?: Record<string, unknown>) => string;

const HOUR_MS = 60 * 60 * 1000;

/** How long ago a recent drying was, as short as a row allows ("3d ago", "5h ago"). */
function driedAge(at: string, t: TFn): string {
  const dried = parseUTCDate(at);
  const ageMs = dried ? Math.max(0, Date.now() - dried.getTime()) : 0;
  const days = Math.floor(ageMs / (24 * HOUR_MS));
  return days >= 1
    ? t('printers.drying.driedAgeDays', { count: days })
    : t('printers.drying.driedAgeHours', { count: Math.max(1, Math.floor(ageMs / HOUR_MS)) });
}

/**
 * "Dryer slots" with, on the right, the temperature and time Start will run:
 * the popover's current settings, so it follows every edit. Without
 * `settings` (the running cycle's view) the label stands alone.
 */
export function DryerSlotsHeader({ settings }: { settings?: { temp: number; hours: number } | null }) {
  const { t } = useTranslation();
  return (
    <div className="flex items-baseline justify-between gap-2 mb-1">
      {/* A section label, as the card's own "Filaments", not a field label. */}
      <span className="text-[length:var(--pc-t10,10px)] uppercase tracking-wider text-bambu-gray font-medium">{t('printers.drying.dryerSlots')}</span>
      {settings && (
        // Ends where the rows' temperatures end, inside their boxes.
        <span className="pr-[calc(0.5rem+1px)] text-[length:var(--pc-t11,11px)] text-white font-medium tabular-nums shrink-0" data-testid="drying-header-settings">
          {formatDryingDetails(settings.temp, settings.hours)}
        </span>
      )}
    </div>
  );
}

/** Keyboard focus on the popover's controls, the app's green ring. */
export const DRYING_FOCUS_RING = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-bambu-green/60';
/** A coarse pointer (touch) gets rows and buttons at least 40px tall. */
export const DRYING_TOUCH_HEIGHT = '[@media(pointer:coarse)]:min-h-10';
/** The one height of every field, segment and button in the popover, on the card scale. */
export const DRYING_CONTROL_HEIGHT = 'h-7';

/**
 * The dryer's slots, one row each: swatch, spool, how long ago a spool dried
 * in the last week was dried, and the temperature the plan gives that spool:
 * white when it is the one `runTemp` runs, amber (with `flagOver`) when
 * `runTemp` is above it, grey otherwise. Dates and last-drying details are in
 * the tooltip.
 *
 * A row that opens the assign dialog is a button: plain at rest, a lighter
 * background and a pencil on hover or keyboard focus.
 */
export function DryerSlotTiles({
  tiles,
  showDried = true,
  runTemp = null,
  flagOver = false,
}: {
  tiles: DryerTile[];
  showDried?: boolean;
  /** The temperature the dryer runs (or Start will run). */
  runTemp?: number | null;
  /** Mark the spools `runTemp` is above. */
  flagOver?: boolean;
}) {
  const { t } = useTranslation();
  if (tiles.length === 0) {
    return <p className="text-[length:var(--pc-t10,10px)] text-bambu-gray-light">{t('printers.drying.dryerSlotsUnknown')}</p>;
  }
  return (
    <div className="-mx-1.5" data-testid="drying-slot-tiles">
      {tiles.map((tile) => {
        const isEmpty = !tile.material;
        const recent = showDried && !isEmpty && !!tile.lastDried && isDriedRecently(tile.lastDried.at);
        const dried = !isEmpty && tile.lastDried
          ? [
              t('printers.drying.driedWhen', { when: formatDateOnly(tile.lastDried.at) }),
              formatDryingDetails(tile.lastDried.temp, tile.lastDried.hours),
            ].filter(Boolean).join(', ')
          : null;
        const title = [
          isEmpty ? t('printers.drying.emptySlotTitle', { slot: tile.slot + 1 }) : t('printers.drying.spoolInSlot', { spool: tile.label, slot: tile.slot + 1 }),
          tile.notLoaded && t('printers.drying.notLoadedTitle'),
          tile.bypass && t('printers.drying.bypassTitle'),
          dried,
          tile.onAssign && t('printers.drying.clickToAssign'),
        ].filter(Boolean).join('\n');
        // "PLA" stands out, the rest of the name ("Basic Black") is quieter.
        const rest = tile.material && tile.label.startsWith(tile.material)
          ? tile.label.slice(tile.material.length).trim()
          : isEmpty ? '' : tile.label;
        const body = (
          <>
            <span className="shrink-0 flex [&>div]:m-0">
              <FilamentSlotCircle
                trayColor={tile.colorHex}
                trayType={tile.material}
                isEmpty={isEmpty}
                emptyKind={tile.emptyKind}
                slotNumber={tile.slot + 1}
                size="md"
                className=""
              />
            </span>
            <span className="min-w-0 flex-1 flex items-center gap-1">
              <span className="min-w-0 truncate">
                {isEmpty ? (
                  <span className="text-bambu-gray-light">{t('printers.drying.slotEmpty')}</span>
                ) : (
                  <>
                    <span className="text-white font-medium">{tile.material}</span>
                    {rest && <span className="text-bambu-gray-light"> {rest}</span>}
                  </>
                )}
              </span>
              {tile.notLoaded && (
                <span className="shrink-0 text-[length:var(--pc-t10,10px)] text-bambu-gray" data-testid={`drying-slot-not-loaded-${tile.slot}`}>
                  {t('printers.drying.notLoaded')}
                </span>
              )}
              {tile.bypass && (
                <span className="shrink-0 text-[length:var(--pc-t10,10px)] text-bambu-gray" data-testid={`drying-slot-bypass-${tile.slot}`}>
                  {t('printers.drying.bypass')}
                </span>
              )}
              {tile.onAssign && (
                // Hidden until hover or focus where a pointer can hover; on
                // touch it stays, as there is no hover to reveal it.
                <Pencil
                  className="shrink-0 w-[var(--pc-i25,10px)] h-[var(--pc-i25,10px)] text-bambu-gray-light can-hover:opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100 transition-opacity"
                  aria-hidden
                  data-testid={`drying-slot-edit-${tile.slot}`}
                />
              )}
            </span>
            {tile.onUnassign && (
              // Hidden until row hover or focus where a pointer can hover; on
              // touch it stays. The click stays here: the popover remains open.
              <button
                type="button"
                title={t('printers.drying.unassignSpool', { spool: tile.label })}
                aria-label={t('printers.drying.unassignSpool', { spool: tile.label })}
                data-testid={`drying-slot-unassign-${tile.slot}`}
                disabled={tile.unassigning}
                onClick={(e) => { e.stopPropagation(); tile.onUnassign?.(); }}
                className={`shrink-0 -my-1 -mr-0.5 flex items-center justify-center self-stretch min-w-7 rounded-md text-bambu-gray-light enabled:hover:text-white enabled:hover:bg-bambu-dark-tertiary disabled:text-bambu-gray can-hover:opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus:opacity-100 transition-opacity ${DRYING_TOUCH_HEIGHT} ${DRYING_FOCUS_RING}`}
              >
                <Unlink className="w-[var(--pc-i25,10px)] h-[var(--pc-i25,10px)]" aria-hidden />
              </button>
            )}
            {recent && (
              <span className="shrink-0 flex items-center gap-1 text-bambu-gray-light tabular-nums" data-testid={`drying-slot-dried-${tile.slot}`}>
                <History className="w-[var(--pc-i25,10px)] h-[var(--pc-i25,10px)]" aria-hidden />
                <span className="sr-only">{t('printers.drying.driedWhen', { when: driedAge(tile.lastDried!.at, t) })}</span>
                <span aria-hidden>{driedAge(tile.lastDried!.at, t)}</span>
              </span>
            )}
            {!isEmpty && tile.planTemp !== undefined && (
              <span
                className={`shrink-0 w-7 text-right tabular-nums ${
                  tile.planTemp != null && flagOver && runTemp != null && tile.planTemp < runTemp
                    ? 'text-amber-300 font-medium'
                    : tile.planTemp != null && tile.planTemp === runTemp
                      ? 'text-white font-medium'
                      : 'text-bambu-gray-light'
                }`}
                data-testid={`drying-slot-temp-${tile.slot}`}
              >
                {tile.planTemp != null ? `${tile.planTemp}°` : '–'}
              </span>
            )}
          </>
        );
        const className = `w-full min-w-0 flex items-center gap-2 rounded-md px-1.5 py-1 text-left text-[length:var(--pc-t11,11px)] ${DRYING_TOUCH_HEIGHT}`;
        return tile.onAssign ? (
          <button
            key={tile.slot}
            type="button"
            title={title}
            aria-label={title}
            data-testid={`drying-slot-${tile.slot}`}
            onClick={tile.onAssign}
            className={`${className} group hover:bg-bambu-dark-tertiary transition-colors ${DRYING_FOCUS_RING}`}
          >
            {body}
          </button>
        ) : (
          <div key={tile.slot} role="group" title={title} aria-label={title} data-testid={`drying-slot-${tile.slot}`} className={`${className} group`}>
            {body}
          </div>
        );
      })}
    </div>
  );
}

/** "PLA Basic Gray in slot 8, PETG Basic Black in slot 6". */
function spoolsInSlots(slots: number[], tiles: DryerTile[], t: TFn, key = 'printers.drying.spoolInSlot'): string {
  return slots
    .map((slot) => {
      const tile = tiles.find((candidate) => candidate.slot === slot);
      return t(key, { spool: tile?.label ?? '?', slot: slot + 1 });
    })
    .join(', ');
}

/** How a slot's spool is named in a sentence: its label, or "slot 3" without one. */
function spoolName(slot: number, tiles: DryerTile[], t: TFn): string {
  const label = tiles.find((tile) => tile.slot === slot)?.label;
  return label || t('printers.drying.slotN', { slot: slot + 1 });
}

/** "1, 2": 1-based slot numbers. */
function slotNumbers(slots: number[]): string {
  return slots.map((slot) => slot + 1).join(', ');
}

/** The pull-out note's buttons: a control's height, amber. */
const PULL_OUT_BUTTON = `${DRYING_CONTROL_HEIGHT} ${DRYING_TOUCH_HEIGHT} px-2 rounded-lg border border-amber-500/50 text-amber-100 font-medium hover:bg-amber-500/20 transition-colors ${DRYING_FOCUS_RING}`;

/**
 * What the plan says under the slot rows: a warning when the chosen
 * temperature is above what a spool takes, else what the limit costs when the
 * spools disagree (the spool held furthest below what it wants, and the slot
 * that sets the time when it is another one); Studio's pull-out-of-the-inlet
 * guidance and the spools the plan warns about. The values themselves are on
 * the rows and in DryerSlotsHeader.
 */
export function DryingPlanSummary({
  plan,
  tiles,
  currentTemp,
  onUseTemp,
}: {
  plan: DryingPlan;
  tiles: DryerTile[];
  currentTemp: number;
  onUseTemp: (temp: number) => void;
}) {
  const { t } = useTranslation();
  if (plan.temp == null || plan.hours == null) {
    return (
      <p className="text-[length:var(--pc-t10,10px)] text-bambu-gray-light" data-testid="drying-plan-none">
        {t('printers.drying.planNoSettings')}
      </p>
    );
  }
  const counted = plan.trays.filter((tray) => tray.source != null && tray.temp != null);
  // The spools the chosen temperature is above (the slider, the field or a
  // filament preset can all go past the plan).
  const over = counted.filter((tray) => tray.temp! < currentTemp).map((tray) => tray.slot);
  // Only worth naming when the dryer holds spools that want different things.
  const mixed = new Set(counted.map((tray) => `${tray.temp}|${tray.hours}`)).size > 1;
  // Named only when a spool other than the limiting one needs the longest time.
  const timeDiffers = !plan.longest_slots.some((slot) => plan.limiting_slots.includes(slot));
  const notDryable = plan.trays.filter((tray) => tray.material && tray.fully_dryable === false);
  const noSettings = plan.trays.filter((tray) => tray.material && tray.source == null);
  const showPullOut = plan.pull_out_slots.length > 0 && plan.inlet_safe_temp != null;
  // The consequence of the limit: the spools held furthest below what they want,
  // every one of them, so a second spool at the same temperature isn't left out.
  const heldBackAll = counted.filter((tray) => !plan.limiting_slots.includes(tray.slot) && tray.temp! > plan.temp!);
  const heldBackTemp = heldBackAll.reduce<number | null>((most, tray) => (most != null && most >= tray.temp! ? most : tray.temp!), null);
  const heldBackGroup = heldBackAll.filter((tray) => tray.temp === heldBackTemp);
  const heldBack = heldBackGroup.length > 0 ? heldBackGroup[0] : null;
  const consequence = mixed && plan.limiting_slots.length > 0 && over.length === 0
    ? [
        heldBack && (heldBackGroup.length > 1
          ? t('printers.drying.wantsTempSlots', { slots: slotNumbers(heldBackGroup.map((tray) => tray.slot)), temp: heldBack.temp })
          : t('printers.drying.wantsTemp', { spool: spoolName(heldBack.slot, tiles, t), temp: heldBack.temp })),
        timeDiffers && t('printers.drying.timeBy', { count: plan.longest_slots.length, hours: formatDecimal(plan.hours, 1), slots: slotNumbers(plan.longest_slots) }),
      ].filter(Boolean).join(' · ')
    : '';
  if (over.length === 0 && !consequence && !showPullOut && notDryable.length === 0 && noSettings.length === 0) return null;
  return (
    <div className="space-y-1.5" data-testid="drying-plan">
      {over.length > 0 ? (
        <p className="text-[length:var(--pc-t10,10px)] text-amber-300" data-testid="drying-plan-over">
          {t('printers.drying.aboveLimit', { count: over.length, temp: currentTemp, slots: slotNumbers(over) })}
        </p>
      ) : consequence && (
        <p className="text-[length:var(--pc-t10,10px)] text-bambu-gray-light" data-testid="drying-plan-limiting">
          {consequence}
        </p>
      )}
      {showPullOut && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-[length:var(--pc-t10,10px)] text-amber-200 space-y-1.5" data-testid="drying-plan-pull-out">
          <p>
            {t('printers.drying.pullOut', {
              spools: spoolsInSlots(plan.pull_out_slots, tiles, t, 'printers.drying.spoolSlot'),
              temp: plan.temp,
              safeTemp: plan.inlet_safe_temp,
            })}
          </p>
          {/* The controls default to the inlet-safe temperature, as auto-drying
              dries; Studio's recommendation is the opt-in. */}
          {currentTemp === plan.temp ? (
            <button type="button" onClick={() => onUseTemp(plan.inlet_safe_temp!)} className={PULL_OUT_BUTTON}>
              {t('printers.drying.keepLoaded', { temp: plan.inlet_safe_temp })}
            </button>
          ) : (
            <button type="button" onClick={() => onUseTemp(plan.temp!)} className={PULL_OUT_BUTTON}>
              {t('printers.drying.pullOutFirst', { temp: plan.temp })}
            </button>
          )}
        </div>
      )}
      {notDryable.map((tray) => (
        <p key={`dry-${tray.slot}`} className="text-[length:var(--pc-t10,10px)] text-amber-300" data-testid="drying-plan-not-dryable">
          {t('printers.drying.notFullyDryable', { spool: spoolsInSlots([tray.slot], tiles, t) })}
        </p>
      ))}
      {noSettings.map((tray) => (
        <p key={`none-${tray.slot}`} className="text-[length:var(--pc-t10,10px)] text-bambu-gray-light">
          {t('printers.drying.noSettingsFor', { spool: spoolsInSlots([tray.slot], tiles, t) })}
        </p>
      ))}
    </div>
  );
}

// Stands in for the time in "{{time}} left", to split the sentence around it.
const TIME_SLOT = '\u0000';

/** The running cycle: time left, target and current readings, the spools in the dryer. */
export function DryingStatusView({
  minutesLeft,
  stalled,
  targetTemp,
  totalHours,
  filament,
  currentTemp,
  humidity,
  tiles,
}: {
  minutesLeft: number;
  stalled: boolean;
  targetTemp: number | null;
  /** The cycle's length as Bambuddy sent it; null when unknown (started at the printer, or before a restart). */
  totalHours: number | null;
  filament: string | null;
  currentTemp: number | null;
  humidity: number | null;
  tiles: DryerTile[];
}) {
  const { t } = useTranslation();
  // The bar needs the cycle's length, which only a cycle started from
  // Bambuddy has; a countdown longer than it is some other cycle.
  const totalMinutes = totalHours ? totalHours * 60 : null;
  const showBar = !stalled && totalMinutes != null && minutesLeft <= totalMinutes;
  const elapsedPct = showBar ? Math.round(((totalMinutes! - minutesLeft) / totalMinutes!) * 100) : 0;
  const stats: Array<{ key: string; value: string; label: string }> = [
    {
      key: 'target',
      value: targetTemp != null ? `${targetTemp}°C` : '–',
      label: [t('printers.drying.statTarget'), filament].filter(Boolean).join(' · '),
    },
    { key: 'now', value: currentTemp != null ? `${Math.round(currentTemp)}°C` : '–', label: t('printers.drying.statNow') },
    { key: 'humidity', value: humidity != null ? `${Math.round(humidity)}%` : '–', label: t('printers.drying.statHumidity') },
  ];
  return (
    <div className="space-y-2.5" data-testid="drying-status-view">
      {/* The time left is the one number to read at a glance; the header's
          flame already says it is drying. */}
      <div className="flex items-baseline gap-2">
        {stalled ? (
          <span className="flex items-center gap-1.5 text-[length:var(--pc-t11,11px)] text-bambu-gray-light" title={t('printers.drying.notRunningHint')}>
            <Hourglass className="w-[var(--pc-i35,0.875rem)] h-[var(--pc-i35,0.875rem)] shrink-0" aria-hidden />
            {t('printers.drying.notRunning')}
          </span>
        ) : (
          <span className="min-w-0 text-[length:var(--pc-t11,11px)] text-bambu-gray-light" data-testid="drying-status-left">
            {/* The time large, the words around it ("left", "noch") in body
                size, in whatever order the language puts them. */}
            {t('printers.drying.timeRemaining', { time: TIME_SLOT }).split(TIME_SLOT).map((part, i) => (
              <span key={i}>
                {i > 0 && (
                  <span className="text-[length:calc(var(--pc-t11,11px)*1.6)] leading-tight font-semibold text-white tabular-nums">
                    {formatDryingMinutes(minutesLeft)}
                  </span>
                )}
                {part}
              </span>
            ))}
          </span>
        )}
        {showBar && (
          <span className="ml-auto text-[length:var(--pc-t10,10px)] text-bambu-gray-light tabular-nums shrink-0" data-testid="drying-status-total">
            {t('printers.drying.ofTotal', { time: formatDurationFromHours(totalHours!) })}
          </span>
        )}
      </div>
      {showBar && (
        <div
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={elapsedPct}
          aria-label={t('printers.drying.timeRemaining', { time: formatDryingMinutes(minutesLeft) })}
          data-testid="drying-status-progress"
          className="h-1.5 rounded-full bg-bambu-dark overflow-hidden"
        >
          <div className="h-full rounded-full bg-amber-400 transition-all" style={{ width: `${elapsedPct}%` }} />
        </div>
      )}
      {/* Spread across the row, the last column ending at the right edge. */}
      <dl className="flex justify-between gap-3">
        {stats.map((stat, i) => (
          <div key={stat.key} className={`min-w-0 ${i === stats.length - 1 ? 'text-right' : ''}`} data-testid={`drying-status-${stat.key}`}>
            <dt className="text-[length:var(--pc-t10,10px)] text-bambu-gray-light truncate">{stat.label}</dt>
            <dd className="text-[length:var(--pc-t11,11px)] font-medium text-white tabular-nums">{stat.value}</dd>
          </div>
        ))}
      </dl>
      <div>
        <DryerSlotsHeader />
        <DryerSlotTiles tiles={tiles} showDried={false} runTemp={targetTemp} />
      </div>
    </div>
  );
}
