/** The colours a forced slot accepts (#3721). Twin of the server's approved_colors.py and forced_trays. */
import { describe, expect, it } from 'vitest';
import type { ApprovedColor } from '../../api/client';
import { acceptedColors, assignAcceptedTrays, fitsAccepted, forcedVariant, joinColorNames } from '../../utils/approvedColors';

const WHITE = '#FFFFFF';
const GREY = '#8E9089';
const BLACK = '#000000';
const forced = (alt_colors: unknown, own: Partial<ApprovedColor> = {}) =>
  acceptedColors({ color: WHITE, ...own, force_color_match: true, alt_colors: alt_colors as ApprovedColor[] });

describe('acceptedColors', () => {
  it('lists the own colour first, then the others in order', () => {
    expect(forced([{ color: GREY, color_name: 'Grey' }, { color: BLACK }]).map((c) => c.color)).toEqual([WHITE, GREY, BLACK]);
  });
  it('is the own colour alone without a forced match or a list', () => {
    expect(acceptedColors({ color: WHITE, alt_colors: [{ color: GREY }] })).toEqual([{ color: WHITE }]);
    expect(forced(undefined)).toEqual([{ color: WHITE }]);
    expect(forced('Grey')).toEqual([{ color: WHITE }]);
  });
  it('leaves out malformed colours', () => {
    expect(forced([null, 'x', {}, { color: 5 }, { color: '' }, { color: '#FFF' }, { color: 'Grey' }, { color: '8E9089FF' }])).toEqual([
      { color: WHITE },
      { color: '8E9089FF' },
    ]);
  });
  it('leaves out duplicates by hex and variant, and keeps another variant', () => {
    expect(
      forced([{ color: 'ffffffff' }, { color: WHITE, tray_info_idx: 'GFA01' }, { color: GREY }, { color: GREY.toLowerCase() }]),
    ).toEqual([{ color: WHITE }, { color: WHITE, tray_info_idx: 'GFA01' }, { color: GREY }]);
  });
});

describe('fitsAccepted', () => {
  it('reads no variant from a blank or generic preset (#4036)', () => {
    expect(['', undefined, 'GFL99', 'GFG96', 'GFZ99'].map(forcedVariant)).toEqual(['', '', '', '', '']);
    expect(forcedVariant(' GFA01 ')).toBe('GFA01');
  });
  it('judges each colour with its own variant', () => {
    const accepted = [{ color: WHITE, tray_info_idx: 'GFA01' }, { color: GREY }];
    expect(fitsAccepted(accepted, WHITE, 'GFA00')).toBe(false);
    expect(fitsAccepted(accepted, WHITE, 'GFA01')).toBe(true);
    expect(fitsAccepted(accepted, WHITE, 'GFL99')).toBe(true);
    expect(fitsAccepted(accepted, GREY, 'GFA00')).toBe(true);
    expect(fitsAccepted(accepted, BLACK, 'GFA01')).toBe(false);
  });
});

it('joinColorNames names each colour once', () => {
  expect(joinColorNames(['White', undefined, 'Grey', 'White'], 'or')).toBe('White or Grey');
});

describe('assignAcceptedTrays', () => {
  const tray = (globalTrayId: number, color: string, trayInfoIdx = '') => ({ globalTrayId, color, trayInfoIdx });
  const slot = (...colors: string[]) => ({ accepted: colors.map((color) => ({ color })) });
  const assign = (reqs: Parameters<typeof assignAcceptedTrays>[0], trays: ReturnType<typeof tray>[]) =>
    reqs.map((_, i) => assignAcceptedTrays(reqs, () => trays).get(i)?.globalTrayId);

  it('does nothing without a choice', () => {
    expect(assign([slot(WHITE), {}], [tray(0, WHITE)])).toEqual([undefined, undefined]);
  });
  it('takes the first colour that has a free tray', () => {
    expect(assign([slot(WHITE, GREY)], [tray(0, GREY), tray(1, WHITE)])).toEqual([1]);
    expect(assign([slot(WHITE, GREY)], [tray(0, BLACK), tray(1, GREY)])).toEqual([1]);
    expect(assign([slot(WHITE, GREY), slot(WHITE, GREY)], [tray(0, GREY), tray(1, WHITE)])).toEqual([1, 0]);
  });
  it('leaves the only fitting tray to the slot without a choice', () => {
    expect(assign([slot(WHITE, GREY), slot(WHITE)], [tray(0, WHITE), tray(1, GREY)])).toEqual([1, 0]);
    expect(assign([slot(WHITE, GREY), slot(WHITE)], [tray(0, WHITE)])).toEqual([undefined, 0]);
  });
  it('serves a slot naming a variant before one open to any, as the scheduler does', () => {
    const basic = { accepted: [{ color: WHITE, tray_info_idx: 'GFA00' }] };
    expect(assign([slot(WHITE), basic, slot(BLACK, GREY)], [tray(0, WHITE, 'GFA00')])).toEqual([undefined, 0, undefined]);
  });
  it('moves a slot with a choice to serve another one', () => {
    // Slot 1 takes white, slot 2 grey; slot 3 accepts those two only, so slot 1 moves on to black.
    const reqs = [slot(WHITE, BLACK), slot(GREY, WHITE), slot(WHITE, GREY)];
    expect(assign(reqs, [tray(0, WHITE), tray(1, GREY), tray(2, BLACK)])).toEqual([2, 1, 0]);
  });
  it('prefers the named variant, then the same hex', () => {
    const matte = { accepted: [{ color: GREY, tray_info_idx: 'GFA01' }, { color: WHITE }] };
    expect(assign([matte], [tray(0, GREY), tray(1, '#8E908A', 'GFA01')])).toEqual([1]);
    expect(assign([slot(GREY, WHITE)], [tray(0, '#8E908A'), tray(1, GREY)])).toEqual([1]);
  });
});
