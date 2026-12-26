/**
 * The drying popover from the drying plan (#3892).
 *
 * The popover used to seed its temperature and time from the first spool in
 * the dryer only, so PETG next to PLA suggested PETG's 65 °C, above PLA's heat
 * distortion temperature. It now takes them from the backend's drying plan,
 * the one auto-drying uses, shows the dryer's slots with their spools and last
 * drying, and opens the existing assign dialog from a slot. A temperature above
 * what a spool takes is flagged on its row and under the rows. While a cycle
 * runs, the flame button opens a status view with Stop instead of stopping on
 * click; Change opens the settings without stopping (Back or Escape returns to
 * the status), and only "Restart with these settings" stops the running cycle
 * and starts the new one.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import type { DryingPlan, DryingPlanTray } from '../../api/client';

const mockShowToast = vi.fn();
// Permissions the signed-in user lacks; empty means everything is allowed.
const auth = vi.hoisted(() => ({ denied: new Set<string>() }));
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => ({
      user: null,
      authEnabled: false,
      loading: false,
      isAdmin: true,
      login: vi.fn(),
      loginWithToken: vi.fn(),
      logout: vi.fn(),
      refreshAuth: vi.fn(),
      hasPermission: (permission: string) => !auth.denied.has(permission),
      hasAnyPermission: () => true,
      canModify: () => true,
    }),
  };
});
vi.mock('../../contexts/ToastContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/ToastContext')>();
  return { ...actual, useToast: () => ({ showToast: mockShowToast }) };
});

const mockPrinter = {
  id: 1,
  name: 'X1C',
  ip_address: '192.168.1.100',
  serial_number: '01P00A000000001',
  access_code: '12345678',
  model: 'X1C',
  enabled: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  location: 'Workshop',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const tray = (id: number, type: string, subBrands: string, idx: string, color: string) => ({
  id,
  tray_color: color,
  tray_type: type,
  tray_sub_brands: subBrands,
  tray_id_name: null,
  tray_info_idx: idx,
  remain: 80,
  k: 0.02,
  cali_idx: null,
  tag_uid: null,
  tray_uuid: null,
  nozzle_temp_min: 190,
  nozzle_temp_max: 230,
  drying_temp: null,
  drying_time: null,
  state: 3,
});

const emptyTray = (id: number) => ({ ...tray(id, '', '', '', '00000000'), state: 9 });

/** AMS 2 Pro (n3f): PETG first, then PLA. The first-spool seed would say PETG's 65 °C. */
const ams2Pro = {
  id: 0,
  humidity: 30,
  temp: 33,
  is_ams_ht: false,
  serial_number: 'AMS00',
  sw_ver: '03.00.21.29',
  dry_sub_status: 0,
  dry_sf_reason: [],
  module_type: 'n3f',
  dry_time: 0,
  dry_status: 0,
  dry_target_temp: null,
  dry_filament: null,
  tray: [
    tray(0, 'PETG', 'PETG Basic', 'GFG00', '000000FF'),
    tray(1, 'PLA', 'PLA Basic', 'GFA00', '8E9089FF'),
    emptyTray(2),
    emptyTray(3),
  ],
};

const statusWith = (ams: unknown[], extra: Record<string, unknown> = {}) => ({
  connected: true,
  state: 'IDLE',
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: { nozzle: 25, bed: 25, chamber: 25 },
  remaining_time: 0,
  filename: null,
  wifi_signal: -29,
  speed_level: 2,
  supports_drying: true,
  drying_screen_only: false,
  vt_tray: [],
  ams,
  ...extra,
});

const planTray = (slot: number, extra: Partial<DryingPlanTray> = {}): DryingPlanTray => ({
  slot,
  material: null,
  filament_id: null,
  name: null,
  filament: null,
  source: null,
  temp: null,
  hours: null,
  fully_dryable: null,
  heat_distortion_temp: null,
  opted_out: false,
  limiting: false,
  longest: false,
  assigned_not_loaded: false,
  bypass: false,
  ...extra,
});

/** PLA sets the temperature: 55 °C, not the PETG's 65 °C. */
const MIXED_PLAN: DryingPlan = {
  printer_id: 1,
  ams_id: 0,
  dryer: 'n3f',
  printing: false,
  dryer_slots: null,
  temp: 55,
  hours: 8,
  filament: 'PLA',
  inlet_safe_temp: 55,
  pull_out_slots: [],
  limiting_slots: [1],
  longest_slots: [0, 1],
  trays: [
    planTray(0, { material: 'PETG', filament_id: 'GFG00', name: 'Bambu PETG Basic', filament: 'PETG', source: 'studio', temp: 65, hours: 8, fully_dryable: true, heat_distortion_temp: 70, longest: true }),
    planTray(1, { material: 'PLA', filament_id: 'GFA00', name: 'Bambu PLA Basic', filament: 'PLA', source: 'studio', temp: 55, hours: 8, fully_dryable: true, heat_distortion_temp: 57, limiting: true, longest: true }),
    planTray(2),
    planTray(3),
  ],
};

/** H3C AMS 3H: dryer slots 6 and 8 (0-based 5 and 7), PETG and PLA. */
const ams3h = {
  ...ams2Pro,
  id: 32,
  ams_type: 6,
  module_type: 'n10a',
  dryer_slots: [5, 7],
  dryer_humidity: 20,
  dryer_temp: 28,
  tray: Array.from({ length: 9 }, (_, i) =>
    i === 5 ? tray(5, 'PETG', 'PETG Basic', 'GFG00', '000000FF')
      : i === 7 ? tray(7, 'PLA', 'PLA Basic', 'GFA00', '8E9089FF')
        : tray(i, 'PLA', 'PLA Matte', 'GFA01', 'FFFFFFFF'),
  ),
};
const AMS3H_PLAN: DryingPlan = {
  ...MIXED_PLAN, ams_id: 32, dryer: 'n10a', dryer_slots: [5, 7], limiting_slots: [7], longest_slots: [5, 7],
  trays: [{ ...MIXED_PLAN.trays[0], slot: 5 }, { ...MIXED_PLAN.trays[1], slot: 7 }],
};
function useAms3h(unit: typeof ams3h = ams3h) {
  server.use(
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([unit]))),
    http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(AMS3H_PLAN)),
  );
}

async function openPopover(user: ReturnType<typeof userEvent.setup>, title = 'Start Drying') {
  await waitFor(() => expect(screen.getAllByTitle(title).length).toBeGreaterThan(0));
  await user.click(screen.getAllByTitle(title)[0]);
}

const tempInput = () =>
  screen.getAllByRole('spinbutton').find((el) => el.getAttribute('min') === '45') as HTMLInputElement;
const hoursInput = () =>
  screen.getAllByRole('spinbutton').find((el) => el.getAttribute('max') === '24') as HTMLInputElement;

/** A PLA Matte spool assigned to slot 4 of the AMS 2 Pro, whose filament was never fed. */
const NOT_LOADED_ASSIGNMENT = {
  id: 9, spool_id: 19, printer_id: 1, printer_name: 'X1C', ams_id: 0, tray_id: 3,
  fingerprint_color: null, fingerprint_type: null, configured: true, created_at: '2026-01-01T00:00:00Z',
  spool: {
    id: 19, material: 'PLA', subtype: 'Matte', brand: 'Bambu Lab', color_name: 'Red', rgba: 'C12E1FFF',
    label_weight: 1000, weight_used: 0, slicer_filament: 'GFA01', last_dried_at: null,
  },
};
/** The backend's plan with that spool counted: PLA Matte's 45 °C in an AMS 2 Pro sets the dryer. */
const NOT_LOADED_PLAN: DryingPlan = {
  ...MIXED_PLAN,
  temp: 45,
  hours: 12,
  inlet_safe_temp: 45,
  limiting_slots: [3],
  longest_slots: [0, 1, 3],
  trays: [
    ...MIXED_PLAN.trays.slice(0, 3).map((row) => ({ ...row, limiting: false })),
    planTray(3, {
      material: 'PLA', filament_id: 'GFA01', name: 'Bambu PLA Matte', filament: 'PLA', source: 'studio', temp: 45,
      hours: 12, fully_dryable: true, heat_distortion_temp: 45, limiting: true, longest: true, assigned_not_loaded: true,
    }),
  ],
};

