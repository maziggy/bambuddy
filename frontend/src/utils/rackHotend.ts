import type { NozzleRackSlot } from '../api/client';
import { FLOW_NAME_KEYS, normaliseFlow, volumeTypeFlow, type NozzleFlow } from './nozzleFlow';
import { EXTERNAL_AMS_ID, externalHotend, externalTrayId, isRackAms, layoutAmsType, trayLayoutOf } from './trayIds';

/**
 * Which hotend a slot feeds on a printer with a hotend rack (H3C, P3C), and
 * which hotend a K profile belongs to there.
 *
 * Rack AMS slot k and external input 255 - k feed hotend k and no other
 * (Bambu Studio's `DevAmsTray::get_nozzle_addr_id`), and the hotends can differ
 * in size and flow. The printer files each K profile under the one hotend it
 * was measured on: `nozzle_pos` = 16 + the rack position, as the hotend's own
 * id in the nozzle list. The hotend on the toolhead reports id 0 and keeps its
 * position in `addr_id`. Mirrors `rack_hotend_for_slot` in the backend's
 * `slot_nozzle.py`.
 */

/** A rack hotend's id in the nozzle list and its `nozzle_pos` in a K profile: 16 + its position. */
export const RACK_NOZZLE_ID_BASE = 16;
const MOUNTED_NOZZLE_ID = 0;
/** How far two nozzle sizes may differ and still be one size ("0.4" against "0.40"). Mirrors the backend's NOZZLE_DIAMETER_TOLERANCE. */
const NOZZLE_DIAMETER_TOLERANCE = 0.05;

export interface RackHotend {
  /** 0-based rack position; the hotend is shown as number `position + 1`. */
  position: number;
  /** The hotend as the printer lists it; undefined while it lists none there. */
  nozzle?: NozzleRackSlot;
}

interface RackStatus {
  ams?: ReadonlyArray<{ id: number; ams_type?: number | null }> | null;
  vt_tray?: ReadonlyArray<{ id?: number | null }> | null;
  nozzle_rack?: NozzleRackSlot[] | null;
}

/**
 * The hotend the stored slot `(amsId, trayId)` feeds; undefined on a printer
 * without a hotend rack and for a slot that is neither a rack AMS's nor an
 * external input.
 */
export function rackHotendForSlot(
  status: RackStatus | null | undefined,
  amsId: number,
  trayId: number,
): RackHotend | undefined {
  if (!status) return undefined;
  const layout = trayLayoutOf(status.ams, status.vt_tray);
  let position: number;
  if (amsId === EXTERNAL_AMS_ID) {
    if (!layout.rack) return undefined;
    position = externalHotend(externalTrayId(trayId));
  } else if (isRackAms(layoutAmsType(layout, amsId))) {
    position = trayId;
  } else {
    return undefined;
  }
  const nozzle = (status.nozzle_rack ?? []).find(
    (n) => n.id === RACK_NOZZLE_ID_BASE + position || (n.id === MOUNTED_NOZZLE_ID && n.addr_id === position),
  );
  return { position, nozzle };
}

/**
 * Every hotend a rack printer lists, by rack position; empty on a printer
 * without a hotend rack (an H2C's rack nozzles are not fed one slot each).
 */
export function rackHotends(status: RackStatus | null | undefined): Required<RackHotend>[] {
  if (!status || !trayLayoutOf(status.ams, status.vt_tray).rack) return [];
  const hotends: Required<RackHotend>[] = [];
  for (const nozzle of status.nozzle_rack ?? []) {
    if (!nozzle.nozzle_diameter) continue; // an empty rack position
    const position = nozzle.id >= RACK_NOZZLE_ID_BASE
      ? nozzle.id - RACK_NOZZLE_ID_BASE
      : nozzle.id === MOUNTED_NOZZLE_ID && typeof nozzle.addr_id === 'number' ? nozzle.addr_id : null;
    if (position !== null && !hotends.some((h) => h.position === position)) hotends.push({ position, nozzle });
  }
  return hotends.sort((a, b) => a.position - b.position);
}

/**
 * The hotend number (1-based, as on the printer and in Bambu Studio) a K
 * profile's `nozzle_pos` names; null for a profile filed under no rack hotend.
 */
export function kProfileHotendNumber(nozzlePos: number | null | undefined): number | null {
  if (typeof nozzlePos !== 'number' || nozzlePos < RACK_NOZZLE_ID_BASE) return null;
  return nozzlePos - RACK_NOZZLE_ID_BASE + 1;
}

/** The size and flow of the rack hotend a slot feeds, as the filament matcher compares them (#3883). */
export interface RackHotendNozzle {
  diameter: number;
  /** Null when the printer does not say. */
  flow: NozzleFlow | null;
}

