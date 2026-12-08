/**
 * Which hotend a slot feeds on a printer with a hotend rack (H3C, P3C), and
 * which hotend a K profile is filed under there.
 */

import { describe, it, expect } from 'vitest';

import type { NozzleRackSlot } from '../../api/client';
import {
  feedsSlicedHotend,
  formatRackHotend,
  kProfileHotendNumber,
  namesSlicedHotend,
  rackHotendFits,
  rackHotendForSlot,
  rackHotendNozzle,
  rackHotends,
} from '../../utils/rackHotend';

function hotend(id: number, diameter: string, type: string, addrId?: number): NozzleRackSlot {
  return {
    id, nozzle_diameter: diameter, nozzle_type: type, addr_id: addrId ?? null, wear: null, stat: null,
    max_temp: 0, serial_number: `SN${id}`, filament_color: '', filament_id: '', filament_type: '',
  };
}

// An H3C with hotend 1 (0.4 standard) on the toolhead: it reports id 0 and
// keeps its rack position in addr_id.
const H3C = {
  ams: [{ id: 32, ams_type: 6 }],
  vt_tray: [{ id: 248 }],
  nozzle_rack: [hotend(0, '0.4', 'HS01', 0), hotend(18, '0.4', 'HS01'), hotend(19, '0.6', 'HH01'), hotend(23, '0.4', 'HS01')],
};

describe('rackHotendForSlot', () => {
  it('gives AMS 3H slot k hotend k, not the one on the toolhead', () => {
    const found = rackHotendForSlot(H3C, 32, 3);
    expect(found?.position).toBe(3);
    expect(found?.nozzle?.nozzle_diameter).toBe('0.6');
    expect(found?.nozzle?.nozzle_type).toBe('HH01');
  });

  it('finds the mounted hotend by its rack position', () => {
    expect(rackHotendForSlot(H3C, 32, 0)?.nozzle?.id).toBe(0);
  });

  it('gives external input 255 - k hotend k', () => {
    // Ext-8 is input 248, stored as (255, 3).
    const found = rackHotendForSlot(H3C, 255, 3);
    expect(found?.position).toBe(7);
    expect(found?.nozzle?.id).toBe(23);
  });

  it('keeps the position of a hotend the printer has not listed', () => {
    expect(rackHotendForSlot(H3C, 32, 5)).toEqual({ position: 5, nozzle: undefined });
  });

  it('is undefined on printers whose slots feed an extruder', () => {
    // An H2C lists rack nozzles 16-21 too.
    const h2c = { ams: [{ id: 0, ams_type: 3 }], vt_tray: [{ id: 254 }, { id: 255 }], nozzle_rack: [hotend(16, '0.6', 'HH01')] };
    expect(rackHotendForSlot(h2c, 0, 0)).toBeUndefined();
    expect(rackHotendForSlot(h2c, 255, 0)).toBeUndefined();
    expect(rackHotendForSlot({}, 0, 0)).toBeUndefined();
    expect(rackHotendForSlot(null, 0, 0)).toBeUndefined();
  });
});

describe('rackHotends', () => {
  it('lists the hotends by rack position, the mounted one in its place', () => {
    expect(rackHotends(H3C).map((h) => [h.position, h.nozzle.nozzle_diameter])).toEqual([
      [0, '0.4'], [2, '0.4'], [3, '0.6'], [7, '0.4'],
    ]);
  });

  it('leaves out an empty rack position', () => {
    const status = { ...H3C, nozzle_rack: [...H3C.nozzle_rack, hotend(20, '', '')] };
    expect(rackHotends(status).map((h) => h.position)).toEqual([0, 2, 3, 7]);
  });

  it('is empty on a printer without a hotend rack', () => {
    expect(rackHotends({ ams: [{ id: 0, ams_type: 3 }], nozzle_rack: [hotend(16, '0.6', 'HH01')] })).toEqual([]);
    expect(rackHotends(undefined)).toEqual([]);
  });
});

describe('kProfileHotendNumber', () => {
  it('counts rack nozzles from 1, as the printer and Bambu Studio do', () => {
    expect(kProfileHotendNumber(16)).toBe(1);
    expect(kProfileHotendNumber(19)).toBe(4);
  });

  it('is null for a profile filed under no rack nozzle', () => {
    expect(kProfileHotendNumber(null)).toBeNull();
    expect(kProfileHotendNumber(undefined)).toBeNull();
    expect(kProfileHotendNumber(0)).toBeNull();
    expect(kProfileHotendNumber(1)).toBeNull();
  });
});

describe('a spool\'s stored K profile on a rack printer', () => {
  it('keeps the rack nozzle of the profile through the spool form', async () => {
    const { selectionFromKProfiles, hotendKey } = await import('../../components/spool-form/utils');

    const chosen = selectionFromKProfiles([
      { printer_id: 1, extruder: 0, nozzle_diameter: '0.4', nozzle_type: 'HS', nozzle_pos: 18, k_value: 0.015, cali_idx: 1 },
    ]);

    expect(chosen.get(hotendKey(1, 0, '0.4'))?.nozzle_pos).toBe(18);
  });

  it('reads a row stored without one as no rack nozzle', async () => {
    const { selectionFromKProfiles, hotendKey } = await import('../../components/spool-form/utils');

    const chosen = selectionFromKProfiles([{ printer_id: 1, k_value: 0.02, cali_idx: 4 }]);

    expect(chosen.get(hotendKey(1, 0, '0.4'))?.nozzle_pos).toBeNull();
  });
});

