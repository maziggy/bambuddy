/**
 * #1706: a new session lifetime only reaches tokens issued after it, so the
 * Session Policy card says so once the value differs from the one the page
 * opened with.
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { setAuthToken } from '../../api/client';
import { SettingsPage } from '../../pages/SettingsPage';

const NOTICE = 'Applies from your next sign-in. Sign out and back in to use it now.';
let savedHours: unknown[];

beforeEach(() => {
  savedHours = [];
  setAuthToken('test-token', 'session');
  server.use(
    http.get('*/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
    http.get('*/api/v1/auth/me', () =>
      HttpResponse.json({
        id: 1, username: 'admin', email: null, role: 'admin', is_admin: true, is_active: true,
        auth_source: 'local', groups: [], created_at: '2026-01-01T00:00:00Z',
        permissions: ['settings:read', 'settings:update', 'users:read'],
      }),
    ),
    http.get('*/api/v1/users/', () => HttpResponse.json([])),
    http.get('*/api/v1/groups/', () => HttpResponse.json([])),
    http.put('*/api/v1/settings/', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      if ('session_max_hours' in body) savedHours.push(body.session_max_hours);
      return HttpResponse.json(body);
    }),
  );
});

afterEach(() => {
  window.history.replaceState({}, '', '/');
});

async function openCard(): Promise<HTMLElement> {
  window.history.replaceState({}, '', '/settings?tab=users');
  render(<SettingsPage />);
  await waitFor(() => expect(document.getElementById('card-session-policy')).not.toBeNull());
  return document.getElementById('card-session-policy') as HTMLElement;
}

describe('Session Policy card', () => {
  it('says nothing while the value is the one the page opened with', async () => {
    const card = await openCard();
    await within(card).findByRole('button', { name: '7 days' });
    expect(within(card).queryByText(NOTICE)).toBeNull();
  });

  it('says a new value applies from the next sign-in', async () => {
    const user = userEvent.setup();
    const card = await openCard();
    await user.click(await within(card).findByRole('button', { name: '30 days' }));
    expect(await within(card).findByText(NOTICE)).toBeInTheDocument();
  });

  it('keeps saying it after the value is saved', async () => {
    const user = userEvent.setup();
    const card = await openCard();
    const thirtyDays = await within(card).findByRole('button', { name: '30 days' });
    // The page only autosaves edits made after its first 100 ms.
    await new Promise((resolve) => setTimeout(resolve, 200));
    await user.click(thirtyDays);
    await waitFor(() => expect(savedHours).toContain(720), { timeout: 5000 });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(within(card).getByText(NOTICE)).toBeInTheDocument();
  });

  it('drops the note when the value goes back', async () => {
    const user = userEvent.setup();
    const card = await openCard();
    await user.click(await within(card).findByRole('button', { name: '7 days' }));
    await within(card).findByText(NOTICE);
    await user.click(within(card).getByRole('button', { name: '24 hours' }));
    await waitFor(() => expect(within(card).queryByText(NOTICE)).toBeNull());
  });
});