describe('PrintersPage - drying popover from the drying plan (#3892)', () => {
  let startCalls: URLSearchParams[];

  beforeEach(() => {
    mockShowToast.mockClear();
    auth.denied.clear();
    startCalls = [];
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([ams2Pro]))),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
      http.get('/api/v1/scheduled-dryings', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(MIXED_PLAN)),
      http.post('/api/v1/printers/:id/drying/start', ({ request }) => {
        startCalls.push(new URL(request.url).searchParams);
        return HttpResponse.json({ status: 'drying_started', ams_id: 0, temp: 55, duration: 8 });
      }),
    );
  });

  it('prefills the temperature, time and filament from the plan, not from the first spool', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    await waitFor(() => expect(tempInput().value).toBe('55'));
    expect(hoursInput().value).toBe('8');

    await user.click(screen.getByTestId('drying-start-confirm'));
    await waitFor(() => expect(startCalls).toHaveLength(1));
    expect(startCalls[0].get('temp')).toBe('55');
    expect(startCalls[0].get('duration')).toBe('8');
    expect(startCalls[0].get('filament')).toBe('PLA');
  });

  it("says what the limit costs, and gives each spool its own temperature", async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    // Only the consequence: the rows already carry each temperature.
    const caption = await screen.findByTestId('drying-plan-limiting');
    expect(caption.textContent).toBe('PETG Basic Black wants 65°C and will only partly dry');
    // Never cut mid-sentence (German runs longer).
    expect(caption.className).not.toMatch(/line-clamp/);
    await waitFor(() => expect(screen.getByTestId('drying-header-settings').textContent).toBe('55°C · 8h'));
    // Each row carries its spool's own temperature, white for the one Start runs.
    const petg = screen.getByTestId('drying-slot-temp-0');
    const pla = screen.getByTestId('drying-slot-temp-1');
    expect(petg.textContent).toBe('65°');
    expect(petg).toHaveClass('text-bambu-gray-light');
    expect(pla.textContent).toBe('55°');
    expect(pla).toHaveClass('text-white');
    // Empty slots have no temperature.
    expect(screen.queryByTestId('drying-slot-temp-2')).not.toBeInTheDocument();
  });

  it('names every spool held back to the same temperature, not just the first', async () => {
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () =>
        HttpResponse.json({
          ...MIXED_PLAN,
          trays: [
            MIXED_PLAN.trays[0],
            MIXED_PLAN.trays[1],
            planTray(2, { material: 'PETG', filament_id: 'GFG02', name: 'Bambu PETG HF', filament: 'PETG', source: 'studio', temp: 65, hours: 8, fully_dryable: true, heat_distortion_temp: 70, longest: true }),
            planTray(3),
          ],
        })),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    expect((await screen.findByTestId('drying-plan-limiting')).textContent).toBe('Slots 1, 3 want 65°C and will only partly dry');
  });

  it('adds the slot that sets the time only when it is another one', async () => {
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () =>
        HttpResponse.json({ ...MIXED_PLAN, hours: 12, longest_slots: [0] })),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    expect((await screen.findByTestId('drying-plan-limiting')).textContent).toBe('PETG Basic Black wants 65°C and will only partly dry · 12h set by slot 1');
  });

  it('says nothing under the rows when the spools agree', async () => {
    const agreed: DryingPlan = {
      ...MIXED_PLAN,
      limiting_slots: [0, 1],
      trays: MIXED_PLAN.trays.map((row) => (row.temp != null ? { ...row, temp: 55, limiting: true } : row)),
    };
    server.use(http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(agreed)));
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    await waitFor(() => expect(screen.getByTestId('drying-header-settings').textContent).toBe('55°C · 8h'));
    expect(screen.queryByTestId('drying-plan-limiting')).not.toBeInTheDocument();
  });

  it("defaults to the inlet-safe temperature, as auto-drying does, and offers Studio's after pulling out", async () => {
    const tpu = {
      ...ams2Pro,
      id: 128,
      is_ams_ht: true,
      module_type: 'n3s',
      tray: [tray(0, 'TPU', 'TPU for AMS', 'GFU02', 'FFFFFFFF')],
    };
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([tpu]))),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () =>
        HttpResponse.json({
          ...MIXED_PLAN,
          ams_id: 128,
          dryer: 'n3s',
          temp: 75,
          hours: 18,
          filament: 'TPU',
          inlet_safe_temp: 65,
          pull_out_slots: [0],
          limiting_slots: [0],
          longest_slots: [0],
          trays: [planTray(0, { material: 'TPU', filament_id: 'GFU02', name: 'Bambu TPU for AMS', filament: 'TPU', source: 'studio', temp: 75, hours: 18, fully_dryable: false, heat_distortion_temp: 65, limiting: true, longest: true })],
        }),
      ),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const pullOut = await screen.findByTestId('drying-plan-pull-out');
    expect(pullOut.textContent).toMatch(/^TPU for AMS.* \(slot 1\) reaches 75°C only with its filament end pulled out of the inlet; loaded, it's held to 65°C\./);
    expect(screen.getByTestId('drying-plan-not-dryable').textContent).toMatch(/can't dry TPU for AMS/);
    // The controls start at the temperature that needs nothing pulled out,
    // and the header says so: what Start runs, not Studio's 75 °C.
    await waitFor(() => expect(tempInput().value).toBe('65'));
    expect(screen.getByTestId('drying-header-settings').textContent).toBe('65°C · 18h');
    // The row's 75° is Studio's, not what Start runs: not emphasised.
    expect(screen.getByTestId('drying-slot-temp-0').textContent).toBe('75°');
    expect(screen.getByTestId('drying-slot-temp-0')).toHaveClass('text-bambu-gray-light');

    await user.click(within(pullOut).getByRole('button', { name: "Use 75°C, I'll pull it out" }));
    expect(tempInput().value).toBe('75');
    expect(screen.getByTestId('drying-header-settings').textContent).toBe('75°C · 18h');
    expect(screen.getByTestId('drying-slot-temp-0')).toHaveClass('text-white');
    await user.click(within(pullOut).getByRole('button', { name: 'Use 65°C, keep it loaded' }));
    expect(tempInput().value).toBe('65');
  });

  it('flags a temperature above what a spool takes, on its row and under the rows, until it comes down', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    await waitFor(() => expect(tempInput().value).toBe('55'));
    expect(screen.queryByTestId('drying-plan-over')).not.toBeInTheDocument();

    // The slider past the PLA's 55 °C: its row turns amber, the PETG's 65 °C is now what runs.
    fireEvent.change(screen.getByRole('slider', { name: 'Temperature' }), { target: { value: '65' } });
    const over = screen.getByTestId('drying-plan-over');
    expect(over.textContent).toBe('65°C is above what slot 2 takes');
    expect(over).toHaveClass('text-amber-300');
    expect(screen.queryByTestId('drying-plan-limiting')).not.toBeInTheDocument();
    expect(screen.getByTestId('drying-slot-temp-1')).toHaveClass('text-amber-300');
    expect(screen.getByTestId('drying-slot-temp-0')).toHaveClass('text-white');

    // The field does the same; back at the plan's 55 °C it is all quiet again.
    await user.clear(tempInput());
    await user.type(tempInput(), '58');
    expect(screen.getByTestId('drying-plan-over').textContent).toBe('58°C is above what slot 2 takes');
    expect(screen.getByTestId('drying-slot-temp-0')).toHaveClass('text-bambu-gray-light');
    await user.clear(tempInput());
    await user.type(tempInput(), '55');
    expect(screen.queryByTestId('drying-plan-over')).not.toBeInTheDocument();
    expect(screen.getByTestId('drying-plan-limiting').textContent).toBe('PETG Basic Black wants 65°C and will only partly dry');
    expect(screen.getByTestId('drying-slot-temp-1')).toHaveClass('text-white');
  });

  it('names every slot a filament preset is too hot for', async () => {
    const pla50 = (row: DryingPlanTray): DryingPlanTray => ({ ...row, material: 'PLA', filament: 'PLA', source: 'studio', temp: 50, hours: 8, limiting: true });
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () =>
        HttpResponse.json({ ...MIXED_PLAN, temp: 50, inlet_safe_temp: 50, limiting_slots: [0, 1], trays: [pla50(MIXED_PLAN.trays[0]), pla50(MIXED_PLAN.trays[1]), planTray(2), planTray(3)] })),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    await waitFor(() => expect(tempInput().value).toBe('50'));

    // PETG's preset is 65 °C on an AMS 2 Pro.
    await user.click(screen.getByRole('button', { name: 'Filament' }));
    await user.click(screen.getByRole('button', { name: 'PETG' }));
    expect(tempInput().value).toBe('65');
    expect(screen.getByTestId('drying-plan-over').textContent).toBe('65°C is above what slots 1, 2 take');
  });

  it('holds Start until the plan answers, and a late plan keeps what the user typed', async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', async () => {
        await gate;
        return HttpResponse.json(MIXED_PLAN);
      }),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    const confirm = await screen.findByTestId('drying-start-confirm');
    expect(confirm).toBeDisabled();

    await user.clear(tempInput());
    await user.type(tempInput(), '60');
    await user.tab();
    release();

    await waitFor(() => expect(confirm).toBeEnabled());
    expect(await screen.findByTestId('drying-plan')).toBeInTheDocument();
    expect(tempInput().value).toBe('60');
    // Untouched fields still take the plan's values.
    expect(hoursInput().value).toBe('8');
  });

  it("never shows another unit's plan when the popover moves on mid-fetch", async () => {
    const ht = { ...ams2Pro, id: 128, is_ams_ht: true, module_type: 'n3s', tray: [tray(0, 'TPU', 'TPU for AMS', 'GFU02', 'FFFFFFFF')] };
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([ams2Pro, ht]))),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', async ({ params }) => {
        if (params.amsId === '0') {
          await new Promise((resolve) => setTimeout(resolve, 300));
          return HttpResponse.json(MIXED_PLAN);
        }
        return HttpResponse.json({
          ...MIXED_PLAN, ams_id: 128, dryer: 'n3s', temp: 75, hours: 18, filament: 'TPU', inlet_safe_temp: 75,
          limiting_slots: [0], longest_slots: [0],
          trays: [planTray(0, { material: 'TPU', name: 'Bambu TPU for AMS', filament: 'TPU', source: 'studio', temp: 75, hours: 18, limiting: true, longest: true })],
        });
      }),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    // Escape closes it before the AMS 2 Pro's plan answers; then the AMS HT's opens.
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByTestId('drying-start-confirm')).not.toBeInTheDocument());
    await user.click(screen.getAllByTitle('Start Drying')[1]);

    await waitFor(() => expect(screen.getByTestId('drying-header-settings').textContent).toBe('75°C · 18h'));
    await new Promise((resolve) => setTimeout(resolve, 450));
    expect(screen.getByTestId('drying-header-settings').textContent).toBe('75°C · 18h');
    expect(tempInput().value).toBe('75');
  });

  it('opens the assign dialog from a slot tile and comes back with a fresh plan', async () => {
    let planCalls = 0;
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => {
        planCalls += 1;
        return HttpResponse.json(MIXED_PLAN);
      }),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    await screen.findByTestId('drying-plan');
    const callsBefore = planCalls;

    await user.click(screen.getByTestId('drying-slot-2'));

    // The card's own assign dialog, for that slot; the popover steps aside.
    expect(await screen.findByRole('heading', { name: 'Assign Spool' })).toBeInTheDocument();
    expect(screen.queryByTestId('drying-start-confirm')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(await screen.findByTestId('drying-start-confirm')).toBeInTheDocument();
    await waitFor(() => expect(planCalls).toBeGreaterThan(callsBefore));
  });

  it("flags a spool dried in the last week on its row and keeps older dryings in the tooltip", async () => {
    const twoDaysAgo = new Date(Date.now() - 2 * 24 * 3600 * 1000).toISOString();
    const monthAgo = '2026-01-15T10:00:00';
    const spool = (id: number, material: string, color: string, rgba: string, at: string, temp: number, hours: number) => ({
      id, material, subtype: 'Basic', brand: 'Bambu Lab', color_name: color, rgba, label_weight: 1000, weight_used: 100,
      last_dried_at: at, last_dried_temp: temp, last_dried_hours: hours,
    });
    const assignment = (id: number, trayId: number, s: ReturnType<typeof spool>) => ({
      id, spool_id: s.id, printer_id: 1, printer_name: 'X1C', ams_id: 0, tray_id: trayId,
      fingerprint_color: null, fingerprint_type: null, configured: true, created_at: '2026-01-01T00:00:00Z', spool: s,
    });
    server.use(
      http.get('/api/v1/inventory/assignments', () =>
        HttpResponse.json([
          assignment(1, 0, spool(7, 'PETG', 'Black', '000000FF', twoDaysAgo, 65, 12)),
          assignment(2, 1, spool(8, 'PLA', 'Gray', '8E9089FF', monthAgo, 55, 8)),
        ]),
      ),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    // "2d ago" with a history icon; a screen reader hears "Dried 2d ago".
    const dried = await screen.findByTestId('drying-slot-dried-0');
    expect(within(dried).getByText('2d ago')).toHaveAttribute('aria-hidden');
    expect(within(dried).getByText('Dried 2d ago')).toHaveClass('sr-only');
    // A slot with a spool assigned offers no assign, as on the card (Unassign there).
    expect(screen.getByTestId('drying-slot-0').title).toMatch(/^PETG Basic Black in slot 1\nDried .+, 65°C · 12h$/);
    expect(screen.getByTestId('drying-slot-0').tagName).toBe('DIV');
    // A month ago: no flag on the row, the date and settings only in its tooltip.
    expect(screen.queryByTestId('drying-slot-dried-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('drying-slot-1').title).toMatch(/\nDried Jan 15, 2026, 55°C · 8h$/);
    // No separate note: the rows carry it.
    expect(screen.queryByTestId('drying-dried-recently')).not.toBeInTheDocument();
  });

  it('shows a spool assigned to a slot the printer reports empty, marked not loaded, with its plan temperature', async () => {
    // Put in without feeding the filament: the printer reports slot 4 blank.
    server.use(
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([NOT_LOADED_ASSIGNMENT])),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(NOT_LOADED_PLAN)),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const row = await screen.findByTestId('drying-slot-3');
    await waitFor(() => expect(within(row).getByTestId('drying-slot-temp-3').textContent).toBe('45°'));
    // The material stands out, the rest of the name is quieter, as on a loaded row.
    expect(within(row).getByText('PLA')).toHaveClass('font-medium');
    expect(within(row).getByText('Matte Red')).toHaveClass('text-bambu-gray-light');
    expect(within(row).getByTestId('drying-slot-not-loaded-3').textContent).toBe('not loaded');
    expect(row.title).toBe(
      'PLA Matte Red in slot 4\nNot loaded: the printer reports this slot empty, but drying still counts the assigned spool',
    );
    // The spool's colour, filled, not the empty slot's dashed ring.
    const circle = within(row).getByTestId('filament-slot-circle');
    expect(circle.querySelector('circle')).toHaveAttribute('fill', '#C12E1F');
    expect(circle.querySelector('[data-dashes]')).toBeNull();
    // A truly empty slot is unchanged.
    const empty = screen.getByTestId('drying-slot-2');
    expect(within(empty).getByText('Empty')).toBeInTheDocument();
    expect(within(empty).queryByTestId('drying-slot-not-loaded-2')).not.toBeInTheDocument();
    expect(within(empty).getByTestId('filament-slot-circle').querySelector('[data-dashes]')).not.toBeNull();
    // Start runs the plan the spool set.
    await waitFor(() => expect(tempInput().value).toBe('45'));

    // No assign over the assigned spool, as the card's slot offers only Unassign there.
    expect(row.tagName).toBe('DIV');
    expect(empty.tagName).toBe('BUTTON');
  });

  it("Spoolman mode: shows the Spoolman spool on a slot the printer reports empty, marked not loaded", async () => {
    // Spoolman keeps a blank slot's row while the presence bit says a spool is there.
    server.use(
      http.get('/api/v1/spoolman/status', () => HttpResponse.json({ enabled: true, connected: true, url: 'http://spoolman' })),
      http.get('/api/v1/spoolman/inventory/slot-assignments/all', () =>
        HttpResponse.json([{ printer_id: 1, printer_name: 'X1C', ams_id: 0, tray_id: 3, spoolman_spool_id: 55, ams_label: null }]),
      ),
      http.get('/api/v1/spoolman/inventory/spools', () =>
        HttpResponse.json([{ ...NOT_LOADED_ASSIGNMENT.spool, id: 55, data_origin: 'spoolman' }]),
      ),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(NOT_LOADED_PLAN)),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const row = await screen.findByTestId('drying-slot-3');
    await waitFor(() => expect(within(row).getByTestId('drying-slot-not-loaded-3').textContent).toBe('not loaded'));
    expect(within(row).getByText('PLA')).toHaveClass('font-medium');
    expect(within(row).getByTestId('filament-slot-circle').querySelector('circle')).toHaveAttribute('fill', '#C12E1F');
    expect(row.tagName).toBe('DIV');
    // The blank slot without a Spoolman spool is empty and can be assigned.
    expect(within(screen.getByTestId('drying-slot-2')).getByText('Empty')).toBeInTheDocument();
    expect(screen.getByTestId('drying-slot-2').tagName).toBe('BUTTON');
  });

  it("ignores a plan answered for another AMS", async () => {
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () =>
        HttpResponse.json({ ...MIXED_PLAN, ams_id: 128, temp: 75, hours: 18, filament: 'TPU', inlet_safe_temp: 75 }),
      ),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const confirm = await screen.findByTestId('drying-start-confirm');
    await waitFor(() => expect(confirm).toBeEnabled());
    // The first spool's (PETG) preset stays; nothing from the other unit's plan.
    expect(tempInput().value).toBe('65');
    expect(hoursInput().value).not.toBe('18');
    expect(screen.queryByTestId('drying-plan')).not.toBeInTheDocument();
  });

  it('a cycle that starts while the form is set to start later shows the running cycle instead', async () => {
    // Started at the printer while the popover is open: Schedule would have
    // become a stop-and-restart of that cycle.
    let running = false;
    let scheduled = 0;
    let stopped = 0;
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json(statusWith([running ? { ...ams2Pro, dry_time: 600, dry_status: 2 } : ams2Pro])),
      ),
      http.post('/api/v1/scheduled-dryings', () => {
        scheduled += 1;
        return HttpResponse.json({});
      }),
      http.post('/api/v1/printers/:id/drying/stop', () => {
        stopped += 1;
        return HttpResponse.json({ status: 'drying_stopped', ams_id: 0 });
      }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await openPopover(user);
      await user.click(await screen.findByRole('button', { name: 'Later' }));
      expect(screen.getByTestId('drying-start-confirm').textContent).toBe('Schedule');

      running = true;
      await vi.advanceTimersByTimeAsync(31_000);
      expect(await screen.findByTestId('drying-status-view')).toBeInTheDocument();
      // Change opens a restart, always now.
      await user.click(screen.getByTestId('drying-status-change'));
      await waitFor(() => expect(screen.getByTestId('drying-start-confirm').textContent).toBe('Restart with these settings'));
      expect(scheduled + stopped + startCalls.length).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the first-spool preset and says so when the plan cannot be fetched', async () => {
    server.use(
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json({ detail: 'boom' }, { status: 500 })),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    expect(await screen.findByTestId('drying-plan-failed')).toBeInTheDocument();
    // Today's behaviour: the first spool's (PETG) material preset.
    expect(tempInput().value).toBe('65');
    expect(screen.getByTestId('drying-start-confirm')).toBeEnabled();
  });

  it('shows only the dryer slots of an AMS 3H', async () => {
    useAms3h();
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const tiles = await screen.findByTestId('drying-slot-tiles');
    expect(within(tiles).getAllByTestId(/^drying-slot-\d$/).map((el) => el.dataset.testid)).toEqual(['drying-slot-5', 'drying-slot-7']);
    expect((await screen.findByTestId('drying-plan-limiting')).textContent).toBe('PETG Basic Black wants 65°C and will only partly dry');
  });

  it("assigns a loaded AMS 3H dryer slot through the card's dialog, to that slot's tray", async () => {
    useAms3h();
    let posted: Record<string, unknown> | null = null;
    server.use(
      http.get('/api/v1/inventory/spools', () =>
        HttpResponse.json([
          {
            id: 21, material: 'PLA', subtype: 'Basic', brand: 'Bambu Lab', color_name: 'Gray', rgba: '8E9089FF',
            label_weight: 1000, core_weight: 250, weight_used: 0, slicer_filament: 'GFA00', slicer_filament_name: 'Bambu PLA Basic',
            nozzle_temp_min: null, nozzle_temp_max: null, note: null, added_full: true, last_used: null, encode_time: null,
            tag_uid: null, tray_uuid: null, data_origin: null, tag_type: null, archived_at: null, k_profiles: [],
            created_at: '2026-11-15T00:00:00Z', updated_at: '2026-11-15T00:00:00Z',
          },
        ]),
      ),
      http.post('/api/v1/inventory/assignments', async ({ request }) => {
        posted = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          id: 9, spool_id: 21, printer_id: 1, printer_name: 'X1C', ams_id: 32, tray_id: 7, fingerprint_color: null,
          fingerprint_type: null, configured: true, created_at: '2026-12-07T00:00:00Z',
        });
      }),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    await user.click(await screen.findByTestId('drying-slot-7'));
    const dialog = (await screen.findByRole('heading', { name: 'Assign Spool' })).closest('div.fixed') as HTMLElement;
    // Slot 8 of the AMS 3H, as the card's own slot 8 would name it.
    expect(within(dialog).getByText(/AMS 3H Slot 8/)).toBeInTheDocument();

    await user.click(await within(dialog).findByText('Gray'));
    await user.click(within(dialog).getByRole('button', { name: 'Assign Spool' }));
    await waitFor(() => expect(posted).toMatchObject({ spool_id: 21, printer_id: 1, ams_id: 32, tray_id: 7 }));
  });

  it('shows a bypass-fed slot with its external input\'s filament, marked bypass, and assigns the input', async () => {
    // Soft TPU fed through hotend 6's bypass inlet: slot 6 (tray 5) reports
    // empty, input 250 (255 - 5) has the TPU, as the card shows since #3927.
    const unit = { ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: false } : t)) };
    const tpu = { ...tray(250, 'TPU', 'TPU 95A HF', 'GFU00', '000000FF'), id: 250 };
    const plan: DryingPlan = {
      ...AMS3H_PLAN, hours: 18, longest_slots: [5],
      trays: [
        planTray(5, { material: 'TPU', filament_id: 'GFU00', name: 'Bambu TPU 95A HF', filament: 'TPU', source: 'studio', temp: 75, hours: 18, heat_distortion_temp: 70, longest: true, bypass: true }),
        AMS3H_PLAN.trays[1],
      ],
    };
    let posted: Record<string, unknown> | null = null;
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([unit], { vt_tray: [tpu] }))),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(plan)),
      http.get('/api/v1/inventory/spools', () =>
        HttpResponse.json([
          {
            id: 31, material: 'TPU', subtype: '95A HF', brand: 'Bambu Lab', color_name: 'White', rgba: 'FFFFFFFF',
            label_weight: 1000, core_weight: 250, weight_used: 0, slicer_filament: 'GFU00', slicer_filament_name: 'Bambu TPU 95A HF',
            nozzle_temp_min: null, nozzle_temp_max: null, note: null, added_full: true, last_used: null, encode_time: null,
            tag_uid: null, tray_uuid: null, data_origin: null, tag_type: null, archived_at: null, k_profiles: [],
            created_at: '2026-11-15T00:00:00Z', updated_at: '2026-11-15T00:00:00Z',
          },
        ]),
      ),
      http.post('/api/v1/inventory/assignments', async ({ request }) => {
        posted = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          id: 9, spool_id: 31, printer_id: 1, printer_name: 'X1C', ams_id: 255, tray_id: 5, fingerprint_color: null,
          fingerprint_type: null, configured: true, created_at: '2026-12-07T00:00:00Z',
        });
      }),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const row = await screen.findByTestId('drying-slot-5');
    await waitFor(() => expect(within(row).getByTestId('drying-slot-temp-5').textContent).toBe('75°'));
    expect(within(row).getByText('TPU')).toHaveClass('font-medium');
    expect(within(row).getByTestId('drying-slot-bypass-5').textContent).toBe('bypass');
    expect(within(row).queryByTestId('drying-slot-not-loaded-5')).not.toBeInTheDocument();
    expect(row.title).toMatch(/^TPU 95A HF .+ in slot 6\nFed through the bypass inlet\nClick to assign a spool$/);
    // The input's colour, as a loaded tray's.
    expect(within(row).getByTestId('filament-slot-circle').querySelector('circle')).toHaveAttribute('fill', '#000000');
    // A loaded slot has no marker.
    expect(within(screen.getByTestId('drying-slot-7')).queryByTestId('drying-slot-bypass-7')).not.toBeInTheDocument();

    // It assigns the input the filament comes through, as the card's Ext tile does.
    await user.click(row);
    const dialog = (await screen.findByRole('heading', { name: 'Assign Spool' })).closest('div.fixed') as HTMLElement;
    expect(within(dialog).getByText(/Ext-6/)).toBeInTheDocument();
    await user.click(await within(dialog).findByText('White'));
    await user.click(within(dialog).getByRole('button', { name: 'Assign Spool' }));
    await waitFor(() => expect(posted).toMatchObject({ spool_id: 31, printer_id: 1, ams_id: 255, tray_id: 5 }));
  });

  it('fetches the plan again when filament is fed through the bypass inlet while it is open', async () => {
    // The plan reads the slots' presence and the external inputs: the open
    // popover must not keep a plan from before the TPU went in.
    let fed = false;
    const planFor: string[] = [];
    const tpu = { ...tray(250, 'TPU', 'TPU 95A HF', 'GFU00', '000000FF'), id: 250 };
    server.use(
      http.get('/api/v1/printers/:id/status', () => {
        const unit = { ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: !fed } : t)) };
        return HttpResponse.json(statusWith([unit], { vt_tray: fed ? [tpu] : [] }));
      }),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => {
        planFor.push(fed ? 'fed' : 'blank');
        return HttpResponse.json(AMS3H_PLAN);
      }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await openPopover(user);
      await screen.findByTestId('drying-plan');
      expect(planFor).not.toContain('fed');

      fed = true;
      await vi.advanceTimersByTimeAsync(31_000);
      await waitFor(() => expect(planFor).toContain('fed'));
    } finally {
      vi.useRealTimers();
    }
  });

  // The plan's key reads each part on its own: the slot's presence and the
  // external inputs change independently of each other.
  async function expectPlanRefetchedWhen(change: () => void, statusNow: () => unknown, planFor: string[]) {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusNow())),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => {
        planFor.push('fetch');
        return HttpResponse.json(AMS3H_PLAN);
      }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await openPopover(user);
      await screen.findByTestId('drying-plan');
      const before = planFor.length;

      change();
      await vi.advanceTimersByTimeAsync(31_000);
      await waitFor(() => expect(planFor.length).toBeGreaterThan(before));
    } finally {
      vi.useRealTimers();
    }
  }

  it('fetches the plan again when a spool is dropped into an empty dryer slot while it is open', async () => {
    // Only the slot's presence changes: no filament on any input.
    let dropped = false;
    const planFor: string[] = [];
    await expectPlanRefetchedWhen(
      () => { dropped = true; },
      () => statusWith([{ ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: dropped } : t)) }], { vt_tray: [] }),
      planFor,
    );
  });

  it('fetches the plan again when an external input is loaded while its dryer slot stays empty', async () => {
    // Only the input changes: the slot reads empty before and after.
    let loaded = false;
    const planFor: string[] = [];
    const tpu = { ...tray(250, 'TPU', 'TPU 95A HF', 'GFU00', '000000FF'), id: 250 };
    await expectPlanRefetchedWhen(
      () => { loaded = true; },
      () => statusWith([{ ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: false } : t)) }], { vt_tray: loaded ? [tpu] : [] }),
      planFor,
    );
  });

  it("names a bypass-fed slot after the spool assigned to its external input", async () => {
    const unit = { ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: false } : t)) };
    const tpu = { ...tray(250, 'TPU', 'TPU 95A HF', 'GFU00', '000000FF'), id: 250 };
    const twoDaysAgo = new Date(Date.now() - 2 * 24 * 3600 * 1000).toISOString();
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([unit], { vt_tray: [tpu] }))),
      http.get('/api/v1/inventory/assignments', () =>
        HttpResponse.json([
          {
            id: 4, spool_id: 40, printer_id: 1, printer_name: 'X1C', ams_id: 255, tray_id: 5,
            fingerprint_color: null, fingerprint_type: null, configured: true, created_at: '2026-01-01T00:00:00Z',
            spool: {
              id: 40, material: 'TPU', subtype: '85A', brand: 'Overture', color_name: 'Teal', rgba: '008080FF',
              label_weight: 1000, weight_used: 0, last_dried_at: twoDaysAgo, last_dried_temp: 70, last_dried_hours: 18,
            },
          },
        ]),
      ),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const row = await screen.findByTestId('drying-slot-5');
    await waitFor(() => expect(within(row).getByText('85A Teal')).toBeInTheDocument());
    expect(within(row).getByTestId('drying-slot-bypass-5')).toBeInTheDocument();
    // The input's spool was dried with the slot (spool_drying stamps it).
    expect(within(row).getByTestId('drying-slot-dried-5')).toBeInTheDocument();
  });

  it("offers no assign on an RFID spool's tile, whose tag decides the spool", async () => {
    useAms3h({
      ...ams3h,
      tray: ams3h.tray.map((t) => (t.id === 7 ? { ...t, tray_uuid: 'A1B2C3D4E5F60718293A4B5C6D7E8F90' } : t)),
    });
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const rfid = await screen.findByTestId('drying-slot-7');
    expect(rfid.tagName).toBe('DIV');
    expect(rfid).toHaveAccessibleName(/PLA Basic.* in slot 8/);
    expect(screen.getByTestId('drying-slot-5').tagName).toBe('BUTTON');
    // Both rows are plain at rest; only the button lights up and shows a pencil on hover.
    expect(rfid.className).not.toMatch(/hover:/);
    expect(within(rfid).queryByTestId('drying-slot-edit-7')).toBeNull();
    expect(screen.getByTestId('drying-slot-5')).toHaveClass('hover:bg-bambu-dark-tertiary');
    expect(screen.getByTestId('drying-slot-edit-5')).toBeInTheDocument();
  });

  it('offers no assign without inventory:update', async () => {
    auth.denied.add('inventory:update');
    useAms3h();
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const tiles = await screen.findByTestId('drying-slot-tiles');
    expect(within(tiles).queryAllByRole('button')).toHaveLength(0);
    for (const row of within(tiles).getAllByRole('group')) expect(row.title).not.toMatch(/Click to assign/);
  });

  it('shows the pointer only over real controls, not over the whole page behind the popover (#3975)', async () => {
    // The popover renders inside the printer card, so it inherits the card's
    // cursor. The card only gets a click handler (and so the pointer) in
    // compact view or selection mode; the backdrop and panel set their own
    // cursor-default as a safeguard for those.
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    expect(await screen.findByTestId('drying-popover-backdrop')).toHaveClass('cursor-default');
    expect(screen.getByRole('dialog')).toHaveClass('cursor-default');
    // The controls keep theirs: the slider sets it itself, buttons through the base rule.
    expect(screen.getByRole('slider', { name: 'Temperature' })).toHaveClass('cursor-pointer');
  });

  describe('card pointer cursor (#3975)', () => {
    const cardEl = async () => {
      await waitFor(() => expect(document.getElementById('printer-card-1')).not.toBeNull());
      return document.getElementById('printer-card-1') as HTMLElement;
    };

    it('has no pointer at a normal card size', async () => {
      render(<PrintersPage />);
      expect(await cardEl()).not.toHaveClass('cursor-pointer');
    });

    it('has the pointer in compact view', async () => {
      vi.mocked(localStorage.getItem).mockImplementation((key: string) => (key === 'printerCardSize' ? '1' : null));
      try {
        render(<PrintersPage />);
        expect(await cardEl()).toHaveClass('cursor-pointer');
      } finally {
        vi.mocked(localStorage.getItem).mockReset();
      }
    });

    it('has the pointer in selection mode', async () => {
      const user = userEvent.setup();
      render(<PrintersPage />);
      const card = await cardEl();
      await user.click(screen.getAllByTitle('Select')[0]);
      await waitFor(() => expect(card).toHaveClass('cursor-pointer'));
    });
  });

  describe('Unassign on an assigned dryer row (#3975)', () => {
    const assignmentFor = (trayId: number, amsId = 0, extra: Record<string, unknown> = {}) => ({
      id: 30 + trayId, spool_id: 70 + trayId, printer_id: 1, printer_name: 'X1C', ams_id: amsId, tray_id: trayId,
      fingerprint_color: null, fingerprint_type: null, configured: true, created_at: '2026-01-01T00:00:00Z',
      spool: {
        id: 70 + trayId, material: 'PETG', subtype: 'Basic', brand: 'Bambu Lab', color_name: 'Black', rgba: '000000FF',
        label_weight: 1000, weight_used: 0, last_dried_at: null,
      },
      ...extra,
    });
    let unassigned: string[];
    beforeEach(() => {
      unassigned = [];
      server.use(
        http.delete('/api/v1/inventory/assignments/:printerId/:amsId/:trayId', ({ params }) => {
          unassigned.push(`${params.printerId}/${params.amsId}/${params.trayId}`);
          return HttpResponse.json({ status: 'ok' });
        }),
        http.delete('/api/v1/spoolman/inventory/slot-assignments/:spoolId', ({ params }) => {
          unassigned.push(`spoolman/${params.spoolId}`);
          return HttpResponse.json({});
        }),
      );
    });

    it('unassigns a wrong spool from its row and keeps the popover open', async () => {
      server.use(http.get('/api/v1/inventory/assignments', () => HttpResponse.json([assignmentFor(0)])));
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-0');
      const button = await within(row).findByRole('button', { name: /^Unassign PETG/ });
      await user.click(button);

      await waitFor(() => expect(unassigned).toEqual(['1/0/0']));
      // Neither the backdrop nor the card took the click.
      expect(screen.getByTestId('drying-popover-backdrop')).toBeInTheDocument();
      expect(screen.getByRole('dialog')).toBeInTheDocument();
      expect(screen.getByTestId('drying-start-confirm')).toBeInTheDocument();
      // A row with no spool assigned has no Unassign.
      expect(within(screen.getByTestId('drying-slot-1')).queryByRole('button', { name: /Unassign/ })).toBeNull();
    });

    it('fetches the drying plan again after Unassign', async () => {
      let planFetches = 0;
      server.use(
        http.get('/api/v1/inventory/assignments', () => HttpResponse.json([assignmentFor(0)])),
        http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => {
          planFetches += 1;
          return HttpResponse.json(NOT_LOADED_PLAN);
        }),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const button = await within(await screen.findByTestId('drying-slot-0')).findByRole('button', { name: /^Unassign PETG/ });
      await waitFor(() => expect(planFetches).toBeGreaterThan(0));
      const before = planFetches;
      await user.click(button);
      await waitFor(() => expect(unassigned).toEqual(['1/0/0']));
      await waitFor(() => expect(planFetches).toBeGreaterThan(before));
    });

    describe('the only spool in the dryer, not loaded', () => {
      const emptyPlan: DryingPlan = {
        ...MIXED_PLAN, temp: null, hours: null, filament: null, inlet_safe_temp: null, limiting_slots: [], longest_slots: [],
        trays: [0, 1, 2, 3].map((slot) => planTray(slot)),
      };
      const countedPlan: DryingPlan = {
        ...emptyPlan, temp: 60, hours: 12, filament: 'PETG', inlet_safe_temp: 60, limiting_slots: [3], longest_slots: [3],
        trays: [...emptyPlan.trays.slice(0, 3), { ...NOT_LOADED_PLAN.trays[3], material: 'PETG', filament: 'PETG', temp: 60, hours: 12 }],
      };
      beforeEach(() => {
        const gone = () => unassigned.length > 0;
        server.use(
          http.get('/api/v1/printers/:id/status', () =>
            HttpResponse.json(statusWith([{ ...ams2Pro, tray: [0, 1, 2, 3].map((id) => emptyTray(id)) }]))),
          http.get('/api/v1/inventory/assignments', () => HttpResponse.json(gone() ? [] : [NOT_LOADED_ASSIGNMENT])),
          http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(gone() ? emptyPlan : countedPlan)),
        );
      });

      it('takes its settings out of the controls again', async () => {
        const user = userEvent.setup();
        render(<PrintersPage />);
        await openPopover(user);
        await waitFor(() => expect(tempInput().value).toBe('60'));
        expect(hoursInput().value).toBe('12');

        await user.click(await within(screen.getByTestId('drying-slot-3')).findByRole('button', { name: /^Unassign/ }));

        // What the popover opens with when no spool says otherwise: the PLA preset.
        await waitFor(() => expect(tempInput().value).toBe('45'));
        expect(screen.getByTestId('drying-plan-none')).toBeInTheDocument();
        await waitFor(() => expect(screen.getByTestId('drying-start-confirm')).toBeEnabled());
        await user.click(screen.getByTestId('drying-start-confirm'));
        await waitFor(() => expect(startCalls).toHaveLength(1));
        expect(startCalls[0].get('temp')).toBe('45');
        expect(startCalls[0].get('filament')).toBe('PLA');
      });

      it('leaves a value the user typed', async () => {
        const user = userEvent.setup();
        render(<PrintersPage />);
        await openPopover(user);
        await waitFor(() => expect(tempInput().value).toBe('60'));
        fireEvent.change(hoursInput(), { target: { value: '7' } });

        await user.click(await within(screen.getByTestId('drying-slot-3')).findByRole('button', { name: /^Unassign/ }));

        await waitFor(() => expect(tempInput().value).toBe('45'));
        expect(hoursInput().value).toBe('7');
      });
    });

    it('waits with Unassign and Start until the spool is off the slot', async () => {
      let release = () => {};
      const held = new Promise<void>((resolve) => { release = resolve; });
      server.use(
        http.get('/api/v1/inventory/assignments', () => HttpResponse.json(unassigned.length ? [] : [assignmentFor(0)])),
        http.delete('/api/v1/inventory/assignments/:printerId/:amsId/:trayId', async ({ params }) => {
          await held;
          unassigned.push(`${params.printerId}/${params.amsId}/${params.trayId}`);
          return HttpResponse.json({ status: 'ok' });
        }),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-0');
      const button = await within(row).findByRole('button', { name: /^Unassign PETG/ });
      await waitFor(() => expect(screen.getByTestId('drying-start-confirm')).toBeEnabled());
      await user.click(button);

      await waitFor(() => expect(button).toBeDisabled());
      expect(screen.getByTestId('drying-start-confirm')).toBeDisabled();
      await user.click(button);
      release();

      await waitFor(() => expect(within(screen.getByTestId('drying-slot-0')).queryByRole('button', { name: /Unassign/ })).toBeNull());
      await waitFor(() => expect(screen.getByTestId('drying-start-confirm')).toBeEnabled());
      expect(unassigned).toEqual(['1/0/0']);
    });

    it('keeps keyboard focus in the popover', async () => {
      server.use(
        http.get('/api/v1/inventory/assignments', () => HttpResponse.json(unassigned.length ? [] : [assignmentFor(0)])),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      (await within(await screen.findByTestId('drying-slot-0')).findByRole('button', { name: /^Unassign PETG/ })).focus();
      await user.keyboard('{Enter}');

      await waitFor(() => expect(within(screen.getByTestId('drying-slot-0')).queryByRole('button', { name: /Unassign/ })).toBeNull());
      expect(screen.getByRole('dialog')).toHaveFocus();
    });

    it('offers it on a slot the printer reports empty with an assigned spool', async () => {
      server.use(
        http.get('/api/v1/inventory/assignments', () => HttpResponse.json([NOT_LOADED_ASSIGNMENT])),
        http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(NOT_LOADED_PLAN)),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-3');
      await user.click(await within(row).findByRole('button', { name: /^Unassign PLA Matte Red/ }));
      await waitFor(() => expect(unassigned).toEqual(['1/0/3']));
      expect(screen.getByTestId('drying-popover-backdrop')).toBeInTheDocument();
    });

    it("offers none on an RFID Bambu spool, whose tag decides the spool", async () => {
      useAms3h({
        ...ams3h,
        tray: ams3h.tray.map((t) => (t.id === 7 ? { ...t, tray_uuid: 'A1B2C3D4E5F60718293A4B5C6D7E8F90' } : t)),
      });
      server.use(http.get('/api/v1/inventory/assignments', () => HttpResponse.json([assignmentFor(7, 32), assignmentFor(5, 32)])));
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      // The other dryer slot, no RFID, has one: the assignments are loaded by then.
      await within(await screen.findByTestId('drying-slot-5')).findByRole('button', { name: /^Unassign/ });
      expect(within(screen.getByTestId('drying-slot-7')).queryByRole('button', { name: /Unassign/ })).toBeNull();
    });

    it('offers none without inventory:update', async () => {
      auth.denied.add('inventory:update');
      server.use(http.get('/api/v1/inventory/assignments', () => HttpResponse.json([assignmentFor(0)])));
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-0');
      await waitFor(() => expect(row.title).toMatch(/^PETG Basic Black/));
      expect(within(row).queryByRole('button', { name: /Unassign/ })).toBeNull();
    });

    it("unassigns a bypass row's external input, as assigning does", async () => {
      const unit = { ...ams3h, tray: ams3h.tray.map((t) => (t.id === 5 ? { ...emptyTray(5), exists: false } : t)) };
      const tpu = { ...tray(250, 'TPU', 'TPU 95A HF', 'GFU00', '000000FF'), id: 250 };
      server.use(
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([unit], { vt_tray: [tpu] }))),
        http.get('/api/v1/inventory/assignments', () =>
          HttpResponse.json([assignmentFor(5, 255, { spool: { ...assignmentFor(5).spool, material: 'TPU', subtype: '85A', color_name: 'Teal' } })]),
        ),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-5');
      await user.click(await within(row).findByRole('button', { name: /^Unassign TPU/ }));
      await waitFor(() => expect(unassigned).toEqual(['1/255/5']));
    });

    it('Spoolman mode: unassigns the Spoolman spool', async () => {
      let planFetches = 0;
      server.use(
        http.get('/api/v1/spoolman/status', () => HttpResponse.json({ enabled: true, connected: true, url: 'http://spoolman' })),
        http.get('/api/v1/spoolman/inventory/slot-assignments/all', () =>
          HttpResponse.json([{ printer_id: 1, printer_name: 'X1C', ams_id: 0, tray_id: 3, spoolman_spool_id: 55, ams_label: null }]),
        ),
        http.get('/api/v1/spoolman/inventory/spools', () =>
          HttpResponse.json([{ ...NOT_LOADED_ASSIGNMENT.spool, id: 55, data_origin: 'spoolman' }]),
        ),
        http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => {
          planFetches += 1;
          return HttpResponse.json(NOT_LOADED_PLAN);
        }),
      );
      const user = userEvent.setup();
      render(<PrintersPage />);
      await openPopover(user);

      const row = await screen.findByTestId('drying-slot-3');
      const button = await within(row).findByRole('button', { name: /^Unassign PLA Matte Red/ });
      await waitFor(() => expect(screen.getByTestId('drying-start-confirm')).toBeEnabled());
      const before = planFetches;
      await user.click(button);
      await waitFor(() => expect(unassigned).toEqual(['spoolman/55']));
      // The plan counted that spool, so it is fetched again.
      await waitFor(() => expect(planFetches).toBeGreaterThan(before));
      expect(screen.getByTestId('drying-popover-backdrop')).toBeInTheDocument();
    });
  });

  it('keeps the header on what Start will run as the settings change', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    await waitFor(() => expect(screen.getByTestId('drying-header-settings').textContent).toBe('55°C · 8h'));

    await user.clear(tempInput());
    await user.type(tempInput(), '60');
    expect(screen.getByTestId('drying-header-settings').textContent).toBe('60°C · 8h');
    fireEvent.change(screen.getByRole('slider', { name: 'Duration' }), { target: { value: '12' } });
    expect(screen.getByTestId('drying-header-settings').textContent).toBe('60°C · 12h');
  });

  it('names every control and spans the slider over the dryer range only', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);
    const dialog = await screen.findByRole('dialog');

    // The unit is in the name: the field's own "°C" is not read out.
    expect(within(dialog).getByRole('spinbutton', { name: 'Temperature (°C)' })).toHaveAttribute('title', '45–65°C');
    expect(within(dialog).getByRole('spinbutton', { name: 'Duration (h)' })).toHaveAttribute('title', '1–24h');
    const tempSlider = within(dialog).getByRole('slider', { name: 'Temperature' });
    // No dead travel: the slider is exactly the AMS 2 Pro's 45-65 °C.
    expect(tempSlider).toHaveAttribute('min', '45');
    expect(tempSlider).toHaveAttribute('max', '65');
    expect(tempSlider).toHaveAttribute('aria-valuetext', '55°C');
    expect(within(dialog).getByRole('slider', { name: 'Duration' })).toHaveAttribute('max', '24');
    expect(within(dialog).getByRole('button', { name: 'Filament' })).toBeInTheDocument();
    // A new cycle can start later; a running one's settings cannot (see Change).
    expect(within(dialog).getByRole('group', { name: 'Start time' })).toBeInTheDocument();
    // The range is in the fields' tooltips, not printed under the sliders.
    for (const endLabel of ['45°C', '65°C', '1h', '24h']) expect(within(dialog).queryByText(endLabel)).not.toBeInTheDocument();
  });

  it('turns spool rotation on with a labelled switch', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user);

    const rotate = await screen.findByRole('switch', { name: 'Rotate spool during drying' });
    expect(rotate).toHaveAttribute('aria-checked', 'false');
    await user.click(screen.getByText('Rotate spool during drying'));
    expect(rotate).toHaveAttribute('aria-checked', 'true');
    await screen.findByTestId('drying-plan');
    await user.click(screen.getByTestId('drying-start-confirm'));
    await waitFor(() => expect(startCalls).toHaveLength(1));
    expect(startCalls[0].get('rotate_tray')).toBe('true');
  });

  it('moves focus into the popover on open and back to the flame button on close', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await waitFor(() => expect(screen.getAllByTitle('Start Drying').length).toBeGreaterThan(0));
    const flame = screen.getAllByTitle('Start Drying')[0];
    await user.click(flame);

    // Opened with the mouse: the popover itself, no field showing a focus ring.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('dialog')));
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(flame);

    // Opened from the keyboard: the temperature, not the close button or slot 1's row.
    await user.keyboard('{Enter}');
    await waitFor(() => expect(document.activeElement).toBe(tempInput()));
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(flame);

    await user.click(flame);
    await user.click(await screen.findByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(flame);
  });
});

