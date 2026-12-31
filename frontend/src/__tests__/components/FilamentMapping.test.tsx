/**
 * Tests for the FilamentMapping component's Filament Track Switch (FTS)
 * handling (#1162).
 *
 * The FTS accessory routes any AMS slot to either extruder dynamically. When
 * present (printer status `fila_switch.installed === true`), the per-extruder
 * dropdown filter must be suppressed — otherwise the print modal's filament
 * dropdown is empty since the printer reports info bits 8-11 = 0xE
 * (uninitialized) for every AMS unit.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, cleanup, fireEvent, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { FilamentMapping } from '../../components/PrintModal/FilamentMapping';
import { setAuthToken } from '../../api/client';
import type { PrinterStatus } from '../../api/client';

/**
 * Open the slot picker and hand back its listbox.
 *
 * The picker replaced a native `<select>` (#3159). A `<select>` keeps every
 * `<option>` mounted whether or not it is open, so these assertions used to
 * read the closed control; a listbox renders its rows only while open. They
 * are about what the user is *offered*, so they open it first — and scope to
 * the listbox, because the chosen slot's label now also appears on the
 * trigger.
 */
async function openSlotPicker(): Promise<HTMLElement> {
  const trigger = await waitFor(() => screen.getAllByRole('combobox')[0]);
  fireEvent.click(trigger);
  return await waitFor(() => screen.getByRole('listbox'));
}

const mockFilamentReqs = {
  filaments: [
    // Required filament asks for the LEFT extruder (nozzle_id=1).
    // Without FTS the dropdown filter would only allow slots with extruderId=1.
    { slot_id: 1, type: 'PETG', color: '#00FF00', used_grams: 25, used_meters: 8.5, nozzle_id: 1 },
  ],
};

