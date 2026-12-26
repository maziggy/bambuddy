/**
 * A preset file imported into New Preset keeps the base picked there, and
 * picking a base keeps what was imported (#4001).
 *
 * Preset files carry "inherits": "" (a 3dfilamentprofiles.com export does),
 * which replaced the picked base's name, while the dialog went on showing
 * "Inherits from" that base. Picking the base again, the way round it, reset
 * every value to the base's.
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ProfilesPage } from '../../pages/ProfilesPage';
import { setAuthToken } from '../../api/client';

function preset(setting_id: string, name: string, type: string, is_custom = false) {
  return { setting_id, name, type, version: null, user_id: null, updated_time: null, is_custom };
}

const BASE = preset('GFSA00', 'Bambu PLA Basic @BBL X1C', 'filament');
const PRESET_FILE = {
  type: 'filament',
  name: 'Geeetech PETG Black @X2D',
  inherits: '',
  from: 'User',
  nozzle_temperature: ['235'],
};

let created: Record<string, unknown> | null;

beforeEach(() => {
  created = null;
  server.use(
    http.get('*/api/v1/cloud/status', () =>
      HttpResponse.json({ is_authenticated: true, email: 'user@example.com', region: 'global' }),
    ),
    http.get('*/api/v1/printers/', () => HttpResponse.json([])),
    http.get('*/api/v1/settings/', () => HttpResponse.json({ preferred_slicer: 'bambu_studio' })),
    http.get('*/api/v1/cloud/settings', () => HttpResponse.json({ filament: [BASE], printer: [], process: [] })),
    http.get('*/api/v1/cloud/base-presets', () => HttpResponse.json({ filament: [], process: [], printer: [] })),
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

const baseSelect = () => screen.getByText('Base Preset').parentElement!.querySelector('select')!;
const fileInput = () => document.getElementById('file-import') as HTMLInputElement;
const jsonFile = (content: object) =>
  new File([JSON.stringify(content)], 'preset.json', { type: 'application/json' });

async function openWithBase(user: ReturnType<typeof userEvent.setup>) {
  render(<ProfilesPage />);
  await user.click(await screen.findByRole('button', { name: 'New Preset' }));
  await screen.findByText('Create New Preset');
  await waitFor(() => expect(baseSelect().querySelector('option[value="GFSA00"]')).not.toBeNull());
}

async function create(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByPlaceholderText('My custom preset'), 'My PETG');
  await user.click(screen.getByRole('button', { name: /^create$/i }));
  await waitFor(() => expect(created).not.toBeNull());
  return created!.setting as Record<string, unknown>;
}

describe('ProfilesPage: importing a preset file', () => {
  it("keeps the picked base over the file's empty inherits", async () => {
    const user = userEvent.setup();
    await openWithBase(user);
    await user.selectOptions(baseSelect(), 'GFSA00');

    await user.upload(fileInput(), jsonFile(PRESET_FILE));
    await screen.findByText('Settings imported from file');

    const setting = await create(user);
    expect(setting.inherits).toBe('Bambu PLA Basic @BBL X1C');
    expect(setting.nozzle_temperature).toEqual(['235']);
  });

  it('keeps a parent the file names itself', async () => {
    const user = userEvent.setup();
    await openWithBase(user);
    await user.selectOptions(baseSelect(), 'GFSA00');

    await user.upload(fileInput(), jsonFile({ ...PRESET_FILE, inherits: 'Generic PETG @BBL X2D' }));
    await screen.findByText('Settings imported from file');

    expect((await create(user)).inherits).toBe('Generic PETG @BBL X2D');
  });

  it("keeps the picked base over a pasted file's empty inherits", async () => {
    const user = userEvent.setup();
    await openWithBase(user);
    await user.selectOptions(baseSelect(), 'GFSA00');

    await user.click(screen.getByRole('button', { name: 'JSON' }));
    fireEvent.change(document.querySelector('textarea')!, { target: { value: JSON.stringify(PRESET_FILE) } });

    expect((await create(user)).inherits).toBe('Bambu PLA Basic @BBL X1C');
  });

  it('keeps the imported values when the base is picked afterwards', async () => {
    const user = userEvent.setup();
    await openWithBase(user);

    await user.upload(fileInput(), jsonFile(PRESET_FILE));
    await screen.findByText('Settings imported from file');
    await user.selectOptions(baseSelect(), 'GFSA00');

    const setting = await create(user);
    expect(setting.nozzle_temperature).toEqual(['235']);
    expect(setting.inherits).toBe('Bambu PLA Basic @BBL X1C');
  });

  it('shows an uploaded file in the JSON tab', async () => {
    const user = userEvent.setup();
    await openWithBase(user);
    await user.click(screen.getByRole('button', { name: 'JSON' }));

    await user.upload(fileInput(), jsonFile(PRESET_FILE));
    await screen.findByText('Settings imported from file');

    expect(document.querySelector('textarea')!.value).toContain('"nozzle_temperature"');
  });
});