describe('PrintersPage - drying button while a cycle runs (#3892)', () => {
  let stopCalls: number;
  let startCalls: URLSearchParams[];
  // Whether the AMS still reports the cycle; a stop ends it.
  let running: boolean;
  const drying = {
    ...ams2Pro,
    dry_time: 666,
    dry_status: 2,
    dry_target_temp: 55,
    dry_filament: 'PLA',
    dry_duration_hours: 12,
  };

  beforeEach(() => {
    mockShowToast.mockClear();
    stopCalls = 0;
    startCalls = [];
    running = true;
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([mockPrinter])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([running ? drying : ams2Pro]))),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
      http.get('/api/v1/scheduled-dryings', () => HttpResponse.json([])),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(MIXED_PLAN)),
      http.post('/api/v1/printers/:id/drying/stop', () => {
        stopCalls += 1;
        running = false;
        return HttpResponse.json({ status: 'drying_stopped', ams_id: 0 });
      }),
      http.post('/api/v1/printers/:id/drying/start', ({ request }) => {
        startCalls.push(new URL(request.url).searchParams);
        return HttpResponse.json({ status: 'drying_started', ams_id: 0, temp: 55, duration: 8 });
      }),
    );
  });

  it('opens the running cycle instead of stopping it', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    const view = await screen.findByTestId('drying-status-view');
    expect(within(view).getByTestId('drying-status-left').textContent).toBe('11h 6m left');
    expect(within(view).getByTestId('drying-status-target').textContent).toContain('55°C');
    expect(within(view).getByTestId('drying-status-now').textContent).toContain('33°C');
    expect(within(view).getByTestId('drying-status-humidity').textContent).toContain('30%');
    expect(within(view).getByTestId('drying-slot-tiles')).toBeInTheDocument();
    // 54 of 720 minutes gone.
    expect(within(view).getByTestId('drying-status-total').textContent).toBe('of 12h');
    expect(within(view).getByRole('progressbar')).toHaveAttribute('aria-valuenow', '8');
    // Nothing was sent by the click itself.
    expect(stopCalls).toBe(0);
    // Opened with the mouse: the popover has focus; the old hint is gone.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('dialog')));
    expect(screen.queryByText(/Change stops this cycle/)).not.toBeInTheDocument();
  });

  it('lists a spool assigned to a slot the printer reports empty among the spools being dried', async () => {
    server.use(
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([NOT_LOADED_ASSIGNMENT])),
      http.get('/api/v1/printers/:id/ams/:amsId/drying-plan', () => HttpResponse.json(NOT_LOADED_PLAN)),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    const view = await screen.findByTestId('drying-status-view');
    const row = await within(view).findByTestId('drying-slot-3');
    expect(within(row).getByTestId('drying-slot-not-loaded-3').textContent).toBe('not loaded');
    expect(within(row).getByText('PLA')).toBeInTheDocument();
    expect(within(row).getByTestId('filament-slot-circle').querySelector('circle')).toHaveAttribute('fill', '#C12E1F');
  });

  it('hides the progress bar when the cycle length is unknown, and keeps the time left', async () => {
    // Started at the printer's screen, or before Bambuddy restarted.
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWith([{ ...drying, dry_duration_hours: null }]))),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    const view = await screen.findByTestId('drying-status-view');
    expect(within(view).getByTestId('drying-status-left').textContent).toBe('11h 6m left');
    expect(within(view).queryByRole('progressbar')).not.toBeInTheDocument();
    expect(within(view).queryByTestId('drying-status-total')).not.toBeInTheDocument();
  });

  it('stops the cycle on a confirming second click and closes the view', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    const stop = await screen.findByTestId('drying-status-stop');
    await user.click(stop);
    // The first click only asks, and says so to a screen reader too.
    expect(stop.textContent).toBe('Confirm stop');
    expect(screen.getByTestId('drying-status-stop-live')).toHaveAttribute('aria-live', 'polite');
    expect(screen.getByTestId('drying-status-stop-live').textContent).toBe('Confirm stop');
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(stopCalls).toBe(0);
    await user.click(stop);
    await waitFor(() => expect(stopCalls).toBe(1));
    await waitFor(() => expect(mockShowToast).toHaveBeenCalledWith('Stop command sent', 'success'));
    await waitFor(() => expect(screen.queryByTestId('drying-status-view')).not.toBeInTheDocument());
  });

  it('takes back an unconfirmed stop after a few seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await openPopover(user, 'Drying status');
      const stop = await screen.findByTestId('drying-status-stop');
      await user.click(stop);
      expect(stop.textContent).toBe('Confirm stop');

      await vi.advanceTimersByTimeAsync(4_100);
      expect(stop.textContent).toBe('Stop Drying');
      expect(stopCalls).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('Change opens the settings and leaves the cycle running', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    await user.click(await screen.findByTestId('drying-status-change'));
    const confirm = await screen.findByTestId('drying-start-confirm');
    await waitFor(() => expect(tempInput().value).toBe('55'));
    await waitFor(() => expect(confirm).toBeEnabled());
    expect(confirm.textContent).toBe('Restart with these settings');
    expect(stopCalls).toBe(0);
    // Restart is always now: no start time row.
    expect(screen.queryByRole('group', { name: 'Start time' })).not.toBeInTheDocument();

    // Closing from here keeps the cycle going.
    await user.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(stopCalls).toBe(0);
    expect(startCalls).toHaveLength(0);
  });

  it('Back and Escape return from Change to the running cycle; a second Escape closes', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');

    await user.click(await screen.findByTestId('drying-status-change'));
    await screen.findByTestId('drying-start-confirm');
    await user.click(screen.getByRole('button', { name: 'Back' }));
    expect(await screen.findByTestId('drying-status-view')).toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('dialog')));

    // From the keyboard: Change puts focus on the temperature, Escape back on Change.
    screen.getByTestId('drying-status-change').focus();
    await user.keyboard('{Enter}');
    await screen.findByTestId('drying-start-confirm');
    await waitFor(() => expect(document.activeElement).toBe(tempInput()));
    await user.keyboard('{Escape}');
    expect(await screen.findByTestId('drying-status-view')).toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('drying-status-change')));
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(stopCalls).toBe(0);
    expect(startCalls).toHaveLength(0);
  });

  it('Restart with these settings stops the running cycle, then starts the new one', async () => {
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');
    await user.click(await screen.findByTestId('drying-status-change'));
    await waitFor(() => expect(tempInput().value).toBe('55'));
    await user.clear(tempInput());
    await user.type(tempInput(), '50');
    await user.tab();

    const confirm = screen.getByTestId('drying-start-confirm');
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);

    await waitFor(() => expect(startCalls).toHaveLength(1));
    expect(stopCalls).toBe(1);
    expect(startCalls[0].get('temp')).toBe('50');
    expect(startCalls[0].get('duration')).toBe('8');
    await waitFor(() => expect(mockShowToast).toHaveBeenCalledWith('Drying command sent', 'success'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('says why when the restart cannot start, after the stop went through', async () => {
    server.use(
      http.post('/api/v1/printers/:id/drying/start', () => HttpResponse.json({ detail: 'AMS is busy' }, { status: 409 })),
    );
    const user = userEvent.setup();
    render(<PrintersPage />);
    await openPopover(user, 'Drying status');
    await user.click(await screen.findByTestId('drying-status-change'));
    const confirm = await screen.findByTestId('drying-start-confirm');
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);

    await waitFor(() => expect(mockShowToast).toHaveBeenCalledWith(expect.stringMatching(/AMS is busy/), 'error'));
    expect(stopCalls).toBe(1);
    // The popover stays, now offering a plain start: the old cycle is over.
    await waitFor(() => expect(screen.getByTestId('drying-start-confirm').textContent).toBe('Start Drying'));
  });

  /** The AMS after Stop: still cooling down (dry_status 3, dry_time 0) until `idle`. */
  function stopThenCool() {
    const phase = { stopped: false, idle: false, pollsAfterStop: 0 };
    server.use(
      http.get('/api/v1/printers/:id/status', () => {
        if (!phase.stopped) return HttpResponse.json(statusWith([drying]));
        phase.pollsAfterStop += 1;
        return HttpResponse.json(statusWith([phase.idle ? ams2Pro : { ...ams2Pro, dry_time: 0, dry_status: 3 }]));
      }),
      http.post('/api/v1/printers/:id/drying/stop', () => {
        stopCalls += 1;
        phase.stopped = true;
        return HttpResponse.json({ status: 'drying_stopped', ams_id: 0 });
      }),
    );
    return phase;
  }

  async function clickRestart(user: ReturnType<typeof userEvent.setup>) {
    await openPopover(user, 'Drying status');
    await user.click(await screen.findByTestId('drying-status-change'));
    const confirm = await screen.findByTestId('drying-start-confirm');
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await waitFor(() => expect(stopCalls).toBe(1));
  }

  it('Restart waits until the AMS reports the old cycle over before it starts the new one', async () => {
    const phase = stopThenCool();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await clickRestart(user);

      // Cooling down: polled, nothing started.
      await vi.advanceTimersByTimeAsync(3_000);
      expect(phase.pollsAfterStop).toBeGreaterThanOrEqual(3);
      expect(startCalls).toHaveLength(0);

      phase.idle = true;
      await vi.advanceTimersByTimeAsync(1_500);
      await waitFor(() => expect(startCalls).toHaveLength(1));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(screen.queryByTestId('drying-restart-error')).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('Restart starts nothing and says so when the AMS has not finished stopping after the wait', async () => {
    // The stop went out but the AMS still reports the cycle: the start
    // endpoint would take a new one, and its cooling would pass for the new
    // cycle having started.
    server.use(
      http.post('/api/v1/printers/:id/drying/stop', () => {
        stopCalls += 1;
        return HttpResponse.json({ status: 'drying_stopped', ams_id: 0 });
      }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await clickRestart(user);

      await vi.advanceTimersByTimeAsync(16_000);
      const error = await screen.findByTestId('drying-restart-error');
      expect(error).toHaveAttribute('role', 'alert');
      expect(error.textContent).toBe(
        'The AMS has not finished stopping the last cycle, so the new one was not started. Try again in a moment.',
      );
      expect(startCalls).toHaveLength(0);
      expect(mockShowToast).not.toHaveBeenCalledWith('Drying command sent', 'success');
      // Still the running cycle's settings, ready to try again.
      expect(screen.getByTestId('drying-start-confirm').textContent).toBe('Restart with these settings');
      expect(screen.getByTestId('drying-start-confirm')).toBeEnabled();
      // Back clears it.
      await user.click(screen.getByTestId('drying-change-back'));
      expect(await screen.findByTestId('drying-status-view')).toBeInTheDocument();
      expect(screen.queryByTestId('drying-restart-error')).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('Back and Escape do nothing while the restart runs', async () => {
    const phase = stopThenCool();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await clickRestart(user);

      // While it waits for the AMS: no way back to the status view's Stop.
      await vi.advanceTimersByTimeAsync(1_000);
      expect(screen.getByTestId('drying-start-confirm').textContent).toBe('Starting drying...');
      expect(screen.getByTestId('drying-change-back')).toBeDisabled();
      await user.keyboard('{Escape}');
      expect(screen.queryByTestId('drying-status-view')).not.toBeInTheDocument();
      expect(screen.getByRole('dialog')).toBeInTheDocument();

      phase.idle = true;
      await vi.advanceTimersByTimeAsync(1_500);
      await waitFor(() => expect(startCalls).toHaveLength(1));
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the status view once the cycle is over', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      render(<PrintersPage />);
      await openPopover(user, 'Drying status');
      expect(await screen.findByTestId('drying-status-view')).toBeInTheDocument();

      // The cycle ends at the printer; the card's 30 s poll brings dry_time 0.
      running = false;
      await vi.advanceTimersByTimeAsync(31_000);
      await waitFor(() => expect(screen.queryByTestId('drying-status-view')).not.toBeInTheDocument());
      expect(stopCalls).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});
