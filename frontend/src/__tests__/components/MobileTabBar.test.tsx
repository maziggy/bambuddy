import { describe, expect, it, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import React from 'react';
import { MemoryRouter } from 'react-router';
import { Printer, BarChart3, ListOrdered, Wrench, type LucideIcon } from 'lucide-react';
import { MobileTabBar } from '../../components/MobileTabBar';
import { selectMobileTabItems, type MobileTabItem } from '../../utils/mobileTabBar';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key,
    i18n: { resolvedLanguage: 'en' },
  }),
}));

const items: MobileTabItem[] = [
  { id: 'dashboard', to: '/dashboard', icon: BarChart3, labelKey: 'printops.nav.dashboard', defaultLabel: 'Dashboard' },
  { id: 'printers', to: '/printers', icon: Printer, labelKey: 'nav.printers' },
  { id: 'queue', to: '/queue', icon: ListOrdered, labelKey: 'nav.queue' },
];

function item(id: string, to: string, icon: LucideIcon, labelKey: string): MobileTabItem {
  return { id, to, icon, labelKey };
}

describe('selectMobileTabItems', () => {
  const navItems = new Map<string, MobileTabItem>([
    ['dashboard', item('dashboard', '/dashboard', BarChart3, 'printops.nav.dashboard')],
    ['printers', item('printers', '/printers', Printer, 'nav.printers')],
    ['queue', item('queue', '/queue', ListOrdered, 'nav.queue')],
    ['maintenance', item('maintenance', '/maintenance', Wrench, 'nav.maintenance')],
  ]);

  it('returns the curated destinations in sidebar order', () => {
    const ordered = ['printers', 'queue', 'maintenance', 'dashboard'];
    expect(selectMobileTabItems(ordered, navItems).map((i) => i.id)).toEqual(['printers', 'queue', 'dashboard']);
  });

  it('drops tabs the user has no permission for (absent from the sidebar list)', () => {
    const ordered = ['dashboard', 'printers'];
    expect(selectMobileTabItems(ordered, navItems).map((i) => i.id)).toEqual(['dashboard', 'printers']);
  });

  it('yields nothing when none of the destinations are visible', () => {
    expect(selectMobileTabItems(['projects'], navItems)).toEqual([]);
  });
});

describe('MobileTabBar', () => {
  afterEach(() => cleanup());

  it('renders one tab per item plus the more button and reports "more"', () => {
    const onMore = vi.fn();
    render(
      <MemoryRouter initialEntries={['/printers']}>
        <MobileTabBar items={items} moreLabel="More" onMore={onMore} />
      </MemoryRouter>,
    );

    expect(screen.getByRole('link', { name: /Dashboard/ })).toBeVisible();
    expect(screen.getByRole('link', { name: /nav.queue/ })).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    expect(onMore).toHaveBeenCalledOnce();
  });

  it('marks the active route', () => {
    render(
      <MemoryRouter initialEntries={['/printers']}>
        <MobileTabBar items={items} moreLabel="More" onMore={() => {}} />
      </MemoryRouter>,
    );
    const active = screen.getByRole('link', { name: /nav.printers/ }).className;
    const inactive = screen.getByRole('link', { name: /nav.queue/ }).className;
    expect(active).toContain('text-bambu-green');
    expect(inactive).not.toContain('text-bambu-green');
  });

  it('renders nothing without items', () => {
    const { container } = render(
      <MemoryRouter>
        <MobileTabBar items={[]} moreLabel="More" onMore={() => {}} />
      </MemoryRouter>,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
