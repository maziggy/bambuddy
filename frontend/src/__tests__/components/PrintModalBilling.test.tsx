/**
 * Tests for billing-related PrintModal request payloads.
 */

import React from 'react';
import { BrowserRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, it, expect, vi, beforeEach } from 'vitest';

import { server } from '../mocks/server';
import { ThemeProvider } from '../../contexts/ThemeContext';

const mockShowToast = vi.fn();
const financeUser = {
  id: 1,
  username: 'finance-user',
  is_admin: false,
  permissions: ['cost_centers:read_own', 'printers:control'],
};
const mockUseAuth = {
  user: financeUser,
  authEnabled: true,
  loading: false,
  isAdmin: false,
  login: vi.fn(),
  loginWithToken: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
  hasPermission: vi.fn((permission: string) => permission === 'cost_centers:read_own' || permission === 'printers:control'),
  hasAnyPermission: vi.fn(() => true),
  canModify: vi.fn(() => true),
};

vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => mockUseAuth,
  };
});

vi.mock('../../contexts/ToastContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/ToastContext')>();
  return {
    ...actual,
    useToast: () => ({ showToast: mockShowToast }),
  };
});

import { PrintModal } from '../../components/PrintModal';

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
}

function renderWithProviders(ui: React.ReactElement) {
  const queryClient = createTestQueryClient();
  return render(
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ThemeProvider>{ui}</ThemeProvider>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

const mockPrinters = [
  { id: 1, name: 'X1 Carbon', model: 'X1C', ip_address: '192.168.1.100', enabled: true, is_active: true },
];

function costCenter(id: number, name: string, extra: Record<string, unknown> = {}) {
  return {
    id,
    name,
    is_private: false,
    owner_user_id: null,
    is_active: true,
    total_balance: 0,
    total_budget: null,
    monthly_budget: null,
    budget_mode: 'none',
    budget_limit: null,
    budget_used: null,
    budget_available: null,
    can_print: true,
    ...extra,
  };
}

const mockQueueItem = {
  id: 9,
  printer_id: 1,
  archive_id: 1,
  position: 1,
  scheduled_time: null,
  require_previous_success: false,
  auto_off_after: false,
  gcode_injection: false,
  manual_start: false,
  ams_mapping: null,
  plate_id: null,
  bed_levelling: true,
  flow_cali: false,
  vibration_cali: true,
  layer_inspect: false,
  timelapse: false,
  use_ams: true,
  status: 'pending',
  started_at: null,
  completed_at: null,
  error_message: null,
  created_at: '2024-01-01T00:00:00Z',
  archive_name: 'Billing Print',
  archive_thumbnail: null,
  printer_name: 'X1 Carbon',
  print_time_seconds: 3600,
  batch_id: null,
  batch_name: null,
  cost_center_id: 42,
  estimated_cost: 12.34,
};

describe('PrintModal billing payloads', () => {
  let patchBody: Record<string, unknown> | null;

  beforeEach(() => {
    vi.clearAllMocks();
    mockUseAuth.user = financeUser;
    patchBody = null;
    server.use(
      // This user may not read /settings: what the dialog needs comes from
      // /settings/ui-flags.
      http.get('/api/v1/settings/ui-flags', () => {
        return HttpResponse.json({
          currency: 'USD',
          default_filament_cost: 25,
          billing_enabled: true,
          default_bed_levelling: true,
          default_flow_cali: false,
          default_vibration_cali: true,
          default_layer_inspect: false,
          default_timelapse: false,
          stagger_group_size: 2,
          stagger_interval_minutes: 5,
          per_printer_mapping_expanded: false,
          date_format: 'system',
          time_format: 'system',
        });
      }),
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/printers/:id/status', () => {
        return HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] });
      }),
      http.get('/api/v1/archives/:id', () => {
        return HttpResponse.json({ id: 1, sliced_for_model: null });
      }),
      http.get('/api/v1/archives/:id/plates', () => {
        return HttpResponse.json({ is_multi_plate: false, plates: [] });
      }),
      http.get('/api/v1/archives/:id/filament-requirements', () => {
        return HttpResponse.json({ filaments: [] });
      }),
      http.get('/api/v1/finance/cost-centers/mine', () => {
        return HttpResponse.json([
          {
            id: 42,
            name: 'Lab',
            is_private: false,
            owner_user_id: null,
            is_active: true,
            total_balance: 0,
            total_budget: 100,
            monthly_budget: 100,
            budget_mode: 'monthly',
            budget_limit: 100,
            budget_used: 0,
            budget_available: 88,
            can_print: true,
          },
        ]);
      }),
      http.patch('/api/v1/queue/:id', async ({ request }) => {
        patchBody = await request.json() as Record<string, unknown>;
        return HttpResponse.json({ id: 9, status: 'pending' });
      })
    );
  });

  it('keeps the cost center when saving an edit-queue item', async () => {
    const user = userEvent.setup();

    renderWithProviders(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Billing Print"
        queueItem={mockQueueItem as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText('Lab')).not.toBeNull();
    });

    await user.click(screen.getByRole('button', { name: /save/i }));

    await waitFor(() => {
      expect(patchBody).not.toBeNull();
    });
    // Unchanged, so not sent: the server checks the editor's right to it only
    // when the job moves (#4026).
    expect(patchBody).not.toHaveProperty('cost_center_id');
  });

  // The editor's /mine has only their private center; the job is billed to
  // another one. Saving used to move the job to the editor's center (#4026).
  describe('an item on a center the editor may not use', () => {
    const itemOnWorkshop = { ...mockQueueItem, cost_center_id: 5, cost_center_name: 'Workshop' };

    beforeEach(() => {
      server.use(
        http.get('/api/v1/finance/cost-centers/mine', () => {
          return HttpResponse.json([costCenter(1, 'finance-user', { is_private: true, owner_user_id: 1 })]);
        }),
      );
    });

    function renderEdit() {
      renderWithProviders(
        <PrintModal
          mode="edit-queue-item"
          archiveId={1}
          archiveName="Billing Print"
          queueItem={itemOnWorkshop as never}
          onClose={vi.fn()}
          onSuccess={vi.fn()}
        />,
      );
    }

    it('shows the item\'s center and keeps it when saving', async () => {
      const user = userEvent.setup();
      renderEdit();

      expect(await screen.findByRole('option', { name: 'Workshop' })).not.toBeNull();
      await screen.findByRole('option', { name: /finance-user/ });
      expect((screen.getByLabelText('Cost center') as HTMLSelectElement).value).toBe('5');

      await user.click(screen.getByRole('button', { name: /save/i }));

      await waitFor(() => {
        expect(patchBody).not.toBeNull();
      });
      expect(patchBody).not.toHaveProperty('cost_center_id');
    });

    // The second printer is a new job, which the server refuses on a center
    // the editor may not bill: it used to save one and fail the other.
    it('does not add a job for a second printer on that center', async () => {
      const user = userEvent.setup();
      let added = 0;
      server.use(
        http.get('/api/v1/printers/', () =>
          HttpResponse.json([...mockPrinters, { ...mockPrinters[0], id: 2, name: 'X1 Second' }]),
        ),
        http.post('/api/v1/queue/', () => {
          added += 1;
          return HttpResponse.json({ id: 10, status: 'pending' });
        }),
      );
      renderEdit();

      await screen.findByRole('option', { name: /finance-user/ });
      const save = screen.getByRole('button', { name: /save/i }) as HTMLButtonElement;
      await waitFor(() => expect(save.disabled).toBe(false));
      await user.click(await screen.findByText('X1 Second'));

      expect(await screen.findByText(/You can't add jobs to Workshop/)).not.toBeNull();
      expect(save.disabled).toBe(true);

      await user.selectOptions(screen.getByLabelText('Cost center'), '1');
      expect(screen.queryByText(/You can't add jobs to Workshop/)).toBeNull();
      await waitFor(() => expect(save.disabled).toBe(false));
      await user.click(save);
      await waitFor(() => expect(added).toBe(1));
      expect(patchBody!.cost_center_id).toBe(1);
    });

    it('sends the center the user picks instead', async () => {
      const user = userEvent.setup();
      renderEdit();

      await screen.findByRole('option', { name: /finance-user/ });
      await user.selectOptions(screen.getByLabelText('Cost center'), '1');
      await user.click(screen.getByRole('button', { name: /save/i }));

      await waitFor(() => {
        expect(patchBody).not.toBeNull();
      });
      expect(patchBody!.cost_center_id).toBe(1);
    });
  });

  it('offers an admin every active center when editing', async () => {
    mockUseAuth.user = { ...financeUser, is_admin: true };
    server.use(
      http.get('/api/v1/finance/cost-centers', () => {
        return HttpResponse.json([
          costCenter(1, 'finance-user', { is_private: true, owner_user_id: 1 }),
          costCenter(7, 'someone-else', { is_private: true, owner_user_id: 2 }),
          costCenter(42, 'Lab'),
        ]);
      }),
    );

    renderWithProviders(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Billing Print"
        queueItem={mockQueueItem as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />,
    );

    expect(await screen.findByRole('option', { name: /someone-else/ })).not.toBeNull();
    expect((screen.getByLabelText('Cost center') as HTMLSelectElement).value).toBe('42');
  });

  // The full list holds everyone's private centers, so its first entry must not
  // become the job's center on its own.
  it('makes an admin without a private center choose one for a job that has none', async () => {
    const user = userEvent.setup();
    mockUseAuth.user = { ...financeUser, is_admin: true };
    server.use(
      http.get('/api/v1/finance/cost-centers', () => {
        return HttpResponse.json([
          costCenter(7, 'someone-else', { is_private: true, owner_user_id: 2 }),
          costCenter(42, 'Lab'),
        ]);
      }),
    );

    renderWithProviders(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Billing Print"
        queueItem={{ ...mockQueueItem, cost_center_id: null } as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />,
    );

    await screen.findByRole('option', { name: /someone-else/ });
    const select = screen.getByLabelText('Cost center') as HTMLSelectElement;
    expect(select.value).toBe('');
    expect(select.selectedOptions[0].textContent).toBe('Select cost center...');
    const save = screen.getByRole('button', { name: /save/i }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);

    await user.selectOptions(select, '42');
    await waitFor(() => expect(save.disabled).toBe(false));
    await user.click(save);
    await waitFor(() => expect(patchBody).not.toBeNull());
    expect(patchBody!.cost_center_id).toBe(42);
  });

  it('defaults to the admin\'s own private center for a job that has none', async () => {
    mockUseAuth.user = { ...financeUser, is_admin: true };
    server.use(
      http.get('/api/v1/finance/cost-centers', () => {
        return HttpResponse.json([
          costCenter(7, 'someone-else', { is_private: true, owner_user_id: 2 }),
          costCenter(1, 'finance-user', { is_private: true, owner_user_id: 1 }),
        ]);
      }),
    );

    renderWithProviders(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Billing Print"
        queueItem={{ ...mockQueueItem, cost_center_id: null } as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />,
    );

    await screen.findByRole('option', { name: /someone-else/ });
    await waitFor(() => expect((screen.getByLabelText('Cost center') as HTMLSelectElement).value).toBe('1'));
  });

  it('labels a cost center without a budget as unlimited', async () => {
    server.use(
      http.get('/api/v1/finance/cost-centers/mine', () => {
        return HttpResponse.json([
          {
            id: 42,
            name: 'Unlimited Lab',
            is_private: false,
            owner_user_id: null,
            is_active: true,
            total_balance: -25,
            total_budget: null,
            monthly_budget: null,
            budget_mode: 'none',
            budget_limit: null,
            budget_used: null,
            budget_available: null,
            can_print: true,
          },
        ]);
      }),
    );

    renderWithProviders(
      <PrintModal
        mode="edit-queue-item"
        archiveId={1}
        archiveName="Billing Print"
        queueItem={mockQueueItem as never}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
      />,
    );

    expect(await screen.findByText('Unlimited – no budget limit is set.')).not.toBeNull();
  });
});