function createStatus(overrides: Partial<PrinterStatus>): PrinterStatus {
  return {
    id: 1,
    name: 'X2D',
    connected: true,
    state: 'IDLE',
    ams: [
      {
        id: 0,
        // Realistic FTS-installed bundle: AMS reports extruder bits 8-11 = 0xE,
        // so ams_extruder_map ends up empty.
        tray: [
          { id: 0, tray_type: 'PLA', tray_color: 'FF0000', tray_info_idx: 'GFA00', tray_sub_brands: 'Bambu PLA' },
          { id: 1, tray_type: 'PETG', tray_color: '00FF00', tray_info_idx: 'GFG00', tray_sub_brands: 'Bambu PETG' },
        ],
      },
    ],
    vt_tray: [],
    ams_extruder_map: {},
    ...overrides,
  } as PrinterStatus;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('FilamentMapping — FTS routing', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
    );
  });

  it('shows all loaded slots in the dropdown when FTS is installed', async () => {
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: {
                installed: true,
                in_slots: [-1, 1],
                out_extruders: [0, 1],
                stat: 0,
                info: 2,
              },
              ams_switch_inlet: { '0': 'A' },
            }),
          ),
      ),
    );

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={mockFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    // Both PLA and PETG slots must be offered despite ams_extruder_map being
    // empty and the requirement asking for nozzle 1. Without the FTS guard the
    // picker would offer only the "-- Select slot --" placeholder.
    const listbox = await openSlotPicker();
    expect(within(listbox).getByText(/Bambu PLA/)).toBeInTheDocument();
    expect(within(listbox).getByText(/Bambu PETG/)).toBeInTheDocument();

    // Each slot is badged for the switch INLET its AMS is plumbed into, using
    // the same L-for-In-A lettering as the printer card. Both slots are in
    // AMS 0, which is on In-A.
    expect(within(listbox).getByText(/Bambu PETG/).textContent).toMatch(/\[L\]/);
    expect(within(listbox).getByText(/Bambu PLA/).textContent).toMatch(/\[L\]/);
  });

  it('does not badge slots whose AMS has no inlet binding yet', async () => {
    // A switch that has been fitted but not set up on the printer's Manual AMS
    // Setup screen reports no binding. Better a missing badge than a made-up one.
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: { installed: true, in_slots: [-1, 1], out_extruders: [0, 1], stat: 0, info: 2 },
              ams_switch_inlet: {},
            }),
          ),
      ),
    );

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={mockFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    const listbox = await openSlotPicker();
    expect(within(listbox).getByText(/Bambu PETG/).textContent).not.toMatch(/\[[LR]\]/);
  });

  it('renders the per-slot force-color-match checkbox in printer mode (#1717)', async () => {
    // Specific-printer assignment used to render FilamentMapping with no
    // force-color-match UI even though the dispatcher honours the flag. Pin
    // that the checkbox is now mounted and bubbles toggle events up.
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: null,
              ams_extruder_map: { '0': 1 },  // AMS 0 → left nozzle, matching the requirement
            }),
          ),
      ),
    );

    const onForceColorMatchChange = vi.fn();
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={mockFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
        forceColorMatch={{}}
        onForceColorMatchChange={onForceColorMatchChange}
      />,
    );

    const checkbox = await waitFor(() => {
      const cb = screen.getByLabelText(/Force color match/i) as HTMLInputElement;
      expect(cb).toBeInTheDocument();
      return cb;
    });
    expect(checkbox.checked).toBe(false);

    fireEvent.click(checkbox);
    expect(onForceColorMatchChange).toHaveBeenCalledTimes(1);
    expect(onForceColorMatchChange).toHaveBeenCalledWith(1, true);
  });

  it('omits the force-color-match checkbox when no handler is provided', async () => {
    // The checkbox is only meaningful when the caller is wired to persist the
    // toggle; absent a handler we must not render dead UI.
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: null,
              ams_extruder_map: { '0': 1 },
            }),
          ),
      ),
    );

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={mockFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    // Wait for the panel to finish mounting (Re-read button only renders once
    // printer status has loaded and the expanded view is open) before asserting
    // the checkbox is absent — otherwise the queryByLabelText would pass
    // trivially during the loading window.
    await waitFor(() => {
      expect(screen.getByText(/Re-read/i)).toBeInTheDocument();
    });
    expect(screen.queryByLabelText(/Force color match/i)).not.toBeInTheDocument();
  });

  it('offers cross-extruder slots in the dropdown without FTS (#1722)', async () => {
    // Before #1722 the dropdown filtered to only slots whose extruder matched
    // the filament's slicer-assigned nozzle. On a dual-nozzle printer with one
    // AMS per side, that prevented the user from picking a slot on the OTHER
    // extruder even when they'd intentionally loaded the required filament
    // there. The fix: trust the user, show every loaded slot regardless of
    // which extruder it's wired to. The L/R badge on the filament row still
    // tells the user what the slicer planned; the printer firmware accepts
    // or rejects the cross-extruder ams_mapping at start-print.
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: null,
              ams_extruder_map: { '0': 0 },  // AMS 0 → right nozzle (extruder 0)
            }),
          ),
      ),
    );

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={mockFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    // Required nozzle is 1 (LEFT) and AMS 0 is wired to extruder 0 (RIGHT).
    // Both slots must STILL be offered so the user can pick them — explicitly
    // the cross-extruder scenario the #1722 fix unblocks.
    const listbox = await openSlotPicker();
    expect(within(listbox).getByText(/Bambu PLA/)).toBeInTheDocument();
    expect(within(listbox).getByText(/Bambu PETG/)).toBeInTheDocument();
  });

  it('renders sub-brand + material-disambiguated colour on the required side (#1718)', async () => {
    // Same fix as FilamentOverride: required-side label was rendering the
    // raw 3MF type ("PLA") and the generic getColorName bucket ("Black").
    // After the shared useFilamentLabels hook it must now resolve
    // tray_info_idx → "Bambu PLA Matte" and the material-disambiguated
    // colour catalogue → "Charcoal" — the Specific-Printer panel matched
    // the Any-Model panel that was already correct.
    server.use(
      http.get(
        '/api/v1/printers/:id/status',
        () =>
          HttpResponse.json(
            createStatus({
              fila_switch: null,
              ams_extruder_map: { '0': 1 },
            }),
          ),
      ),
      http.get('/api/v1/cloud/builtin-filaments', () =>
        HttpResponse.json([{ filament_id: 'GFA01', name: 'Bambu PLA Matte' }]),
      ),
      http.get('/api/v1/cloud/filament-id-map', () => HttpResponse.json({})),
      http.get('/api/v1/inventory/colors/by-material', ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get('hex') === '#000000' && url.searchParams.get('material') === 'PLA Matte') {
          return HttpResponse.json({ color_name: 'Charcoal' });
        }
        return HttpResponse.json({ color_name: null });
      }),
    );

    const charcoalReqs = {
      filaments: [
        { slot_id: 1, type: 'PLA', color: '#000000', used_grams: 25, used_meters: 8.5, nozzle_id: 1, tray_info_idx: 'GFA01' },
      ],
    };

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={charcoalReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    // Required-side type text picks up the resolved sub-brand.
    await waitFor(() => {
      expect(screen.getByText(/Bambu PLA Matte/)).toBeInTheDocument();
    });
    // The swatch tooltip carries the disambiguated "Charcoal" instead of
    // the generic "Black" bucket; check the title attr on the colour
    // circle's parent span.
    await waitFor(() => {
      const swatch = screen.getByTitle(/Required: Bambu PLA Matte - Charcoal/);
      expect(swatch).toBeInTheDocument();
    });
  });

  it('pins the gram usage so a long name cannot clip it (#2669)', async () => {
    // Long resolved name + gram usage. The name must be the truncating
    // element; the "(25g)" must sit in its own non-truncating, shrink-0 span
    // so it stays visible on narrow/mobile widths.
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(createStatus({}))),
      http.get('/api/v1/cloud/builtin-filaments', () =>
        HttpResponse.json([{ filament_id: 'GFA01', name: 'Polymaker PLA Matte' }]),
      ),
      http.get('/api/v1/cloud/filament-id-map', () => HttpResponse.json({})),
      http.get('/api/v1/inventory/colors/by-material', () => HttpResponse.json({ color_name: null })),
    );

    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={{
          filaments: [
            { slot_id: 1, type: 'PLA', color: '#000000', used_grams: 25, used_meters: 8.5, nozzle_id: 1, tray_info_idx: 'GFA01' },
          ],
        }}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

    const grams = await screen.findByText('(25g)');
    // The gram usage never truncates and never shrinks away.
    expect(grams.className).toContain('shrink-0');
    expect(grams.className).not.toContain('truncate');

    // The name is the element that truncates instead.
    const name = await screen.findByText('Polymaker PLA Matte');
    expect(name.className).toContain('truncate');
    // Name and grams are separate siblings, so the name shrinking can't take
    // the grams with it.
    expect(name).not.toBe(grams);
    expect(grams.parentElement).toBe(name.parentElement);
  });
});

