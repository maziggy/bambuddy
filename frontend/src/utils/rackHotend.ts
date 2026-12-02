import type { NozzleRackSlot } from '../api/client';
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
