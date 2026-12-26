/**
 * The printer card's "More" menu stays on screen (#4025).
 *
 * It opened upward inside the card, so for a card in the first row of a short
 * window (an offline card on size S opens as a short card there) its top ran
 * past the page and Edit could not be reached. It is now drawn at
 * `position: fixed` in a portal: above the button when it fits, below when it
 * does not, and pinned to the window when neither side has room.
 *
 * jsdom has no layout, so the button's place and the menu's size are given.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => ({
      user: { id: 1, username: 'admin', permissions: [] },
      authEnabled: false,
      loading: false,
      isAdmin: true,
      login: vi.fn(),
      loginWithToken: vi.fn(),
      logout: vi.fn(),
      refreshAuth: vi.fn(),
      hasPermission: () => true,
      hasAnyPermission: () => true,
      canModify: () => true,
    }),
  };
});

import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';

const MENU_HEIGHT = 280;
const MENU_WIDTH = 192;

const printer = {
  id: 1,
  name: 'Office A1',
  ip_address: '192.0.2.11',
  serial_number: '03900A000000001',
  access_code: '12345678',
  model: 'A1',
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

let buttonTop = 0;
const originalHeight = window.innerHeight;

function place(top: number, windowHeight = 768) {
  buttonTop = top;
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: windowHeight });
}

beforeEach(() => {
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: false, state: 'unknown' })),
  );
  // The button's wrapper is the div holding the card's More button.
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const holdsMore = this.tagName === 'DIV' && /more/i.test(this.querySelector(':scope > button')?.title ?? '');
    const top = holdsMore ? buttonTop : 0;
    const height = holdsMore ? 32 : 0;
    return { top, bottom: top + height, left: 40, right: 72, width: 32, height, x: 40, y: top, toJSON: () => ({}) } as DOMRect;
  });
  const isMenu = (el: HTMLElement) => el.dataset.testid === 'printer-actions-menu';
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
    return isMenu(this) ? MENU_HEIGHT : 0;
  });
  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return isMenu(this) ? MENU_WIDTH : 0;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: originalHeight });
});

const moreButton = async () => (await screen.findAllByTitle(/more/i)).find((el) => el.tagName === 'BUTTON')!;

async function openMenu(user: ReturnType<typeof userEvent.setup>) {
  render(<PrintersPage />);
  await screen.findByText('Office A1');
  await user.click(await moreButton());
  const menu = await screen.findByTestId('printer-actions-menu');
  await waitFor(() => expect(menu.style.visibility).toBe('visible'));
  return menu;
}

describe('printer card More menu (#4025)', () => {
  it('opens below the button when there is no room above, outside the card', async () => {
    place(60);
    const menu = await openMenu(userEvent.setup());

    expect(menu.style.top).toBe('100px');
    expect(menu.style.left).toBe('40px');
    expect(menu.parentElement).toBe(document.body);
  });

  it('opens above the button when it fits', async () => {
    place(600);
    const menu = await openMenu(userEvent.setup());

    expect(menu.style.top).toBe(`${600 - 8 - MENU_HEIGHT}px`);
    expect(menu.style.maxHeight).toBe('');
  });

  it('is pinned to the window and scrolls when neither side has room', async () => {
    place(224, 483);
    const menu = await openMenu(userEvent.setup());

    expect(menu.style.top).toBe('8px');
    expect(menu.style.maxHeight).toBe('467px');
  });

  it('Edit opens the edit dialog', async () => {
    place(60);
    const user = userEvent.setup();
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'Edit' }));

    expect(await screen.findByDisplayValue('192.0.2.11')).toBeInTheDocument();
    expect(screen.queryByTestId('printer-actions-menu')).not.toBeInTheDocument();
  });

  it('closes on a click outside and when the page scrolls', async () => {
    place(60);
    const user = userEvent.setup();
    await openMenu(user);

    await user.click(document.body);
    await waitFor(() => expect(screen.queryByTestId('printer-actions-menu')).not.toBeInTheDocument());

    await user.click(await moreButton());
    await screen.findByTestId('printer-actions-menu');
    fireEvent.scroll(window);
    await waitFor(() => expect(screen.queryByTestId('printer-actions-menu')).not.toBeInTheDocument());
  });
});
