/**
 * Show/hide on the login page's password fields (#4003).
 *
 * On a phone a mistyped password could only be retyped blind, and every failed
 * attempt counts toward the login lockout. The toggle must not submit the form,
 * and a shown password must not stay on screen after a failed login.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { LoginPage } from '../../pages/LoginPage';
import { server } from '../mocks/server';

vi.mock('react-router-dom', async (importActual) => {
  const actual = await importActual<typeof import('react-router-dom')>();
  return { ...actual, useNavigate: () => vi.fn() };
});

describe('login password toggle (#4003)', () => {
  let loginCalls = 0;

  beforeEach(() => {
    loginCalls = 0;
    server.use(
      http.get('/api/v1/auth/status', () => HttpResponse.json({ auth_enabled: true, requires_setup: false })),
      http.post('/api/v1/auth/login', () => {
        loginCalls += 1;
        return HttpResponse.json({ detail: 'Incorrect username or password' }, { status: 401 });
      }),
    );
  });

  afterEach(() => {
    window.location.hash = '';
  });

  it('shows and hides the login password without submitting', async () => {
    const user = userEvent.setup();
    render(<LoginPage />);
    const field = (await screen.findByLabelText(/^Password$/i)) as HTMLInputElement;
    await user.type(field, 'secret');

    expect(field.type).toBe('password');
    expect(field.autocomplete).toBe('current-password');

    await user.click(screen.getByRole('button', { name: 'Show password' }));
    expect(field.type).toBe('text');
    expect(field.value).toBe('secret');
    const hide = screen.getByRole('button', { name: 'Hide password' });
    expect(hide).toHaveAttribute('aria-pressed', 'true');

    await user.click(hide);
    expect(field.type).toBe('password');
    expect(loginCalls).toBe(0);
  });

  it('hides the password again after a failed login', async () => {
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.type(await screen.findByLabelText(/Username/i), 'someone');
    const field = screen.getByLabelText(/^Password$/i) as HTMLInputElement;
    await user.type(field, 'wrong');
    await user.click(screen.getByRole('button', { name: 'Show password' }));
    expect(field.type).toBe('text');

    await user.click(screen.getByRole('button', { name: /Sign in/i }));

    await waitFor(() => expect(loginCalls).toBe(1));
    await waitFor(() => expect(field.type).toBe('password'));
    expect(screen.getByRole('button', { name: 'Show password' })).toBeInTheDocument();
  });

  it('gives both reset-password fields a toggle', async () => {
    window.location.hash = '#reset_token=abc';
    const user = userEvent.setup();
    render(<LoginPage />);
    const fresh = (await screen.findByLabelText(/^New password$/i)) as HTMLInputElement;
    const confirm = screen.getByLabelText(/^Confirm password$/i) as HTMLInputElement;
    expect(fresh.type).toBe('password');
    expect(confirm.type).toBe('password');
    expect(fresh.autocomplete).toBe('new-password');

    const toggles = screen.getAllByRole('button', { name: 'Show password' });
    expect(toggles).toHaveLength(2);
    await user.click(toggles[0]);

    expect(fresh.type).toBe('text');
    expect(confirm.type).toBe('text');
  });
});