describe('FilamentMapping — nozzle badge on the slots (#4119)', () => {
  // AMS 0 feeds the left nozzle, AMS 1 the right one.
  const twoAms = [
    { id: 0, tray: [{ id: 0, tray_type: 'PETG', tray_color: '00FF00', tray_info_idx: 'GFG00', tray_sub_brands: 'Left PETG' }] },
    { id: 1, tray: [{ id: 0, tray_type: 'PLA', tray_color: 'FF0000', tray_info_idx: 'GFA00', tray_sub_brands: 'Right PLA' }] },
  ];
  const h2d = {
    ams: twoAms,
    ams_extruder_map: { '0': 1, '1': 0 },
    temperatures: { nozzle: 25, nozzle_2: 25 },
  } as unknown as Partial<PrinterStatus>;

  function mount(overrides: Partial<PrinterStatus>, filamentReqs: typeof mockFilamentReqs = mockFilamentReqs) {
    server.use(
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(createStatus(overrides))),
    );
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={filamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );
  }

  const row = (listbox: HTMLElement, name: RegExp) => within(listbox).getByRole('option', { name });

  it('shows the nozzle in front of each slot and on the chosen one', async () => {
    mount(h2d);
    const listbox = await openSlotPicker();

    expect(within(row(listbox, /Left PETG/)).getByTitle('Left nozzle')).toHaveTextContent('L');
    expect(within(row(listbox, /Right PLA/)).getByTitle('Right nozzle')).toHaveTextContent('R');

    const trigger = screen.getByRole('combobox');
    expect(trigger).toHaveTextContent(/Left PETG/);
    expect(within(trigger).getByTitle('Left nozzle')).toHaveTextContent('L');
  });

  it('shows it for a printer that names a second nozzle but no temperature for it yet', async () => {
    mount({
      ...h2d,
      temperatures: { nozzle: 25 },
      nozzles: [
        { nozzle_type: 'hardened_steel', nozzle_diameter: '0.4' },
        { nozzle_type: 'hardened_steel', nozzle_diameter: '0.4' },
      ],
    } as unknown as Partial<PrinterStatus>);
    const listbox = await openSlotPicker();
    expect(within(row(listbox, /Left PETG/)).getByTitle('Left nozzle')).toHaveTextContent('L');
    expect(within(row(listbox, /Right PLA/)).getByTitle('Right nozzle')).toHaveTextContent('R');
  });

  it('leaves the "Select slot" row without a badge', async () => {
    mount(h2d);
    const listbox = await openSlotPicker();
    expect(within(row(listbox, /Select slot/)).queryByTitle(/nozzle/)).toBeNull();
  });

  it('keeps to the inlet letter when a Filament Track Switch is installed', async () => {
    mount({
      ...h2d,
      fila_switch: { installed: true, in_slots: [-1, 1], out_extruders: [0, 1], stat: 0, info: 2 },
      ams_switch_inlet: { '0': 'A', '1': 'B' },
    });
    const listbox = await openSlotPicker();

    expect(row(listbox, /Left PETG/)).toHaveTextContent(/\[L\]/);
    expect(row(listbox, /Right PLA/)).toHaveTextContent(/\[R\]/);
    expect(within(listbox).queryByTitle(/nozzle/)).toBeNull();
    expect(within(screen.getByRole('combobox')).queryByTitle(/nozzle/)).toBeNull();
  });

  it('shows no badge on a single-nozzle printer that reports an extruder for its AMS', async () => {
    mount(
      { ams: twoAms, ams_extruder_map: { '0': 0, '1': 0 }, temperatures: { nozzle: 25 } } as unknown as Partial<PrinterStatus>,
      { filaments: [{ slot_id: 1, type: 'PETG', color: '#00FF00', used_grams: 25, used_meters: 8.5 }] } as typeof mockFilamentReqs,
    );
    const listbox = await openSlotPicker();
    expect(row(listbox, /Left PETG/)).toBeInTheDocument();
    expect(screen.queryByTitle(/nozzle/)).toBeNull();
  });

  it('shows no badge on an external spool', async () => {
    mount({
      ...h2d,
      vt_tray: [
        { id: 254, tray_type: 'TPU', tray_color: '0000FF', tray_info_idx: '', tray_sub_brands: 'Outside TPU' },
        { id: 255, tray_type: '', tray_color: '', tray_info_idx: '', tray_sub_brands: '' },
      ],
    } as unknown as Partial<PrinterStatus>);
    const listbox = await openSlotPicker();

    expect(row(listbox, /Outside TPU/)).toHaveTextContent(/Ext-L/);
    expect(within(row(listbox, /Outside TPU/)).queryByTitle(/nozzle/)).toBeNull();
    expect(within(row(listbox, /Left PETG/)).getByTitle('Left nozzle')).toBeInTheDocument();
  });
});

