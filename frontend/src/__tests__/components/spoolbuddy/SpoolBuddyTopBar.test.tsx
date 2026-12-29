/**
 * Tests for SpoolBuddyTopBar component:
 * - Renders the logo image
 * - Renders the printer selector
 * - Shows backend status indicator
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { api } from '../../../api/client';
import { SpoolBuddyTopBar } from '../../../components/spoolbuddy/SpoolBuddyTopBar';

// The kiosk runs signed in; these tests render it without the auth provider.
vi.mock('../../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../contexts/AuthContext')>();
  return { ...actual, useAuth: () => ({ hasPermission: () => true }) };
});

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (_key: string, fallback: string) => fallback,
    i18n: { language: 'en', changeLanguage: vi.fn() },
  }),
}));

vi.mock('../../../api/client', () => ({
  api: {
    getPrinters: vi.fn().mockResolvedValue([]),
    getPrinterStatus: vi.fn().mockResolvedValue({ connected: false }),
    getSettings: vi.fn().mockResolvedValue({ time_format: 'system' }),
    getSpoolmanSettings: vi.fn().mockResolvedValue({ spoolman_enabled: 'false', spoolman_url: '' }),
    getAssignments: vi.fn().mockResolvedValue([]),
    getSpoolmanSlotAssignments: vi.fn().mockResolvedValue([]),
  },
}));

vi.mock('../../../utils/date', () => ({
  formatTimeOnly: () => '12:00',
}));

vi.mock('lucide-react', () => ({
  WifiOff: (props: Record<string, unknown>) => <span data-testid="wifi-off" {...props} />,
}));

function renderTopBar(deviceOnline = false, { selectedPrinterId = null as number | null, onPrinterChange = vi.fn() } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <SpoolBuddyTopBar
        selectedPrinterId={selectedPrinterId}
        onPrinterChange={onPrinterChange}
        deviceOnline={deviceOnline}
      />
    </QueryClientProvider>
  );
}

describe('SpoolBuddyTopBar', () => {
  it('renders the logo image', () => {
    renderTopBar();
    const img = screen.getByAltText('SpoolBuddy');
    expect(img).toBeDefined();
    expect(img.getAttribute('src')).toBe('/img/spoolbuddy_logo_dark_small.png');
  });

  it('renders the printer selector', () => {
    renderTopBar();
    // Select element with "No printers online" fallback
    const select = screen.getByRole('combobox');
    expect(select).toBeDefined();
  });

  it('shows offline status when device is offline', () => {
    renderTopBar(false);
    expect(screen.getByText('Offline')).toBeDefined();
    expect(screen.getByTestId('wifi-off')).toBeDefined();
  });

  it('shows backend status when device is online', () => {
    renderTopBar(true);
    expect(screen.getByText('Backend')).toBeDefined();
  });

  it('shows clock time', () => {
    renderTopBar();
    expect(screen.getByText('12:00')).toBeDefined();
  });

  describe('printer at start (#4098)', () => {
    const setup = ({ online, spoolman = false }: { online: number[]; spoolman?: boolean }) => {
      vi.mocked(api.getPrinters).mockResolvedValue([1, 2, 3].map((id) => ({ id, name: `P${id}` })) as never);
      vi.mocked(api.getPrinterStatus).mockImplementation(async (id) => ({ connected: online.includes(id) }) as never);
      vi.mocked(api.getSpoolmanSettings).mockResolvedValue({
        spoolman_enabled: String(spoolman), spoolman_url: 'http://spoolman',
      } as never);
      // The unused inventory's rows point to another printer.
      const times: [number, string][] = [[1, '2026-12-01T10:00:00'], [3, '2026-12-03T10:00:00'], [2, '2026-12-02T10:00:00']];
      vi.mocked(api.getAssignments).mockResolvedValue((spoolman ? [[1, '2027-01-01']] : times)
        .map(([printer_id, created_at]) => ({ printer_id, created_at })) as never);
      vi.mocked(api.getSpoolmanSlotAssignments).mockResolvedValue((spoolman ? times : [[1, '2027-01-01']])
        .map(([printer_id, assigned_at]) => ({ printer_id, assigned_at })) as never);
      const onPrinterChange = vi.fn();
      return onPrinterChange;
    };

    it.each([false, true])('is the one a spool was last assigned on (Spoolman: %s)', async (spoolman) => {
      const onPrinterChange = setup({ online: [1, 2, 3], spoolman });
      renderTopBar(true, { onPrinterChange });
      await waitFor(() => expect(onPrinterChange).toHaveBeenCalled());
      expect(onPrinterChange.mock.calls[0]).toEqual([3]);
    });

    it('leaves out printers that are off', async () => {
      const onPrinterChange = setup({ online: [1, 2] });
      renderTopBar(true, { onPrinterChange });
      await waitFor(() => expect(onPrinterChange).toHaveBeenCalled());
      expect(onPrinterChange.mock.calls[0]).toEqual([2]);
    });

    it('is the first one online without assignments, also when they cannot be read', async () => {
      const onPrinterChange = setup({ online: [2, 3] });
      vi.mocked(api.getAssignments).mockRejectedValue(new Error('no'));
      renderTopBar(true, { onPrinterChange });
      await waitFor(() => expect(onPrinterChange).toHaveBeenCalled());
      expect(onPrinterChange.mock.calls[0]).toEqual([2]);
    });

    it('is not used later: a selected printer that goes off makes way for the first one online', async () => {
      const onPrinterChange = setup({ online: [1, 3] });
      renderTopBar(true, { selectedPrinterId: 2, onPrinterChange });
      await waitFor(() => expect(onPrinterChange).toHaveBeenCalled());
      expect(onPrinterChange.mock.calls[0]).toEqual([1]);
    });
  });
});