describe('rackHotendNozzle (#3883)', () => {
  it('gives the size and flow of the hotend a slot feeds', () => {
    expect(rackHotendNozzle(H3C, 32, 3)).toEqual({ diameter: 0.6, flow: 'HH' });
    expect(rackHotendNozzle(H3C, 32, 0)).toEqual({ diameter: 0.4, flow: 'HS' });
  });

  it('is undefined for an unlisted hotend, one without a size, and a printer without a rack', () => {
    expect(rackHotendNozzle(H3C, 32, 5)).toBeUndefined();
    expect(rackHotendNozzle({ ...H3C, nozzle_rack: [hotend(19, '', '')] }, 32, 3)).toBeUndefined();
    expect(rackHotendNozzle({ ams: [{ id: 0, ams_type: 3 }], nozzle_rack: [hotend(16, '0.6', 'HH01')] }, 0, 0)).toBeUndefined();
  });
});

describe('rackHotendFits (#3883)', () => {
  it.each([
    [{ diameter: 0.6, flow: 'HH' as const }, '0.60', 'High Flow', true],
    [{ diameter: 0.6, flow: 'HH' as const }, '0.6', 'Standard', false],
    [{ diameter: 0.4, flow: 'HS' as const }, '0.60', 'High Flow', false],
    [{ diameter: 0.4, flow: 'HT' as const }, '0.4', 'Standard', false],
    [{ diameter: 0.6, flow: null }, '0.6', 'High Flow', true],
    [{ diameter: 0.6, flow: 'HH' as const }, '0.6', 'Hybrid', true],
    [undefined, '0.6', 'High Flow', true],
    [{ diameter: 0.4, flow: 'HS' as const }, '', '', true],
  ])('%o for %s %s fits: %s', (hotend, diameter, volumeType, fits) => {
    expect(rackHotendFits(hotend, diameter, volumeType)).toBe(fits);
  });
});

describe('the mounted hotend (#3883)', () => {
  it('reads the toolhead entry for the mounted hotend', () => {
    const status = { ...H3C, nozzle_rack: [hotend(0, '0.6', 'HH01', 3)] };
    expect(rackHotendNozzle(status, 32, 3)).toEqual({ diameter: 0.6, flow: 'HH' });
  });
});

describe('feedsSlicedHotend (#3883)', () => {
  const hs04 = { diameter: 0.4, flow: 'HS' as const };

  it('takes only the sliced position, whatever the hotend', () => {
    const req = { rack_position: 2, nozzle_diameter: '0.40', volume_type: 'Standard' };
    expect(feedsSlicedHotend(req, { rackPosition: 2, rackHotend: hs04 })).toBe(true);
    expect(feedsSlicedHotend(req, { rackPosition: 0, rackHotend: hs04 })).toBe(false);
  });

  it('still checks the size at the sliced position', () => {
    const req = { rack_position: 3, nozzle_diameter: '0.60', volume_type: 'High Flow' };
    expect(feedsSlicedHotend(req, { rackPosition: 3, rackHotend: hs04 })).toBe(false);
  });

  it('does not filter on what either side leaves unknown', () => {
    expect(feedsSlicedHotend({ rack_position: 2 }, { rackPosition: undefined })).toBe(true);
    expect(feedsSlicedHotend({ rack_position: 2 }, { rackPosition: 2 })).toBe(true);
    expect(feedsSlicedHotend({}, { rackPosition: 0, rackHotend: hs04 })).toBe(true);
    expect(namesSlicedHotend({})).toBe(false);
    expect(namesSlicedHotend({ rack_position: 0 })).toBe(true);
  });
});

describe('formatRackHotend (#3883)', () => {
  const t = (key: string, options?: Record<string, unknown>) => `${key}:${JSON.stringify(options ?? {})}`;

  it('names the size and the flow', () => {
    expect(formatRackHotend(t, { diameter: '0.60', volumeType: 'High Flow' })).toBe(
      'queueTodo.hotend:{"diameter":"0.6","flow":"printers.nozzleHighFlow:{}"}',
    );
  });

  it('names the hotend by number first, with its size and flow as detail', () => {
    expect(formatRackHotend(t, { number: 4, diameter: '0.60', volumeType: 'High Flow' })).toBe(
      'queueTodo.hotendNumbered:{"number":4,"diameter":"0.6","flow":"printers.nozzleHighFlow:{}"}',
    );
    expect(formatRackHotend(t, { number: 2, diameter: '0.4' })).toBe(
      'queueTodo.hotendNumberedAnyFlow:{"number":2,"diameter":"0.4"}',
    );
    expect(formatRackHotend(t, { number: 9 })).toBe('queueTodo.hotendNumberOnly:{"number":9}');
    expect(formatRackHotend(t, {})).toBe('');
  });

  it('keeps an unknown flow name and leaves out a missing one', () => {
    expect(formatRackHotend(t, { diameter: '0.4', volumeType: 'Hybrid' })).toBe(
      'queueTodo.hotend:{"diameter":"0.4","flow":"Hybrid"}',
    );
    expect(formatRackHotend(t, { diameter: '0.4', volumeType: '' })).toBe('queueTodo.hotendAnyFlow:{"diameter":"0.4"}');
  });
});
