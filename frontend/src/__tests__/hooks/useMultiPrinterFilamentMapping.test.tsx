/**
 * Regression tests for the cross-printer AMS mapping bug (#2799).
 *
 * A mapping entry is a global tray ID, and those only mean something on the
 * printer they were resolved against. The shared mapping panel only renders for
 * a single selected printer, so its edits belong to that printer alone — but
 * every selected printer used to receive them, and the match badge was computed
 * from them too. Two failures fall out of that: a printer prints from whatever
 * sits in the borrowed tray, and the panel reports a match it is not going to
 * submit.
 *
 * The reproduction is the real incident: the file needs light-blue PETG in slot
 * 1 and dark-blue PETG in slot 3. P2S-4 holds them in trays 2 and 1, P2S-5 in
 * trays 0 and 2, with ASA in tray 1.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import type { FilamentPolicy, PrinterStatus } from '../../api/client';

const statusByPrinter: Record<number, PrinterStatus> = {};
// The printers' external input names (#3874), served for ['externalSlots', id].
const externalSlotsByPrinter: Record<number, Record<number, { name: string | null; link: string | null }>> = {};

vi.mock('@tanstack/react-query', () => ({
  useQueries: ({ queries }: { queries: { queryKey: unknown[] }[] }) => queries.map((q) => ({
    data: q.queryKey[0] === 'externalSlots'
      ? externalSlotsByPrinter[q.queryKey[1] as number]
      : statusByPrinter[q.queryKey[1] as number],
    isLoading: false,
  })),
}));

vi.mock('../../api/client', () => ({ api: { getPrinterStatus: vi.fn() } }));

const { useMultiPrinterFilamentMapping } = await import('../../hooks/useMultiPrinterFilamentMapping');

const status = (trays: { type: string; color: string }[]): PrinterStatus =>
  ({
    ams: [{ id: 0, tray: trays.map((t, id) => ({ id, tray_type: t.type, tray_color: t.color })) }],
  }) as unknown as PrinterStatus;

// Same spools, different slot order.
const P2S_4 = status([
  { type: 'ASA', color: '161616FF' },
  { type: 'PETG', color: '2850E0FF' },
  { type: 'PETG', color: '76D9F4FF' },
]);
const P2S_5 = status([
  { type: 'PETG', color: '76D9F4FF' },
  { type: 'ASA', color: '161616FF' },
  { type: 'PETG', color: '2850E0FF' },
]);

const FILAMENT_REQS = {
  filaments: [
    { slot_id: 1, type: 'PETG', color: '#76D9F4' },
    { slot_id: 3, type: 'PETG', color: '#2850E0' },
  ],
} as never;

const printers = [
  { id: 9, name: 'P2S-4' },
  { id: 10, name: 'P2S-5' },
] as never;

function render(
  selected: number[],
  defaultMappings: Record<number, number>,
  defaultMappingsPrinterId: number | null,
) {
  statusByPrinter[9] = P2S_4;
  statusByPrinter[10] = P2S_5;
  return renderHook(() =>
    useMultiPrinterFilamentMapping(
      selected,
      printers,
      FILAMENT_REQS,
      defaultMappings,
      {},
      vi.fn(),
      false,
      undefined,
      defaultMappingsPrinterId,
    ),
  );
}

describe('useMultiPrinterFilamentMapping — per-printer mapping (#2799)', () => {
  afterEach(() => {
    statusByPrinter[9] = P2S_4;
    statusByPrinter[10] = P2S_5;
  });

  it('maps each printer against its own trays when nothing was overridden', () => {
    const { result } = render([9, 10], {}, null);

    expect(result.current.getFinalMapping(9)).toEqual([2, -1, 1]);
    expect(result.current.getFinalMapping(10)).toEqual([0, -1, 2]);
  });

  it('does not lend one printer\'s shared mapping to another', () => {
    // Authored while only P2S-4 was selected: slot 1 -> tray 2, slot 3 -> tray 1.
    const shared = { 1: 2, 3: 1 };
    const { result } = render([9, 10], shared, 9);

    // Correct on the printer it was authored against...
    expect(result.current.getFinalMapping(9)).toEqual([2, -1, 1]);
    // ...and NOT applied to the other, where tray 1 is ASA.
    expect(result.current.getFinalMapping(10)).toEqual([0, -1, 2]);
  });

  it('keeps the shared mapping on the printer it was authored against', () => {
    // A deliberate choice that auto-matching would not make on its own:
    // slot 3 pinned to tray 0 (ASA) on P2S-4.
    const { result } = render([9, 10], { 3: 0 }, 9);

    expect(result.current.getFinalMapping(9)?.[2]).toBe(0);
    // The other printer is unaffected and still matches on type+colour.
    expect(result.current.getFinalMapping(10)).toEqual([0, -1, 2]);
  });

  it('reports a match badge derived from the mapping it will actually submit', () => {
    // Before the fix the badge for P2S-5 was computed from P2S-4's tray IDs and
    // claimed a full match while a different mapping went out.
    const { result } = render([9, 10], { 1: 2, 3: 1 }, 9);

    const p2s5 = result.current.printerResults.find((r) => r.printerId === 10)!;
    expect(p2s5.matchStatus).toBe('full');
    expect(p2s5.exactMatches).toBe(2);
    // The badge's own input agrees with the submitted mapping.
    expect(result.current.getFinalMapping(10)).toEqual([0, -1, 2]);
  });

  it('does not hand shared mappings to anyone when their owner is unknown', () => {
    // Editing a model-based queue item seeds the shared mappings from its
    // stored ams_mapping while its printer_id is null, so there is no owner.
    // "Unknown" must not read as "every printer".
    const { result } = render([9, 10], { 1: 2, 3: 1 }, null);

    expect(result.current.getFinalMapping(9)).toEqual([2, -1, 1]);
    expect(result.current.getFinalMapping(10)).toEqual([0, -1, 2]);
  });

  it('flags a printer that cannot satisfy a slot', () => {
    // Restored in afterEach — the next test to be added here would otherwise
    // inherit this two-tray P2S-5 and fail for a reason that is not its own.
    statusByPrinter[10] = status([
      { type: 'PETG', color: '76D9F4FF' },
      { type: 'ASA', color: '161616FF' },
    ]);
    const { result } = renderHook(() =>
      useMultiPrinterFilamentMapping([10], printers, FILAMENT_REQS, {}, {}, vi.fn(), false, undefined, null),
    );

    const p2s5 = result.current.printerResults[0];
    expect(p2s5.missingTypes).toBe(1);
    expect(p2s5.matchStatus).toBe('missing');
    expect(result.current.allPrintersReady).toBe(false);
    expect(result.current.getFinalMapping(10)?.[2]).toBe(-1);
  });
});

// #3522: every selected printer is mapped for the signed-in user, so none of
// them may be handed a tray holding a filament the user's groups block.
describe('useMultiPrinterFilamentMapping — filament rules (#3522)', () => {
  const blockMatte: FilamentPolicy[] = [
    { group: 'friends', mode: 'block', rules: [{ match: 'filament_id', value: 'GFG03' }] },
  ];
  // Light blue twice: the blocked spool first, where the match would land.
  const withBlockedFirst = {
    ams: [{
      id: 0,
      tray: [
        { id: 0, tray_type: 'PETG', tray_color: '76D9F4FF', tray_info_idx: 'GFG03' },
        { id: 1, tray_type: 'PETG', tray_color: '76D9F4FF', tray_info_idx: 'GFG99' },
        { id: 2, tray_type: 'PETG', tray_color: '2850E0FF', tray_info_idx: 'GFG99' },
      ],
    }],
  } as unknown as PrinterStatus;

  const renderFor = (policies: FilamentPolicy[] | null, setConfigs = vi.fn()) => {
    statusByPrinter[11] = withBlockedFirst;
    return renderHook(() =>
      useMultiPrinterFilamentMapping(
        [11], [{ id: 11, name: 'P2S-6' }] as never, FILAMENT_REQS, {}, {}, setConfigs, false, undefined, null, policies,
      ),
    );
  };

  afterEach(() => {
    delete statusByPrinter[11];
  });

  it('flags the blocked tray and maps around it', () => {
    const p2s6 = renderFor(blockMatte).result.current.printerResults[0];
    expect(p2s6.loadedFilaments.map((f) => !!f.blocked)).toEqual([true, false, false]);
    expect(p2s6.autoMapping).toEqual([1, -1, 2]);
    expect(p2s6.finalMapping).toEqual([1, -1, 2]);
    expect(p2s6.matchStatus).toBe('full');
  });

  it('auto-configures around the blocked tray', () => {
    const setConfigs = vi.fn();
    const { result } = renderFor(blockMatte, setConfigs);

    act(() => result.current.autoConfigurePrinter(11));
    const update = setConfigs.mock.calls[0][0] as (prev: object) => Record<number, { manualMappings: object }>;
    expect(update({})[11].manualMappings).toEqual({ 1: 1, 3: 2 });
  });

  it('maps onto the first spool when the user is unrestricted', () => {
    expect(renderFor(null).result.current.printerResults[0].finalMapping).toEqual([0, -1, 2]);
  });
});

describe('useMultiPrinterFilamentMapping — external input names (#3874)', () => {
  const withExternals = {
    ams: [],
    vt_tray: [
      { id: 254, tray_type: 'PETG', tray_color: '76D9F4FF' },
      { id: 255, tray_type: 'PETG', tray_color: '2850E0FF' },
    ],
  } as unknown as PrinterStatus;

  afterEach(() => {
    delete externalSlotsByPrinter[9];
    statusByPrinter[9] = P2S_4;
  });

  it('labels each printer\'s external inputs by its own names, the default labels otherwise', () => {
    statusByPrinter[9] = withExternals;
    statusByPrinter[10] = withExternals;
    externalSlotsByPrinter[9] = { 255: { name: 'ASR 5th Wheel', link: null } };
    const { result } = renderHook(() =>
      useMultiPrinterFilamentMapping([9, 10], printers, FILAMENT_REQS, {}, {}, vi.fn(), false, undefined, null),
    );

    const labels = (id: number) => result.current.printerResults.find((r) => r.printerId === id)?.loadedFilaments.map((f) => f.label);
    expect(labels(9)).toEqual(['Ext-L', 'ASR 5th Wheel']);
    expect(labels(10)).toEqual(['Ext-L', 'Ext-R']);
    // The names are passed on for the dialog's other labels (the short-filament warning).
    expect(result.current.printerResults[0].externalSlots).toEqual({ 255: { name: 'ASR 5th Wheel', link: null } });
    // Display only: the mapping itself is the same as without names.
    externalSlotsByPrinter[9] = {};
    const { result: unnamed } = renderHook(() =>
      useMultiPrinterFilamentMapping([9, 10], printers, FILAMENT_REQS, {}, {}, vi.fn(), false, undefined, null),
    );
    expect(result.current.getFinalMapping(9)).toEqual(unnamed.current.getFinalMapping(9));
  });
});

// #3883: an H3C slot feeds its own rack hotend; the per-printer mapping keeps
// to the hotend the file was sliced for, as the print dialog and scheduler do.
describe('useMultiPrinterFilamentMapping — H3C rack hotends (#3883)', () => {
  const hotend = (id: number, diameter: string, type: string, addrId: number | null = null) => ({
    id, nozzle_diameter: diameter, nozzle_type: type, addr_id: addrId,
  });
  const h3c = {
    ams: [{
      id: 32,
      ams_type: 6,
      tray: [
        { id: 0, tray_type: 'PETG', tray_color: '61C680FF', tray_info_idx: 'Pb452a8e' },
        { id: 3, tray_type: 'PETG', tray_color: '06402BFF', tray_info_idx: 'Pb452a8e' },
      ],
    }],
    nozzle_rack: [hotend(0, '0.4', 'HS01', 0), hotend(19, '0.6', 'HH01')],
  } as unknown as PrinterStatus;
  const reqs = {
    filaments: [{
      slot_id: 1, type: 'PETG', color: '#61C680', nozzle_diameter: '0.60', volume_type: 'High Flow',
    }],
  } as never;

  afterEach(() => {
    delete statusByPrinter[12];
  });

  it('maps to the slot on the sliced hotend, not the colour on another', () => {
    statusByPrinter[12] = h3c;
    const { result } = renderHook(() =>
      useMultiPrinterFilamentMapping([12], [{ id: 12, name: 'H3C' }] as never, reqs, {}, {}, vi.fn(), false),
    );

    expect(result.current.getFinalMapping(12)).toEqual([31]);
    expect(result.current.printerResults[0].matchStatus).toBe('partial');
  });

  it('does not filter while the hotends are not reported', () => {
    statusByPrinter[12] = { ...h3c, nozzle_rack: [] } as PrinterStatus;
    const { result } = renderHook(() =>
      useMultiPrinterFilamentMapping([12], [{ id: 12, name: 'H3C' }] as never, reqs, {}, {}, vi.fn(), false),
    );

    expect(result.current.getFinalMapping(12)).toEqual([28]);
  });
});

describe('useMultiPrinterFilamentMapping — approved colours (#3721)', () => {
  const tray = (id: number, color: string) => ({ id, tray_type: 'PLA', tray_color: `${color}FF`, tray_info_idx: '' });
  const load = (...colors: string[]) => {
    statusByPrinter[13] = { ams: [{ id: 0, tray: colors.map((c, id) => tray(id, c)) }] } as unknown as PrinterStatus;
  };
  const slot = (slot_id: number, ...colors: string[]) => ({
    slot_id, type: 'PLA', color: colors[0], accepted: colors.map((color) => ({ color })),
  });
  const map = (filaments: unknown[], configs = {}) =>
    renderHook(() =>
      useMultiPrinterFilamentMapping([13], [{ id: 13, name: 'P1' }] as never, { filaments } as never, {}, configs, vi.fn(), false),
    ).result.current;

  afterEach(() => {
    delete statusByPrinter[13];
  });

  it('takes the second colour when only that one is loaded', () => {
    load('000000', '8E9089');
    const result = map([slot(1, '#FFFFFF', '#8E9089')]);
    expect(result.getFinalMapping(13)).toEqual([1]);
    expect(result.printerResults[0].matchStatus).toBe('full');
  });

  it('takes no tray of another colour, and still knows the type is there', () => {
    load('F0F0F0', '000000');
    const result = map([slot(1, '#FFFFFF', '#8E9089')]);
    expect(result.getFinalMapping(13)).toEqual([-1]);
    expect(result.printerResults[0].matchStatus).toBe('partial');
  });

  it('counts the type as missing when it is only on the other nozzle', () => {
    const status = (extra = {}) =>
      ({ ams: [{ id: 0, tray: [tray(0, 'FFFFFF')] }], ams_extruder_map: { '0': 1 }, ...extra }) as unknown as PrinterStatus;
    const verdict = () => map([{ ...slot(1, '#0000FF', '#8E9089'), nozzle_id: 0 }]).printerResults[0].matchStatus;
    statusByPrinter[13] = status();
    expect(verdict()).toBe('missing');
    // A switch reaches both nozzles: only the colour is missing.
    statusByPrinter[13] = status({ fila_switch: { installed: true } });
    expect(verdict()).toBe('partial');
  });

  it('serves the slot without a choice', () => {
    load('FFFFFF', '8E9089');
    expect(map([slot(1, '#FFFFFF', '#8E9089'), slot(2, '#FFFFFF')]).getFinalMapping(13)).toEqual([1, 0]);
  });

  it('judges a picked tray by the approved colours', () => {
    load('8E9089', 'F0F0F0');
    const pick = (trayId: number) =>
      map([slot(1, '#FFFFFF', '#8E9089')], { 13: { useDefault: false, manualMappings: { 1: trayId }, autoConfigured: false } })
        .printerResults[0].matchStatus;
    expect(pick(0)).toBe('full');
    expect(pick(1)).toBe('partial');
  });
});

describe('useMultiPrinterFilamentMapping: external spool only (#4128)', () => {
  it.each([[false, 0], [true, 254]])('with the flag %s it maps to tray %i', (externalOnly, tray) => {
    const petg = { tray_type: 'PETG', tray_color: '76D9F4FF' };
    statusByPrinter[9] = {
      ams: [{ id: 0, tray: [{ id: 0, ...petg }] }],
      vt_tray: [{ id: 254, ...petg }],
    } as unknown as PrinterStatus;
    const reqs = { filaments: [{ slot_id: 1, type: 'PETG', color: '#76D9F4' }] } as never;
    const { result } = renderHook(() =>
      useMultiPrinterFilamentMapping(
        [9], printers, reqs, {}, {}, vi.fn(), false, undefined, null, undefined, externalOnly,
      ),
    );
    expect(result.current.getFinalMapping(9)).toEqual([tray]);
    statusByPrinter[9] = P2S_4;
  });
});