describe('FilamentMapping — FTS same-inlet advisory', () => {
  // Bambu's own guidance: a change between two filaments on the SAME switch
  // inlet has to retract the outgoing one all the way back to its AMS before
  // the incoming one can be fed up the shared tube. A change across the two
  // inlets only retracts as far as the switch. When every filament a job needs
  // sits behind one inlet, every change in that job takes the slow path — the
  // one arrangement worth telling the operator about, since moving a single
  // spool fixes it.
  const twoFilamentReqs = {
    filaments: [
      { slot_id: 1, type: 'PLA', color: '#FF0000', used_grams: 20, used_meters: 7, nozzle_id: 0 },
      { slot_id: 2, type: 'PETG', color: '#00FF00', used_grams: 25, used_meters: 8.5, nozzle_id: 1 },
    ],
  };

  // Two AMS units, one filament matching in each, so the pick is unambiguous.
  const twoAmsStatus = (amsSwitchInlet: Record<string, 'A' | 'B'>): Partial<PrinterStatus> => ({
    ams: [
      { id: 0, tray: [{ id: 0, tray_type: 'PLA', tray_color: 'FF0000', tray_info_idx: 'GFA00', tray_sub_brands: 'Bambu PLA' }] },
      { id: 1, tray: [{ id: 0, tray_type: 'PETG', tray_color: '00FF00', tray_info_idx: 'GFG00', tray_sub_brands: 'Bambu PETG' }] },
    ],
    fila_switch: { installed: true, in_slots: [-1, -1], out_extruders: [1, 0], stat: 0, info: 0 },
    ams_switch_inlet: amsSwitchInlet,
  } as Partial<PrinterStatus>);

  const renderWith = (amsSwitchInlet: Record<string, 'A' | 'B'>) => {
    server.use(
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(createStatus(twoAmsStatus(amsSwitchInlet)))),
    );
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={twoFilamentReqs}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );
  };

  it('warns when every filament for the print is behind one inlet', async () => {
    renderWith({ '0': 'A', '1': 'A' });
    // Names the inlet, so the operator knows which spool to move.
    expect(await screen.findByText(/on Filament Track Switch IN-A\./)).toBeInTheDocument();
    expect(screen.getByText(/same inlet is slower/i)).toBeInTheDocument();
  });

  it('stays quiet when the filaments are split across both inlets', async () => {
    renderWith({ '0': 'A', '1': 'B' });
    await waitFor(() => {
      expect(screen.getAllByText(/Bambu PETG/).length).toBeGreaterThan(0);
    });
    expect(screen.queryByText(/same inlet is slower/i)).not.toBeInTheDocument();
  });

  it('stays quiet when the bindings are not known', async () => {
    // No advisory can be justified without knowing where the spools actually are.
    renderWith({});
    await waitFor(() => {
      expect(screen.getAllByText(/Bambu PETG/).length).toBeGreaterThan(0);
    });
    expect(screen.queryByText(/same inlet is slower/i)).not.toBeInTheDocument();
  });
});

