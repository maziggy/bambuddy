import { describe, it, expect, afterEach, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { AddNotificationModal } from '../../components/AddNotificationModal';
import { NotificationProviderCard } from '../../components/NotificationProviderCard';
import type { NotificationProvider } from '../../api/client';

afterEach(() => {
  server.resetHandlers();
  vi.restoreAllMocks();
});

function buildProvider(overrides: Partial<NotificationProvider> = {}): NotificationProvider {
  return {
    id: 1,
    name: 'Test Provider',
    provider_type: 'ntfy',
    enabled: true,
    config: { server: 'https://ntfy.sh', topic: 'bambuddy' },
    attach_photo: true,
    photo_skip_events: [],
    on_billing_charge_failed: true,
    on_ai_failure_detection: false,
    on_ams_drying_suspended: true,
    on_plate_clear_required: false,
    on_print_confirm_request: true,
    telegram_verdict_mode: 'buttons',
    on_ha_sensor_alert: false,
    on_location_ha_sensor_alert: false,
    on_print_pause_upcoming: false,
    on_app_message: false,
    on_print_start: false,
    on_print_complete: false,
    on_print_failed: false,
    on_print_stopped: false,
    on_print_progress: false,
    on_print_missing_spool_assignment: false,
    on_printer_offline: false,
    on_printer_error: false,
    on_ams_drying_complete: false,
    on_filament_low: false,
    on_maintenance_due: false,
    on_ams_humidity_high: false,
    on_ams_temperature_high: false,
    on_ams_ht_humidity_high: false,
    on_ams_ht_temperature_high: false,
    on_plate_not_empty: false,
    on_bed_cooled: false,
    on_first_layer_complete: false,
    on_queue_job_added: false,
    on_queue_job_assigned: false,
    on_queue_job_started: false,
    on_queue_job_waiting: false,
    on_queue_job_skipped: false,
    on_queue_job_failed: false,
    on_queue_completed: false,
    on_stock_reorder_alert: false,
    on_stock_break_alert: false,
    quiet_hours_enabled: false,
    quiet_hours_start: null,
    quiet_hours_end: null,
    daily_digest_enabled: false,
    daily_digest_time: null,
    printer_id: null,
    last_success: null,
    last_error: null,
    last_error_at: null,
    created_at: '2026-06-22T00:00:00Z',
    updated_at: '2026-06-22T00:00:00Z',
    ...overrides,
  };
}

describe('NotificationProviderCard — AMS Drying Complete badge', () => {
  it('renders the badge when on_ams_drying_complete is true', async () => {
    render(
      <NotificationProviderCard
        provider={buildProvider({ on_ams_drying_complete: true })}
        onEdit={vi.fn()}
      />,
    );
    expect(await screen.findByText('AMS Drying Complete')).toBeInTheDocument();
  });

  it('omits the badge when on_ams_drying_complete is false', async () => {
    render(<NotificationProviderCard provider={buildProvider()} onEdit={vi.fn()} />);
    await screen.findByText('Test Provider');
    expect(screen.queryByText('AMS Drying Complete')).not.toBeInTheDocument();
  });
});

describe('NotificationProviderCard — AMS Drying Complete toggle', () => {
  it('renders the toggle in the expanded settings panel', async () => {
    const user = userEvent.setup();
    render(<NotificationProviderCard provider={buildProvider()} onEdit={vi.fn()} />);

    await user.click(await screen.findByText(/event settings/i));

    expect(await screen.findByText('AMS Drying Complete')).toBeInTheDocument();
  });

  it('PATCHes only the completion toggle when enabled', async () => {
    let captured: Record<string, unknown> | null = null;
    server.use(
      http.patch('*/api/v1/notifications/1', async ({ request }) => {
        captured = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(buildProvider({ on_ams_drying_complete: true }));
      }),
    );

    const user = userEvent.setup();
    render(<NotificationProviderCard provider={buildProvider()} onEdit={vi.fn()} />);

    await user.click(await screen.findByText(/event settings/i));

    // The toggle label "AMS Drying Complete" is unique to this row.
    const label = await screen.findByText('AMS Drying Complete');
    const row = label.closest('div.flex')!;
    const toggle = within(row).getByRole('switch');
    await user.click(toggle);

    await waitFor(() => expect(captured).not.toBeNull());
    expect(captured).toMatchObject({ on_ams_drying_complete: true });
    // This event must not change another provider preference.
    expect(captured).not.toHaveProperty('on_printer_error');
  });
});

describe('AddNotificationModal — AMS drying completion', () => {
  it('defaults off and sends the selected value on creation', async () => {
    let captured: Record<string, unknown> | null = null;
    server.use(
      http.post('*/api/v1/notifications', async ({ request }) => {
        captured = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(buildProvider({ on_ams_drying_complete: true }));
      }),
    );
    const user = userEvent.setup();
    render(<AddNotificationModal onClose={vi.fn()} />);
    const row = (await screen.findAllByText('AMS Drying Complete'))[0].closest('div.flex')!;
    const toggle = within(row).getByRole('switch');
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    await user.click(toggle);
    await user.type(screen.getByPlaceholderText('My Notifications'), 'My email');
    await user.type(screen.getByPlaceholderText('smtp.gmail.com'), 'mail.example.com');
    await user.type(screen.getAllByPlaceholderText('your@email.com')[1], 'sender@example.com');
    await user.type(screen.getByPlaceholderText('recipient@email.com'), 'receiver@example.com');
    await user.click(screen.getByRole('button', { name: /^add$/i }));
    await waitFor(() => expect(captured).toMatchObject({ on_ams_drying_complete: true }));
  });

  it('loads the existing completion preference when editing', async () => {
    render(<AddNotificationModal provider={buildProvider({ on_ams_drying_complete: true })} onClose={vi.fn()} />);
    const row = (await screen.findAllByText('AMS Drying Complete'))[0].closest('div.flex')!;
    expect(within(row).getByRole('switch')).toHaveAttribute('aria-checked', 'true');
  });
});
