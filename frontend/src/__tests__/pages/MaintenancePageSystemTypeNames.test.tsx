/**
 * The Maintenance page shows a default task in the UI language (#4052).
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { MaintenancePage } from '../../pages/MaintenancePage';
import { server } from '../mocks/server';
import i18n from '../../i18n';

const item = (id: number, name: string) => ({
  id,
  printer_id: 1,
  printer_name: 'X1 Carbon',
  printer_model: 'X1C',
  maintenance_type_id: id,
  maintenance_type_name: name,
  maintenance_type_icon: null,
  maintenance_type_wiki_url: null,
  enabled: true,
  interval_hours: 100,
  interval_type: 'hours',
  current_hours: 10,
  hours_since_maintenance: 10,
  hours_until_due: 90,
  days_since_maintenance: null,
  days_until_due: null,
  last_performed_at: null,
  is_due: false,
  is_warning: false,
});

describe('Maintenance page task names', () => {
  beforeEach(async () => {
    await i18n.loadLanguages('de');
    await i18n.changeLanguage('de');
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'X1 Carbon', model: 'X1C' }])),
      http.get('/api/v1/maintenance/types', () =>
        HttpResponse.json([
          { id: 1, name: 'Clean Build Plate', default_interval_hours: 100, interval_type: 'hours', is_system: true },
          { id: 2, name: 'Wipe the enclosure', default_interval_hours: 100, interval_type: 'hours', is_system: false },
        ]),
      ),
      http.get('/api/v1/maintenance/overview', () =>
        HttpResponse.json([
          {
            printer_id: 1,
            printer_name: 'X1 Carbon',
            printer_model: 'X1C',
            total_print_hours: 10,
            due_count: 0,
            warning_count: 0,
            maintenance_items: [item(1, 'Clean Build Plate'), item(2, 'Wipe the enclosure')],
          },
        ]),
      ),
    );
  });

  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it('translates a default task and keeps a custom one', async () => {
    render(<MaintenancePage />);
    fireEvent.click(await screen.findByText('Ausklappen'));

    expect((await screen.findAllByText('Druckplatte reinigen')).length).toBeGreaterThan(0);
    expect(screen.queryByText('Clean Build Plate')).toBeNull();
    expect(screen.getAllByText('Wipe the enclosure').length).toBeGreaterThan(0);
  });
});