/**
 * The size and flow of the hotend the stored slot `(amsId, trayId)` feeds;
 * undefined wherever `rackHotendForSlot` names no listed hotend, or the
 * printer lists it without a size. Mirrors `rack_hotend_nozzle` in the
 * backend's `slot_nozzle.py`.
 */
export function rackHotendNozzle(
  status: RackStatus | null | undefined,
  amsId: number,
  trayId: number,
): RackHotendNozzle | undefined {
  const nozzle = rackHotendForSlot(status, amsId, trayId)?.nozzle;
  const diameter = Number.parseFloat(nozzle?.nozzle_diameter ?? '');
  if (!nozzle || !(diameter > 0)) return undefined;
  return { diameter, flow: normaliseFlow(nozzle.nozzle_type) };
}

/**
 * Whether a slot's rack hotend is the nozzle a filament was sliced for (#3883).
 *
 * Unknown on either side fits: a slot whose hotend is not reported, a printer
 * without a rack and a file that names no nozzle keep the matching they had.
 * The flow counts only when both sides name one. Mirrors `rack_hotend_fits` in
 * the backend's `slot_nozzle.py`, so the print dialog and the scheduler agree.
 */
export function rackHotendFits(
  hotend: RackHotendNozzle | undefined,
  diameter: string | null | undefined,
  volumeType?: string | null,
): boolean {
  if (!hotend) return true;
  const wanted = Number.parseFloat(diameter ?? '');
  if (!(wanted > 0)) return true;
  if (Math.abs(hotend.diameter - wanted) >= NOZZLE_DIAMETER_TOLERANCE) return false;
  const wantedFlow = volumeTypeFlow(volumeType);
  return !wantedFlow || !hotend.flow || wantedFlow === hotend.flow;
}

/** What a filament requirement says of the rack hotend it was sliced for (#3883). */
export interface SlicedHotend {
  /** 0-based rack position: the file's `group_id` on an H3C / P3C. */
  rack_position?: number;
  /** "0.60" */
  nozzle_diameter?: string;
  /** "High Flow" */
  volume_type?: string;
}

/** What a loaded tray says of the rack hotend it feeds (#3883). */
export interface RackTray {
  rackPosition?: number;
  rackHotend?: RackHotendNozzle;
}

/** Whether a requirement names a rack hotend at all, so the matcher filters on it. */
export function namesSlicedHotend(req: SlicedHotend): boolean {
  return req.rack_position != null || Boolean(req.nozzle_diameter);
}

/**
 * Whether a tray feeds the rack hotend a requirement was sliced for (#3883).
 *
 * On an H3C / P3C the printer only takes the filament from the slot of the
 * position the file names, even when another hotend is the same size and flow
 * (#3886, #3898). The size and flow then catch a hotend swapped since slicing.
 * Unknown on either side is not filtered. Mirrors `_tray_feeds_sliced_hotend`
 * in the backend's print scheduler.
 */
export function feedsSlicedHotend(req: SlicedHotend, tray: RackTray): boolean {
  if (req.rack_position != null && tray.rackPosition != null && tray.rackPosition !== req.rack_position) {
    return false;
  }
  return rackHotendFits(tray.rackHotend, req.nozzle_diameter, req.volume_type);
}

type Translate = (key: string, options?: Record<string, unknown>) => string;

/**
 * "hotend 4, 0.6 mm High Flow": the rack hotend an H3C / P3C file was sliced
 * for (#3883), by number (from 1) with its size and flow as detail, in the
 * user's language. Without a number, "0.6 mm High Flow hotend". A flow name
 * that is not a known one is shown as the slicer wrote it. Empty when neither
 * is known.
 */
export function formatRackHotend(
  t: Translate,
  hotend: { number?: number | null; diameter?: string | null; volumeType?: string | null },
): string {
  const { number, diameter, volumeType } = hotend;
  const flow = volumeTypeFlow(volumeType);
  const flowName = flow ? t(FLOW_NAME_KEYS[flow]) : (volumeType ?? '').trim();
  const size = Number.parseFloat(diameter ?? '');
  const shown = size > 0 ? String(size) : '';
  if (number != null) {
    if (!shown) return t('queueTodo.hotendNumberOnly', { number });
    return flowName
      ? t('queueTodo.hotendNumbered', { number, diameter: shown, flow: flowName })
      : t('queueTodo.hotendNumberedAnyFlow', { number, diameter: shown });
  }
  if (!shown) return '';
  return flowName
    ? t('queueTodo.hotend', { diameter: shown, flow: flowName })
    : t('queueTodo.hotendAnyFlow', { diameter: shown });
}