describe('FilamentMapping — filament rules of the user\'s group (#3522)', () => {
  // Slot 0 and slot 1 hold the same white PETG; only the slicer preset id
  // tells them apart, and the group blocks GFG03.
  const status = createStatus({
    ams: [
      {
        id: 0,
        tray: [
          { id: 0, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG03', tray_sub_brands: 'PETG Matte' },
          { id: 1, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG99', tray_sub_brands: 'PETG Other' },
        ],
      },
    ],
  } as Partial<PrinterStatus>);
  const blockedSlotText = "Your group can't use PETG (GFG03)";

  beforeEach(() => {
    setAuthToken('test-token', 'session');
    server.use(
      http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({
          id: 2,
          username: 'student',
          is_admin: false,
          permissions: [],
          filament_policies: [
            { group: 'Students', mode: 'block', rules: [{ match: 'filament_id', value: 'GFG03' }] },
          ],
        }),
      ),
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)),
    );
  });

  afterEach(() => {
    setAuthToken(null);
  });

  const renderMapping = (
    filaments: Array<{ slot_id: number; type: string; color: string; used_grams: number; used_meters: number; tray_info_idx?: string }>,
    props: Partial<React.ComponentProps<typeof FilamentMapping>> = {},
  ) =>
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={{ filaments }}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
        {...props}
      />,
    );

  it('auto-maps to the allowed slot and greys out the blocked one', async () => {
    renderMapping([{ slot_id: 1, type: 'PETG', color: '#FFFFFF', used_grams: 10, used_meters: 3 }]);

    // The policies arrive with /auth/me, after the first render; once they
    // have, the auto-match moves off the blocked slot.
    const trigger = await screen.findByRole('combobox');
    await waitFor(() => expect(trigger).toHaveTextContent(/PETG Other/));

    fireEvent.click(trigger);
    const listbox = await screen.findByRole('listbox');
    const blocked = within(listbox).getByRole('option', { name: /PETG Matte/ });
    expect(blocked).toHaveAttribute('aria-disabled', 'true');
    expect(blocked).toHaveAttribute('title', blockedSlotText);
    expect(within(listbox).getByRole('option', { name: /PETG Other/ })).not.toHaveAttribute('aria-disabled');
  });

  it('warns, even collapsed, when the file itself needs a blocked filament', async () => {
    renderMapping(
      [{ slot_id: 1, type: 'PETG', color: '#FFFFFF', used_grams: 10, used_meters: 3, tray_info_idx: 'GFG03' }],
      // The dialog judges the file and hands the panel the list.
      { defaultExpanded: false, blockedFilaments: ['PETG (GFG03)'] },
    );

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent("This file uses a filament your group can't print with: PETG (GFG03)");
    // The header must not read "Ready" while Print is disabled for this.
    expect(screen.getByText('(Blocked)')).toBeInTheDocument();
    expect(screen.queryByText('(Ready)')).not.toBeInTheDocument();
  });

  it('flags a blocked tray that is still the chosen one', async () => {
    // A manual pick (an older queue job, the archive's saved mapping) can name
    // a blocked tray. The server re-picks it, but the row must say so.
    renderMapping([{ slot_id: 1, type: 'PETG', color: '#FFFFFF', used_grams: 10, used_meters: 3 }], {
      manualMappings: { 1: 0 },
    });

    const warning = await screen.findByRole('img', { name: blockedSlotText });
    expect(warning).toHaveAttribute('title', blockedSlotText);
  });
});

