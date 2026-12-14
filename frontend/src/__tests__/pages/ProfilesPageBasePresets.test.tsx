/**
 * New Preset offers Bambu Studio's presets to inherit from (#3982).
 *
 * Bambu Cloud's preset list no longer returns Bambu's own presets, which left
 * the Base Preset dropdown empty. The dialog takes them from
 * /cloud/base-presets instead whenever the cloud lists none of a type.
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ProfilesPage } from '../../pages/ProfilesPage';
import { setAuthToken } from '../../api/client';

function preset(setting_id: string, name: string, type: string, is_custom = false) {
  return { setting_id, name, type, version: null, user_id: null, updated_time: null, is_custom };
}

const USER_PRESET = preset('PFUS-base-1', 'My PLA @BBL X1C', 'filament', true);
const CLOUD_BUILTIN = preset('GFSL99', 'Generic PLA @BBL X1C', 'filament');
const STUDIO = {
  filament: [preset('GFSA00', 'Bambu PLA Basic @BBL X1C', 'filament'), preset('GFSB00_07', 'Bambu ABS @BBL A1', 'filament')],
  process: [preset('GP004', '0.20mm Standard @BBL X1C', 'process')],
  printer: [preset('GM001', 'Bambu Lab X1 Carbon 0.4 nozzle', 'printer')],
};

let cloudFilaments: ReturnType<typeof preset>[];
let created: Record<string, unknown> | null;

beforeEach(() => {
  cloudFilaments = [USER_PRESET];
  created = null;
  server.use(
    http.get('*/api/v1/cloud/status', () =>
      HttpResponse.json({ is_authenticated: true, email: 'user@example.com', region: 'global' }),
    ),
    http.get('*/api/v1/printers/', () => HttpResponse.json([])),
    http.get('*/api/v1/settings/', () => HttpResponse.json({ preferred_slicer: 'bambu_studio' })),
    http.get('*/api/v1/cloud/settings', () =>
      HttpResponse.json({ filament: cloudFilaments, printer: [], process: [] }),
    ),
    http.get('*/api/v1/cloud/base-presets', () => HttpResponse.json(STUDIO)),
    http.get('*/api/v1/cloud/settings/:id', ({ params }) =>
      HttpResponse.json({ setting_id: params.id, name: String(params.id), base_id: '', setting: {} }),
    ),
    http.get('*/api/v1/cloud/fields/:type', () => HttpResponse.json({ version: '1', description: '', fields: [] })),
    http.post('*/api/v1/cloud/settings', async ({ request }) => {
      created = (await request.json()) as Record<string, unknown>;
      return HttpResponse.json({ setting_id: 'PFUS-new', name: created.name, base_id: created.base_id, setting: {} });
    }),
  );
});

afterEach(() => {
  setAuthToken(null);
});

async function openCreateModal(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole('button', { name: 'New Preset' }));
  await screen.findByText('Create New Preset');
}

const baseSelect = () => screen.getByText('Base Preset').parentElement!.querySelector('select')!;
const offered = () =>
  [...baseSelect().querySelectorAll('option')].map((o) => o.getAttribute('value')).filter((v) => v);

describe('ProfilesPage: base presets', () => {
  it("offers Bambu Studio's presets when the cloud lists none", async () => {
    const user = userEvent.setup();
    render(<ProfilesPage />);

    await openCreateModal(user);

    await waitFor(() => expect(offered()).toEqual(['GFSB00_07', 'GFSA00']));
  });

  it('offers the process presets for a process preset', async () => {
    const user = userEvent.setup();
    render(<ProfilesPage />);
    await openCreateModal(user);

    const typeSelect = screen.getByText('Base Preset').closest('div')!.parentElement!.querySelector('select')!;
    await user.selectOptions(typeSelect, 'print');

    await waitFor(() => expect(offered()).toEqual(['GP004']));
  });

  it("keeps to the cloud's own presets when it lists some", async () => {
    cloudFilaments = [USER_PRESET, CLOUD_BUILTIN];
    const user = userEvent.setup();
    render(<ProfilesPage />);

    await openCreateModal(user);

    await waitFor(() => expect(offered()).toEqual(['GFSL99']));
  });

  it('creates the preset with the setting_id and name of the one it inherits from', async () => {
    const user = userEvent.setup();
    render(<ProfilesPage />);
    await openCreateModal(user);
    await waitFor(() => expect(offered()).toContain('GFSA00'));

    await user.selectOptions(baseSelect(), 'GFSA00');
    await user.type(screen.getByPlaceholderText('My custom preset'), 'My Basic');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    await waitFor(() => expect(created).not.toBeNull());
    expect(created!.base_id).toBe('GFSA00');
    expect((created!.setting as Record<string, unknown>).inherits).toBe('Bambu PLA Basic @BBL X1C');
  });
});
