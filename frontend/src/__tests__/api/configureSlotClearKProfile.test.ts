/**
 * Configure AMS Slot's clear_k_profile (#3857) goes out only when asked for:
 * the backend removes the spool's stored K profile on it, so it must never be
 * sent as "false" or for a call that does not set it.
 */

import { describe, it, expect, beforeAll, afterEach, afterAll } from 'vitest';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { api } from '../../api/client';

let lastParams = new URLSearchParams();
const server = setupServer(
  http.post('*/printers/:id/slots/:ams/:tray/configure', ({ request }) => {
    lastParams = new URL(request.url).searchParams;
    return HttpResponse.json({ success: true, message: 'ok' });
  }),
);

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }));
afterEach(() => {
  server.resetHandlers();
  lastParams = new URLSearchParams();
});
afterAll(() => server.close());

const config = {
  tray_info_idx: 'GFA00',
  tray_type: 'PLA',
  tray_sub_brands: 'PLA Basic',
  tray_color: 'FFFFFFFF',
  nozzle_temp_min: 190,
  nozzle_temp_max: 230,
  cali_idx: -1,
  nozzle_diameter: '0.4',
};

describe('configureAmsSlot clear_k_profile', () => {
  it('sends it when the user cleared the K profile', async () => {
    await api.configureAmsSlot(1, 0, 0, { ...config, clear_k_profile: true });
    expect(lastParams.get('clear_k_profile')).toBe('true');
    expect(lastParams.get('cali_idx')).toBe('-1');
  });

  it('leaves it out otherwise', async () => {
    await api.configureAmsSlot(1, 0, 0, { ...config, clear_k_profile: false });
    expect(lastParams.has('clear_k_profile')).toBe(false);
    await api.configureAmsSlot(1, 0, 0, config);
    expect(lastParams.has('clear_k_profile')).toBe(false);
  });
});