// #3883: on an H3C a slot feeds its own rack hotend. A filament loaded only on
// slots of other hotends, or a manual pick of one, says so rather than
// "type not found" or a green check.
describe('FilamentMapping — H3C rack hotends (#3883)', () => {
  const hotend = (id: number, diameter: string, type: string, addrId: number | null = null) => ({
    id, nozzle_diameter: diameter, nozzle_type: type, addr_id: addrId, wear: null, stat: null,
    max_temp: 0, serial_number: `SN${id}`, filament_color: '', filament_id: '', filament_type: '',
  });
  const h3c = createStatus({
    name: 'H3C',
    ams: [{
      id: 32,
      ams_type: 6,
      tray: [
        { id: 0, tray_type: 'PETG', tray_color: '61C680FF', tray_info_idx: 'Pb452a8e', tray_sub_brands: '' },
        { id: 1, tray_type: 'PLA', tray_color: 'FFFFFFFF', tray_info_idx: 'GFA00', tray_sub_brands: '' },
      ],
    }],
    nozzle_rack: [hotend(0, '0.4', 'HS01', 0), hotend(17, '0.4', 'HS01'), hotend(19, '0.6', 'HH01')],
  } as unknown as Partial<PrinterStatus>);
  const sliced06 = {
    slot_id: 1, type: 'PETG', color: '#61C680', used_grams: 10, used_meters: 3,
    tray_info_idx: 'Pb452a8e', nozzle_diameter: '0.60', volume_type: 'High Flow',
  };

  beforeEach(() => {
    server.use(
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(h3c)),
    );
  });

  const renderMapping = (manualMappings: Record<number, number> = {}, filaments = [sliced06]) =>
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={{ filaments }}
        manualMappings={manualMappings}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={0}
        defaultExpanded
      />,
    );

  it('says the filament is on another hotend, not that the type is missing', async () => {
    renderMapping();

    const warning = await screen.findByTestId('wrong-hotend');
    expect(warning).toHaveAttribute('title', 'No slot on the 0.6 mm High Flow hotend holds this filament');
    expect(screen.getByText('(Wrong hotend)')).toBeInTheDocument();
    expect(screen.queryByText('(Type not found)')).not.toBeInTheDocument();
    expect(screen.getByTestId('wrong-hotend-notice')).toHaveTextContent('Until then the job waits for it.');
  });

  it('flags a manual pick on another hotend instead of showing a match', async () => {
    renderMapping({ 1: 28 });

    const warning = await screen.findByTestId('wrong-hotend');
    expect(warning).toHaveAttribute(
      'title',
      'This slot feeds another hotend; the file was sliced for the 0.6 mm High Flow hotend',
    );
    expect(screen.queryByText('(Ready)')).not.toBeInTheDocument();
    // The job is sent as mapped, so the notice does not say it waits.
    expect(screen.getByTestId('wrong-hotend-notice')).toHaveTextContent(/each slot feeds its own hotend/);
    expect(screen.getByTestId('wrong-hotend-notice')).not.toHaveTextContent(/waits/);
  });

  it('does not say the job waits when a hand pick lifts the start check for the whole job', async () => {
    // Slot 1 is picked by hand on another hotend, which sends skip_filament_check
    // for the job; slot 2 is auto and unmatched, and nothing holds it then.
    renderMapping({ 1: 28 }, [
      sliced06,
      { ...sliced06, slot_id: 2, type: 'PLA', color: '#FFFFFF', tray_info_idx: 'GFA00' },
    ]);

    // Slot 2's PLA is loaded, only on a 0.4 hotend: an auto slot on the wrong hotend.
    await waitFor(() => expect(screen.getAllByTestId('wrong-hotend')).toHaveLength(2));
    expect(screen.getAllByTestId('wrong-hotend')[1]).toHaveAttribute(
      'title',
      'No slot on the 0.6 mm High Flow hotend holds this filament',
    );
    expect(screen.getByTestId('wrong-hotend-notice')).toHaveTextContent(/each slot feeds its own hotend/);
    expect(screen.getByTestId('wrong-hotend-notice')).not.toHaveTextContent(/waits/);
  });

  it('does not say the job waits when a wrong-type hand pick lifts the start check', async () => {
    // Slot 4 of the rack AMS feeds the 0.6 High Flow hotend and holds PLA.
    const withSlot4 = {
      ...h3c,
      ams: [{ ...h3c.ams[0], tray: [...h3c.ams[0].tray, { id: 3, tray_type: 'PLA', tray_color: 'FFFFFFFF', tray_info_idx: 'GFA00', tray_sub_brands: '' }] }],
    };
    server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(withSlot4)));
    // Slot 1 is PETG picked by hand on that PLA slot: the right hotend, another
    // type, so skip_filament_check goes for the job. Slot 2's PETG is only on a
    // 0.4 hotend: an auto slot on the wrong hotend, which nothing holds then.
    renderMapping({ 1: 31 }, [sliced06, { ...sliced06, slot_id: 2 }]);

    await waitFor(() => expect(screen.getByTestId('wrong-hotend')).toHaveAttribute(
      'title',
      'No slot on the 0.6 mm High Flow hotend holds this filament',
    ));
    expect(screen.getByTestId('wrong-hotend-notice')).not.toHaveTextContent(/waits/);
  });

  it('still shows the type problem of a wrong-type pick on another hotend', async () => {
    // Tray 29 (slot 2) holds PLA and feeds the 0.4 hotend 2.
    renderMapping({ 1: 29 });

    const warning = await screen.findByTestId('wrong-hotend');
    expect(warning).toHaveAttribute(
      'title',
      'Filament type not loaded. This slot feeds another hotend; the file was sliced for the 0.6 mm High Flow hotend',
    );
    expect(screen.getByText('(Type not found)')).toBeInTheDocument();
    expect(screen.getByText('Required filament type not found in printer.')).toBeInTheDocument();
    expect(screen.getByTestId('wrong-hotend-notice')).toBeInTheDocument();
  });
});

describe('FilamentMapping — approved colours (#3721)', () => {
  const WHITE = { color: '#FFFFFF' };
  const GREY = { color: '#8E9089', color_name: 'Grey' };

  const renderMapping = (loadedColor: string, extra: Partial<React.ComponentProps<typeof FilamentMapping>> = {}, status = {}) => {
    server.use(
      http.get('/api/v1/printers/:id/spool-assignments', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json(
          createStatus({
            ams: [{ id: 0, tray: [{ id: 0, tray_type: 'PLA', tray_color: loadedColor, tray_info_idx: '' }] }],
            ...status,
          } as unknown as Partial<PrinterStatus>),
        ),
      ),
    );
    const onApproved = vi.fn();
    render(
      <FilamentMapping
        printerId={1}
        blockedFilaments={[]}
        filamentReqs={{
          filaments: [{ slot_id: 1, type: 'PLA', ...WHITE, used_grams: 500, used_meters: 8.5, accepted: [WHITE, GREY] }],
        }}
        manualMappings={{}}
        onManualMappingChange={() => {}}
        currencySymbol="$"
        defaultCostPerKg={20}
        defaultExpanded
        forceColorMatch={{ 1: true }}
        onForceColorMatchChange={() => {}}
        onApprovedColorsChange={onApproved}
        {...extra}
      />,
    );
    return onApproved;
  };

  it('is ready with the second colour loaded', async () => {
    renderMapping('8E9089FF');
    expect(await screen.findByText('(Ready)')).toBeInTheDocument();
    expect(screen.getByRole('combobox')).toHaveTextContent(/A1/);
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
  });

  it('names every approved colour it waits for, and still prices the slot', async () => {
    const onCost = vi.fn();
    renderMapping('000000FF', { onEstimatedCostChange: onCost });
    expect(await screen.findByTestId('forced-stand-in')).toHaveTextContent('Waits until White or Grey is loaded.');
    // No tray of another colour is shown for it, and its type is not missing.
    expect(screen.getByRole('combobox')).toHaveTextContent(/Select slot/i);
    expect(screen.getByText('(Color mismatch)')).toBeInTheDocument();
    expect(onCost).toHaveBeenLastCalledWith(10);
  });

  it('does not wait for a colour that is loaded on the other nozzle', async () => {
    renderMapping('FFFFFFFF', {
      filamentReqs: {
        filaments: [{ slot_id: 1, type: 'PLA', ...WHITE, used_grams: 5, used_meters: 2, nozzle_id: 1, accepted: [WHITE, GREY] }],
      } as never,
    });
    expect(await screen.findByRole('combobox')).toHaveTextContent(/Select slot/i);
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
  });

  it('does not wait for a colour on the other external spool, which no track switch moves (#4128)', async () => {
    const extra = {
      externalSpoolOnly: true,
      filamentReqs: {
        filaments: [{ slot_id: 1, type: 'PLA', ...WHITE, used_grams: 5, used_meters: 2, nozzle_id: 1, accepted: [WHITE, GREY] }],
      } as never,
    };
    renderMapping('000000FF', extra, {
      vt_tray: [
        { id: 254, tray_type: '', tray_color: '' },
        { id: 255, tray_type: 'PLA', tray_color: 'FFFFFFFF', tray_info_idx: '' },
      ],
      fila_switch: { installed: true, in_slots: [-1, 1], out_extruders: [0, 1], stat: 0, info: 2 },
    });
    expect(await screen.findByText('(Type not found)')).toBeInTheDocument();
    expect(screen.getByRole('combobox')).toHaveTextContent(/Select slot/i);
    expect(screen.queryByTestId('forced-stand-in')).not.toBeInTheDocument();
  });

  it('names them too when the kept tray holds another colour now', async () => {
    renderMapping('000000FF', { manualMappings: { 1: 0 }, keptForcedSlots: [1] });
    expect(await screen.findByTestId('forced-stand-in')).toHaveTextContent('Waits for White or Grey; the spool shown');
  });

  it('removes a colour, but offers none to add', async () => {
    const onApproved = renderMapping('8E9089FF');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove Grey' }));
    expect(onApproved).toHaveBeenCalledWith(1, []);
    expect(screen.getAllByRole('combobox')).toHaveLength(1);
  });
});
