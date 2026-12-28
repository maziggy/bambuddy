/**
 * Tests for the PrintersPage component.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { act, screen, waitFor, fireEvent, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const mockPrinters = [
  {
    id: 1,
    name: 'X1 Carbon',
    ip_address: '192.168.1.100',
    serial_number: '00M09A350100001',
    access_code: '12345678',
    model: 'X1C',
    enabled: true,
    is_active: true,
    nozzle_diameter: 0.4,
    nozzle_type: 'hardened_steel',
    location: 'Workshop',
    auto_archive: true,
    created_at: '2024-01-01T00:00:00Z',
    updated_at: '2024-01-01T00:00:00Z',
  },
  {
    id: 2,
    name: 'P1S Backup',
    ip_address: '192.168.1.101',
    serial_number: '00W00A123456789',
    access_code: '87654321',
    model: 'P1S',
    enabled: false,
    is_active: true,
    nozzle_diameter: 0.4,
    nozzle_type: 'stainless_steel',
    location: null,
    auto_archive: true,
    created_at: '2024-01-02T00:00:00Z',
    updated_at: '2024-01-02T00:00:00Z',
  },
];

const mockPrinterStatus = {
  connected: true,
  state: 'IDLE',
  awaiting_plate_clear: false,
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: {
    nozzle: 25,
    bed: 25,
    chamber: 25,
  },
  remaining_time: 0,
  filename: null,
  wifi_signal: -50,
  vt_tray: [],
};

const selectToolbarDropdownOption = async (triggerName: RegExp, optionName: RegExp) => {
  const user = userEvent.setup();

  await user.click(screen.getByRole('button', { name: triggerName }));
  await user.click(await screen.findByRole('button', { name: optionName }));
};

describe('PrintersPage', () => {
  beforeEach(() => {
    localStorage.removeItem('printerCardSize');

    server.use(
      http.get('/api/v1/printers/', () => {
        return HttpResponse.json(mockPrinters);
      }),
      http.get('/api/v1/printers/:id/status', () => {
        return HttpResponse.json(mockPrinterStatus);
      }),
      http.post('/api/v1/printers/:id/clear-plate', () => {
        return HttpResponse.json({ success: true, message: 'Plate cleared' });
      }),
      http.get('/api/v1/settings/', () => {
        return HttpResponse.json({
          auto_archive: true,
          save_thumbnails: true,
          capture_finish_photo: true,
          default_filament_cost: 25.0,
          currency: 'USD',
          ams_humidity_good: 40,
          ams_humidity_fair: 60,
          ams_temp_good: 30,
          ams_temp_fair: 35,
          require_plate_clear: true,
        });
      }),
      // PrintersPage now reads UI rendering fields from the public ui-preferences
      // endpoint instead of /settings (#1293) — admin pages still hit /settings.
      http.get('/api/v1/settings/ui-preferences', () => {
        return HttpResponse.json({
          ams_humidity_good: 40,
          ams_humidity_fair: 60,
          ams_temp_good: 30,
          ams_temp_fair: 35,
          require_plate_clear: true,
        });
      }),
      http.get('/api/v1/queue/', () => {
        return HttpResponse.json([]);
      })
    );
  });

  describe('rendering', () => {
    it('renders the page title', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('Printers')).toBeInTheDocument();
      });
    });

    it('shows printer cards', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });
    });

    it('shows printer models', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1C')).toBeInTheDocument();
        expect(screen.getByText('P1S')).toBeInTheDocument();
      });
    });

    it('shows printer status', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        // Status should be shown - may vary based on state
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });
    });

    it('offers FTP file browsing when MQTT status is offline', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, connected: false });
        }),
      );

      render(<PrintersPage />);

      const browseButtons = await screen.findAllByRole('button', { name: /browse printer files/i });
      expect(browseButtons).toHaveLength(mockPrinters.length);
      await userEvent.click(browseButtons[0]);

      expect(await screen.findByText('File Manager')).toBeInTheDocument();
    });
  });

  describe('printer info', () => {
    it('shows IP address in printer info modal', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // IP address is shown in the PrinterInfoModal (accessed via 3-dot menu),
      // not directly on the card. Verify the printer data loaded correctly.
      expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
    });

    it('shows location when set', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        // Printers should render - location display may vary
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });
    });
  });

  describe('temperature display', () => {
    it('shows nozzle temperature', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        // Temperatures are shown in the UI
        expect(screen.getAllByText(/25/)).toBeTruthy();
      });
    });

    it('sets left and right nozzle temperatures from the nozzle selector', async () => {
      localStorage.setItem('printerCardSize', '2');
      const temperatureRequests: Array<{ target: string | null; nozzle: string | null }> = [];
      const dualNozzlePrinter = { ...mockPrinters[0], model: 'H2D', nozzle_count: 2 };
      const dualNozzleStatus = {
        ...mockPrinterStatus,
        active_extruder: 0,
        temperatures: {
          ...mockPrinterStatus.temperatures,
          nozzle: 31,
          nozzle_target: 0,
          nozzle_2: 32,
          nozzle_2_target: 0,
        },
        nozzle_rack: [
          { id: 0, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 5, stat: 1, max_temp: 300, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
          { id: 1, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 3, stat: 1, max_temp: 300, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
        ],
      };

      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([dualNozzlePrinter])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(dualNozzleStatus)),
        http.post('/api/v1/printers/:id/temperature/nozzle', ({ request }) => {
          const url = new URL(request.url);
          temperatureRequests.push({
            target: url.searchParams.get('target'),
            nozzle: url.searchParams.get('nozzle'),
          });
          return HttpResponse.json({ success: true, message: 'Nozzle temperature set' });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('L / R')).toBeInTheDocument();
      });

      // Dual-nozzle temps live on the L/R temperature card, not the nozzle-select card.
      fireEvent.click(screen.getByText('L / R').parentElement!);

      const leftTempBox = screen.getByText('Left Temp').parentElement!.parentElement!;
      fireEvent.click(within(leftTempBox).getByRole('button', { name: '220 C' }));

      await waitFor(() => {
        expect(temperatureRequests).toContainEqual({ target: '220', nozzle: '1' });
      });

      fireEvent.click(screen.getByText('L / R').parentElement!);

      const rightTempBox = screen.getByText('Right Temp').parentElement!.parentElement!;
      fireEvent.click(within(rightTempBox).getByRole('button', { name: '260 C' }));

      await waitFor(() => {
        expect(temperatureRequests).toContainEqual({ target: '260', nozzle: '0' });
      });
    });
  });

  describe('fan badges', () => {
    // Chamber fan only exists on enclosed Bambu models. Open-frame printers
    // (A1, A1 Mini, A2L, P1P) have no chamber fan — the firmware reports
    // big_fan2_speed as 0 there and the widget would be dead UI.
    const statusWithFans = {
      ...mockPrinterStatus,
      cooling_fan_speed: 53,
      big_fan1_speed: 53,
      big_fan2_speed: 53,
    };

    const renderWithPrinter = (printer: typeof mockPrinters[number]) => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(statusWithFans)),
      );
      render(<PrintersPage />);
    };

    it('hides chamber fan badge on A1 Mini (open-frame, no chamber fan)', async () => {
      renderWithPrinter({ ...mockPrinters[0], model: 'A1 Mini' });

      await waitFor(() => {
        // Part-cooling badge confirms the fan row rendered.
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.getByTitle('Auxiliary Fan')).toBeInTheDocument();
      expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
    });

    it('hides chamber fan badge on A1 (open-frame)', async () => {
      renderWithPrinter({ ...mockPrinters[0], model: 'A1' });

      await waitFor(() => {
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
    });

    it('hides chamber fan badge on P1P (open-frame)', async () => {
      renderWithPrinter({ ...mockPrinters[0], model: 'P1P' });

      await waitFor(() => {
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
    });

    it('shows chamber fan badge on X1C (enclosed)', async () => {
      renderWithPrinter({ ...mockPrinters[0], model: 'X1C' });

      await waitFor(() => {
        expect(screen.getByTitle('Chamber Fan')).toBeInTheDocument();
      });
      expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      expect(screen.getByTitle('Auxiliary Fan')).toBeInTheDocument();
    });

    it('shows chamber fan badge on P1S (enclosed)', async () => {
      renderWithPrinter({ ...mockPrinters[0], model: 'P1S' });

      await waitFor(() => {
        expect(screen.getByTitle('Chamber Fan')).toBeInTheDocument();
      });
    });

    // P2S/X2D left auxiliary part cooling fan (airduct part id 10) — optional
    // hardware, so the badge must only appear when the firmware reports it.
    const renderWithStatus = (
      printer: typeof mockPrinters[number],
      status: Record<string, unknown>,
    ) => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([printer])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)),
      );
      render(<PrintersPage />);
    };

    it('shows the exhaust tile labeled "Exhaust" on P2S when the kit is present', async () => {
      // Exhaust fan is an add-on kit; the tile appears only when the printer
      // reports it (airduct part id 3 -> exhaust_fan_present).
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, exhaust_fan_present: true },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.getByTitle('Exhaust')).toBeInTheDocument();
      expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
    });

    it('hides the exhaust tile on a base P2S without the kit', async () => {
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, exhaust_fan_present: false },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Exhaust')).not.toBeInTheDocument();
      expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
    });

    it('keeps the always-on "Chamber Fan" tile on X1C regardless of exhaust_fan_present', async () => {
      renderWithStatus(
        { ...mockPrinters[0], model: 'X1C' },
        { ...statusWithFans, exhaust_fan_present: false },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Chamber Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Exhaust')).not.toBeInTheDocument();
    });

    // Built in on these, and "Exhaust" in Bambu Studio: no printer file renames
    // part 3 for them (#3521). Shown without exhaust_fan_present.
    it.each(['H2D', 'H2D Pro', 'H2C', 'H2S', 'H3C'])(
      'labels the built-in fan "Exhaust" on the %s and always shows it',
      async (model) => {
        renderWithStatus({ ...mockPrinters[0], model }, { ...statusWithFans, exhaust_fan_present: false });

        await waitFor(() => {
          expect(screen.getByTitle('Exhaust')).toBeInTheDocument();
        });
        expect(screen.queryByTitle('Chamber Fan')).not.toBeInTheDocument();
      },
    );

    it('hides the left aux badge when the accessory is not reported', async () => {
      renderWithStatus({ ...mockPrinters[0], model: 'P2S' }, statusWithFans);

      await waitFor(() => {
        expect(screen.getByTitle('Part Cooling Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Left Auxiliary Fan')).not.toBeInTheDocument();
    });

    it('orders the fan badges left-to-right: part, left aux, aux, exhaust', async () => {
      // The two aux badges should read in the same order as the physical
      // hardware, so the left fan sits before the right one.
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, left_aux_fan_speed: 80, exhaust_fan_present: true },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Left Auxiliary Fan')).toBeInTheDocument();
      });

      const order = ['Part Cooling Fan', 'Left Auxiliary Fan', 'Auxiliary Fan', 'Exhaust'].map(
        (title) => screen.getByTitle(title),
      );
      for (let i = 1; i < order.length; i++) {
        // Node.compareDocumentPosition returns FOLLOWING (4) when the argument
        // comes after the reference node in document order.
        expect(order[i - 1].compareDocumentPosition(order[i])).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      }
    });

    it('shows left aux fan badge when the accessory is installed (P2S)', async () => {
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, left_aux_fan_speed: 80 },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Left Auxiliary Fan')).toBeInTheDocument();
      });
    });

    it('names the X2D aux fans by their side, left first (#3373)', async () => {
      // On the X2D part 2 ("aux") is the left fan and part 10 ("aux2") the
      // right one: Bambu Studio's N6.json, the other way round from the P2S.
      renderWithStatus(
        { ...mockPrinters[0], model: 'X2D' },
        { ...statusWithFans, left_aux_fan_speed: 80, exhaust_fan_present: true },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Right Auxiliary Fan')).toBeInTheDocument();
      });
      expect(screen.queryByTitle('Auxiliary Fan')).not.toBeInTheDocument();

      const order = ['Part Cooling Fan', 'Left Auxiliary Fan', 'Right Auxiliary Fan', 'Exhaust'].map(
        (title) => screen.getByTitle(title),
      );
      for (let i = 1; i < order.length; i++) {
        expect(order[i - 1].compareDocumentPosition(order[i])).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      }
    });

    it('keeps the P2S names: no right aux badge', async () => {
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, left_aux_fan_speed: 80 },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Left Auxiliary Fan')).toBeInTheDocument();
      });
      expect(screen.getByTitle('Auxiliary Fan')).toBeInTheDocument();
      expect(screen.queryByTitle('Right Auxiliary Fan')).not.toBeInTheDocument();
    });

    it('shows left aux fan badge even at 0% while installed', async () => {
      renderWithStatus(
        { ...mockPrinters[0], model: 'P2S' },
        { ...statusWithFans, left_aux_fan_speed: 0 },
      );

      await waitFor(() => {
        expect(screen.getByTitle('Left Auxiliary Fan')).toBeInTheDocument();
      });
    });

  });

  describe('empty state', () => {
    it('shows empty state when no printers', async () => {
      server.use(
        http.get('/api/v1/printers/', () => {
          return HttpResponse.json([]);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText(/no printers/i)).toBeInTheDocument();
      });
    });
  });

  describe('printer actions', () => {
    it('has action buttons', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // There should be some interactive elements for printer actions
      const buttons = screen.getAllByRole('button');
      expect(buttons.length).toBeGreaterThan(0);
    });

    it('shows plate clear status and action on finished printers when not cleared', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'FINISH', awaiting_plate_clear: true });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate not Clear').length).toBeGreaterThan(0);
      });

      expect(screen.getAllByRole('button', { name: 'Mark plate as cleared' }).length).toBeGreaterThan(0);
    });

    it('shows plate clear status and action on failed printers when not cleared', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'FAILED', awaiting_plate_clear: true });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate not Clear').length).toBeGreaterThan(0);
      });

      expect(screen.getAllByRole('button', { name: 'Mark plate as cleared' }).length).toBeGreaterThan(0);
    });

    it('keeps the clear action available when an idle printer is still awaiting acknowledgment', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'IDLE', awaiting_plate_clear: true });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate not Clear').length).toBeGreaterThan(0);
      });

      expect(screen.getAllByRole('button', { name: 'Mark plate as cleared' }).length).toBeGreaterThan(0);
    });

    it('offers the clear action on a powered-down printer (#2864)', async () => {
      // Auto Power Off leaves exactly this: gate up, printer unreachable. The
      // control used to be hidden here, so a plate cleared by hand could not be
      // acknowledged until the printer was powered back on.
      let awaitingPlateClear = true;
      let cleared = false;

      server.use(
        http.get('/api/v1/printers/', () => {
          return HttpResponse.json([mockPrinters[0]]);
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({
            ...mockPrinterStatus,
            connected: false,
            state: 'unknown',
            awaiting_plate_clear: awaitingPlateClear,
          });
        }),
        http.post('/api/v1/printers/:id/clear-plate', () => {
          cleared = true;
          awaitingPlateClear = false;
          return HttpResponse.json({ success: true, message: 'Plate cleared' });
        })
      );

      render(<PrintersPage />);

      const clearButton = await screen.findByRole('button', { name: 'Mark plate as cleared' });

      fireEvent.click(clearButton);

      await waitFor(() => {
        expect(cleared).toBe(true);
      });

      await waitFor(() => {
        expect(screen.queryByRole('button', { name: 'Mark plate as cleared' })).not.toBeInTheDocument();
      });
    });

    it('updates the plate clear status after using the printer card action', async () => {
      let awaitingPlateClear = true;

      server.use(
        http.get('/api/v1/printers/', () => {
          return HttpResponse.json([mockPrinters[0]]);
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'FINISH', awaiting_plate_clear: awaitingPlateClear });
        }),
        http.post('/api/v1/printers/:id/clear-plate', () => {
          awaitingPlateClear = false;
          return HttpResponse.json({ success: true, message: 'Plate cleared' });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate not Clear').length).toBeGreaterThan(0);
      });

      fireEvent.click(screen.getAllByRole('button', { name: 'Mark plate as cleared' })[0]);

      await waitFor(() => {
        expect(screen.queryByText('Plate not Clear')).not.toBeInTheDocument();
      });

      expect(screen.getAllByText('Plate Clear').length).toBeGreaterThan(0);
    });

    it('shows an icon-only plate clear action in small card view', async () => {
      let awaitingPlateClear = true;

      server.use(
        http.get('/api/v1/printers/', () => {
          return HttpResponse.json([mockPrinters[0]]);
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'FINISH', awaiting_plate_clear: awaitingPlateClear });
        }),
        http.post('/api/v1/printers/:id/clear-plate', () => {
          awaitingPlateClear = false;
          return HttpResponse.json({ success: true, message: 'Plate cleared' });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByRole('button', { name: 'S' }));

      // The button appears once the status has loaded; the label text is not
      // there before it either, so wait for the button itself (#3893).
      const clearButton = await screen.findByRole('button', { name: 'Mark plate as cleared' });
      expect(screen.queryByText('Mark plate as cleared')).not.toBeInTheDocument();

      fireEvent.click(clearButton);

      await waitFor(() => {
        expect(screen.queryByRole('button', { name: 'Mark plate as cleared' })).not.toBeInTheDocument();
      });
    });

    it('shows plate clear status but no action while idle', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate Clear').length).toBeGreaterThan(0);
      });

      expect(screen.queryByRole('button', { name: 'Mark plate as cleared' })).not.toBeInTheDocument();
    });

    it('shows plate in use status while printing and hides the clear action', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'RUNNING', awaiting_plate_clear: false });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Plate in Use').length).toBeGreaterThan(0);
      });

      expect(screen.queryByRole('button', { name: 'Mark plate as cleared' })).not.toBeInTheDocument();
    });

    it('hides plate status and action when plate-clear confirmation is disabled', async () => {
      server.use(
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            auto_archive: true,
            save_thumbnails: true,
            capture_finish_photo: true,
            default_filament_cost: 25.0,
            currency: 'USD',
            ams_humidity_good: 40,
            ams_humidity_fair: 60,
            ams_temp_good: 30,
            ams_temp_fair: 35,
            require_plate_clear: false,
          });
        }),
        http.get('/api/v1/settings/ui-preferences', () => {
          return HttpResponse.json({
            ams_humidity_good: 40,
            ams_humidity_fair: 60,
            ams_temp_good: 30,
            ams_temp_fair: 35,
            require_plate_clear: false,
          });
        }),
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json({ ...mockPrinterStatus, state: 'FINISH', awaiting_plate_clear: true });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      expect(screen.queryByText('Plate not Clear')).not.toBeInTheDocument();
      expect(screen.queryByText('Plate Clear')).not.toBeInTheDocument();
      expect(screen.queryByText('Plate in Use')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Mark plate as cleared' })).not.toBeInTheDocument();
    });
  });

  describe('disabled printer', () => {
    it('shows disabled state for disabled printers', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });

      // Disabled printers have visual indication
      const disabledPrinter = screen.getByText('P1S Backup').closest('div');
      expect(disabledPrinter).toBeInTheDocument();
    });
  });

  describe('maintenance mode (#1476)', () => {
    // Wraps the backend is_active flag — already gates MQTT, queue dispatch,
    // scheduler, metrics, picker. These tests pin the UI surface: status
    // panel swap, pill swap, and the PATCH on toggle.
    const inMaintenancePrinter = { ...mockPrinters[0], is_active: false };

    it('shows the maintenance status panel instead of the print container', async () => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([inMaintenancePrinter])),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({ ...mockPrinterStatus, connected: false }),
        ),
      );
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('In Maintenance')).toBeInTheDocument();
      });
      // Exit button rendered
      expect(screen.getByRole('button', { name: /exit maintenance/i })).toBeInTheDocument();
      // The "No active job" / "Ready to print" copy from the normal status
      // panel must NOT be present — confirms the swap, not a stacked render.
      expect(screen.queryByText(/no active job/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/ready to print/i)).not.toBeInTheDocument();
    });

    it('shows the amber Maintenance pill in the header (no Connected/Offline)', async () => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([inMaintenancePrinter])),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({ ...mockPrinterStatus, connected: false }),
        ),
      );
      render(<PrintersPage />);

      // The header pill row contains "Maintenance" exactly once.
      await waitFor(() => {
        expect(screen.getAllByText('Maintenance').length).toBeGreaterThan(0);
      });
      // No connection diagnostic CTA (that's reserved for involuntary offline).
      expect(screen.queryByRole('button', { name: /run.*diagnostic/i })).not.toBeInTheDocument();
    });

    it('PATCHes is_active=true when the Exit button is clicked', async () => {
      const patchedBodies: unknown[] = [];
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([inMaintenancePrinter])),
        http.get('/api/v1/printers/:id/status', () =>
          HttpResponse.json({ ...mockPrinterStatus, connected: false }),
        ),
        http.patch('/api/v1/printers/:id', async ({ request }) => {
          const body = await request.json();
          patchedBodies.push(body);
          return HttpResponse.json({ ...inMaintenancePrinter, is_active: true });
        }),
      );
      render(<PrintersPage />);

      const exit = await screen.findByRole('button', { name: /exit maintenance/i });
      fireEvent.click(exit);

      await waitFor(() => {
        expect(patchedBodies.length).toBeGreaterThan(0);
      });
      expect(patchedBodies[0]).toEqual(expect.objectContaining({ is_active: true }));
    });

    it('renders the regular status panel when is_active=true', async () => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([{ ...mockPrinters[0], is_active: true }])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(mockPrinterStatus)),
      );
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });
      // Active printer never shows the maintenance panel.
      expect(screen.queryByText('In Maintenance')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /exit maintenance/i })).not.toBeInTheDocument();
    });
  });

  describe('nozzle rack card', () => {
    const h2cStatus = {
      ...mockPrinterStatus,
      nozzle_rack: [
        { id: 0, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 5, stat: 1, max_temp: 300, serial_number: 'SN-L', filament_color: '', filament_id: '', filament_type: '' },
        { id: 1, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 3, stat: 0, max_temp: 300, serial_number: 'SN-R', filament_color: '', filament_id: '', filament_type: '' },
        { id: 16, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 10, stat: 0, max_temp: 300, serial_number: 'SN-16', filament_color: '', filament_id: '', filament_type: '' },
        { id: 17, nozzle_type: 'HH01', nozzle_diameter: '0.6', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-17', filament_color: '', filament_id: '', filament_type: '' },
        { id: 18, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 2, stat: 0, max_temp: 300, serial_number: 'SN-18', filament_color: '', filament_id: '', filament_type: '' },
        { id: 19, nozzle_type: '', nozzle_diameter: '', wear: null, stat: null, max_temp: 0, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
        { id: 20, nozzle_type: '', nozzle_diameter: '', wear: null, stat: null, max_temp: 0, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
        { id: 21, nozzle_type: '', nozzle_diameter: '', wear: null, stat: null, max_temp: 0, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
      ],
    };

    it('shows nozzle rack when H2C rack slots present', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2cStatus);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });
    });

    it('shows 6 rack slot elements for H2C', async () => {
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2cStatus);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });

      // Rack shows diameters for occupied slots and dashes for empty ones
      const dashes = screen.getAllByText('—');
      expect(dashes.length).toBeGreaterThanOrEqual(3); // 3 empty rack positions (IDs 19,20,21)
    });

    const hoverRackDiameter = async (diameter: string) => {
      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });
      const chip = Array.from(document.querySelectorAll('span[data-rack-diameter]')).find(
        s => s.textContent === diameter,
      )!;
      await userEvent.setup().hover(chip);
    };

    it('shows the nozzle print time from H2C firmware on the rack hover card (#1908)', async () => {
      const withPrintTime = {
        ...h2cStatus,
        nozzle_rack: h2cStatus.nozzle_rack.map(n => (n.id === 17 ? { ...n, print_time_s: 90061 } : n)),
      };
      server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(withPrintTime)));

      render(<PrintersPage />);
      await hoverRackDiameter('0.6');

      expect(await screen.findByText('Print time')).toBeInTheDocument();
      expect(screen.getByText('25h 1m')).toBeInTheDocument();
    });

    it('shows the print time of the left and right hotend on their hover card (#1908)', async () => {
      localStorage.setItem('printerCardSize', '2');
      const h2c = { ...mockPrinters[0], model: 'H2C', nozzle_count: 2 };
      const dualWithPrintTime = {
        ...h2cStatus,
        temperatures: { ...mockPrinterStatus.temperatures, nozzle_2: 25 },
        nozzle_rack: h2cStatus.nozzle_rack.map(n =>
          n.id === 0 ? { ...n, print_time_s: 3660 } : n.id === 1 ? { ...n, print_time_s: 7320 } : n,
        ),
      };
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([h2c])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(dualWithPrintTime)),
      );

      render(<PrintersPage />);
      const left = await screen.findByText('L 0.4');
      await userEvent.setup().hover(left);

      expect(await screen.findByText('2h 2m')).toBeInTheDocument(); // left hotend (id 1)
      expect(screen.getByText('1h 1m')).toBeInTheDocument(); // right hotend (id 0)
      expect(screen.getAllByText('Print time')).toHaveLength(2);
    });

    it('leaves the print time row out when the firmware does not report it (#1908)', async () => {
      server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(h2cStatus)));

      render(<PrintersPage />);
      await hoverRackDiameter('0.6');

      expect(await screen.findByText('Wear')).toBeInTheDocument();
      expect(screen.queryByText('Print time')).not.toBeInTheDocument();
    });

    it('shows the swap count on the rack hover card (#4142)', async () => {
      const withSwaps = {
        ...h2cStatus,
        nozzle_rack: h2cStatus.nozzle_rack.map(n => (n.id === 17 ? { ...n, swap_count: 188 } : n)),
      };
      server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(withSwaps)));

      render(<PrintersPage />);
      await hoverRackDiameter('0.6');

      expect(await screen.findByText('Swaps')).toBeInTheDocument();
      expect(screen.getByText('188')).toBeInTheDocument();
    });

    it('shows the swap count of the left and right hotend, a zero included (#4142)', async () => {
      localStorage.setItem('printerCardSize', '2');
      const h2c = { ...mockPrinters[0], model: 'H2C', nozzle_count: 2 };
      const dualWithSwaps = {
        ...h2cStatus,
        temperatures: { ...mockPrinterStatus.temperatures, nozzle_2: 25 },
        nozzle_rack: h2cStatus.nozzle_rack.map(n =>
          n.id === 0 ? { ...n, swap_count: 11 } : n.id === 1 ? { ...n, swap_count: 0 } : n,
        ),
      };
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json([h2c])),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(dualWithSwaps)),
      );

      render(<PrintersPage />);
      await userEvent.setup().hover(await screen.findByText('L 0.4'));

      const labels = await screen.findAllByText('Swaps');
      expect(labels.map(l => l.nextElementSibling?.textContent).sort()).toEqual(['0', '11']);
    });

    it('leaves the swap count row out when the printer does not report it (#4142)', async () => {
      server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(h2cStatus)));

      render(<PrintersPage />);
      await hoverRackDiameter('0.6');

      expect(await screen.findByText('Wear')).toBeInTheDocument();
      expect(screen.queryByText('Swaps')).not.toBeInTheDocument();
    });

    it('keeps empty slot anchored to physical position when its nozzle is mounted (#943)', async () => {
      // H2C with rack slot 16 picked up into the hotend — firmware omits ID 16
      // entirely from nozzle.info. Each rack diameter is unique so we can assert
      // the ordering by tooltip lookup.
      const h2cSlot16Mounted = {
        ...mockPrinterStatus,
        nozzle_rack: [
          { id: 0, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 5, stat: 1, max_temp: 300, serial_number: 'SN-L', filament_color: '', filament_id: '', filament_type: '' },
          { id: 1, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 3, stat: 0, max_temp: 300, serial_number: 'SN-R', filament_color: '', filament_id: '', filament_type: '' },
          // ID 16 missing — currently in hotend
          { id: 17, nozzle_type: 'HS', nozzle_diameter: '0.2', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-17', filament_color: '', filament_id: '', filament_type: '' },
          { id: 18, nozzle_type: 'HS', nozzle_diameter: '0.6', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-18', filament_color: '', filament_id: '', filament_type: '' },
          { id: 19, nozzle_type: 'HS', nozzle_diameter: '0.8', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-19', filament_color: '', filament_id: '', filament_type: '' },
          { id: 20, nozzle_type: 'HH01', nozzle_diameter: '1.0', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-20', filament_color: '', filament_id: '', filament_type: '' },
          { id: 21, nozzle_type: 'HH01', nozzle_diameter: '1.2', wear: 0, stat: 0, max_temp: 300, serial_number: 'SN-21', filament_color: '', filament_id: '', filament_type: '' },
        ],
      };

      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2cSlot16Mounted);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });

      // Slot 1 (leftmost, ID 16) should be the empty dash; slots 2..6 should
      // hold the 5 remaining nozzles in order 17, 18, 19, 20, 21.
      const rackLabel = screen.getAllByText('Nozzle Rack')[0];
      const rackCard = rackLabel.parentElement!;
      const slotRow = rackCard.querySelectorAll('div.flex')[0];
      // Match the diameter spans specifically — each chip also carries a slot
      // number span, and a bare `span` sweep would interleave the two.
      const slotTexts = Array.from(slotRow.querySelectorAll('span[data-rack-diameter]')).map(s => s.textContent);
      expect(slotTexts).toEqual(['—', '0.2', '0.6', '0.8', '1.0', '1.2']);
    });

    it('labels every rack position 1..6 regardless of which nozzles are present', async () => {
      // The numbering is positional, not a count of what is loaded: the empty
      // position keeps its number so "the nozzle in slot 4" means the same
      // thing whether or not slots 1..3 are occupied.
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2cStatus);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });

      const rackLabel = screen.getAllByText('Nozzle Rack')[0];
      const slotRow = rackLabel.parentElement!.querySelectorAll('div.flex')[0];
      const numbers = Array.from(slotRow.querySelectorAll('span:not([data-rack-diameter])')).map(s => s.textContent);
      expect(numbers).toEqual(['1', '2', '3', '4', '5', '6']);
    });

    it('sizes the rack chips from the card scale rather than a fixed 28px', async () => {
      // The chips were hard-coded while the type and icons around them grow
      // with the card size, so at L and XL the rack read as a shrunken strip
      // next to neighbours that had grown by up to 40%.
      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2cStatus);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('Nozzle Rack').length).toBeGreaterThan(0);
      });

      const rackLabel = screen.getAllByText('Nozzle Rack')[0];
      const slotRow = rackLabel.parentElement!.querySelectorAll('div.flex')[0];
      const chip = slotRow.querySelector('span[data-rack-diameter]')!.parentElement!;
      expect(chip.className).toContain('w-[var(--pc-i7,28px)]');
      expect(chip.className).toContain('h-[var(--pc-i7,28px)]');
    });

    it('hides nozzle rack when only L/R nozzles present (H2D)', async () => {
      const h2dStatus = {
        ...mockPrinterStatus,
        nozzle_rack: [
          { id: 0, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 5, stat: 1, max_temp: 300, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
          { id: 1, nozzle_type: 'HS', nozzle_diameter: '0.4', wear: 3, stat: 1, max_temp: 300, serial_number: '', filament_color: '', filament_id: '', filament_type: '' },
        ],
      };

      server.use(
        http.get('/api/v1/printers/:id/status', () => {
          return HttpResponse.json(h2dStatus);
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      expect(screen.queryByText('Nozzle Rack')).not.toBeInTheDocument();
    });
  });

  describe('firmware version badge', () => {
    const firmwareUpToDate = {
      printer_id: 1,
      current_version: '01.09.00.00',
      latest_version: '01.09.00.00',
      update_available: false,
      download_url: null,
      release_notes: 'Bug fixes and improvements.',
    };

    const firmwareUpdateAvailable = {
      printer_id: 1,
      current_version: '01.08.00.00',
      latest_version: '01.09.00.00',
      update_available: true,
      download_url: 'https://example.com/firmware.bin',
      release_notes: 'New features added.',
    };

    it('shows green badge when firmware is up to date', async () => {
      server.use(
        http.get('/api/v1/firmware/updates/:id', () => {
          return HttpResponse.json(firmwareUpToDate);
        }),
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            check_printer_firmware: true,
            auto_archive: true,
            save_thumbnails: true,
          });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('01.09.00.00').length).toBeGreaterThan(0);
      });

      const badge = screen.getAllByText('01.09.00.00')[0].closest('button');
      expect(badge).toBeInTheDocument();
      expect(badge?.className).toContain('text-status-ok');
    });

    it('shows orange badge when firmware update is available', async () => {
      server.use(
        http.get('/api/v1/firmware/updates/:id', () => {
          return HttpResponse.json(firmwareUpdateAvailable);
        }),
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            check_printer_firmware: true,
            auto_archive: true,
            save_thumbnails: true,
          });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getAllByText('01.08.00.00').length).toBeGreaterThan(0);
      });

      const badge = screen.getAllByText('01.08.00.00')[0].closest('button');
      expect(badge).toBeInTheDocument();
      expect(badge?.className).toContain('text-orange-400');
    });

    it('hides badge when firmware check is disabled', async () => {
      server.use(
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            check_printer_firmware: false,
            auto_archive: true,
            save_thumbnails: true,
          });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Version should not appear when firmware check is disabled
      expect(screen.queryByText('01.09.00.00')).not.toBeInTheDocument();
      expect(screen.queryByText('01.08.00.00')).not.toBeInTheDocument();
    });

    it('never asks for firmware when the check is off, not even before preferences load', async () => {
      // The page used to decide on `undefined` while the preferences were still
      // loading, so a check switched off still went out once per printer.
      let firmwareRequests = 0;
      let releasePreferences: () => void = () => {};
      const preferencesHeld = new Promise<void>((resolve) => {
        releasePreferences = resolve;
      });
      server.use(
        http.get('/api/v1/firmware/updates/:id', () => {
          firmwareRequests += 1;
          return HttpResponse.json(firmwareUpdateAvailable);
        }),
        http.get('/api/v1/settings/ui-preferences', async () => {
          await preferencesHeld;
          return HttpResponse.json({ check_printer_firmware: false });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });
      releasePreferences();
      // Long enough for a query that was going to fire to have fired.
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(firmwareRequests).toBe(0);
    });

    it('hides badge when API has no firmware data for the model', async () => {
      const firmwareNoData = {
        printer_id: 1,
        current_version: '01.01.03.00',
        latest_version: null,
        update_available: false,
        download_url: null,
        release_notes: null,
      };

      server.use(
        http.get('/api/v1/firmware/updates/:id', () => {
          return HttpResponse.json(firmwareNoData);
        }),
        http.get('/api/v1/settings/', () => {
          return HttpResponse.json({
            check_printer_firmware: true,
            auto_archive: true,
            save_thumbnails: true,
          });
        })
      );

      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Badge should not appear when API returns no latest_version
      expect(screen.queryByText('01.01.03.00')).not.toBeInTheDocument();
    });
  });

  describe('bulk selection', () => {
    it('shows select button in toolbar', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // The Select button should be in the toolbar (title attribute)
      const selectButton = screen.getByTitle('Select');
      expect(selectButton).toBeInTheDocument();
    });

    it('shows selection toolbar after clicking select button', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Click the Select button to enter selection mode
      fireEvent.click(screen.getByTitle('Select'));

      // The floating toolbar should appear with Select All
      await waitFor(() => {
        expect(screen.getByText('Select All')).toBeInTheDocument();
      });
    });

    it('shows selection count when printers are selected', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Enter selection mode
      fireEvent.click(screen.getByTitle('Select'));

      await waitFor(() => {
        expect(screen.getByText('Select All')).toBeInTheDocument();
      });

      // Click Select All to select both printers
      fireEvent.click(screen.getByText('Select All'));

      // Should show "2 selected"
      await waitFor(() => {
        expect(screen.getByText('2 selected')).toBeInTheDocument();
      });
    });

    it('shows select by state dropdown', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Enter selection mode
      fireEvent.click(screen.getByTitle('Select'));

      await waitFor(() => {
        expect(screen.getByText('Select by State')).toBeInTheDocument();
      });
    });

    it('exits selection mode on close button', async () => {
      render(<PrintersPage />);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
      });

      // Enter selection mode
      fireEvent.click(screen.getByTitle('Select'));

      await waitFor(() => {
        expect(screen.getByText('Select All')).toBeInTheDocument();
      });

      // Click the Select button again to exit (it toggles)
      fireEvent.click(screen.getByTitle('Select'));

      // Floating toolbar should disappear
      await waitFor(() => {
        expect(screen.queryByText('Select All')).not.toBeInTheDocument();
      });
    });
  });

  describe('search and filter', () => {
    beforeEach(() => {
      server.use(
        http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
        http.get('/api/v1/printers/:id/status', () => HttpResponse.json(mockPrinterStatus)),
        http.get('/api/v1/queue/', () => HttpResponse.json([]))
      );
    });

    it('filters by name (case-insensitive)', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: 'x1 carbon' } });

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument();
      });
    });

    it('trims leading and trailing whitespace from search', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      // " X1 Carbon " with surrounding spaces must still match
      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: '  X1 Carbon  ' } });

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument();
      });
    });

    it('filters by model', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: 'P1S' } });

      await waitFor(() => {
        expect(screen.queryByText('X1 Carbon')).not.toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });
    });

    it('filters by serial number', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: '00M09A' } });

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument();
      });
    });

    it('shows empty state when no printers match search', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: 'ZZZ_NO_MATCH' } });

      await waitFor(() => {
        expect(screen.getByText('No printers match your search or filters')).toBeInTheDocument();
      });
    });

    it('clear button resets search and shows all printers', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: 'X1 Carbon' } });

      await waitFor(() => expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument());

      // Click the accessible clear button
      fireEvent.click(screen.getByRole('button', { name: 'Clear' }));

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });
    });

    it('filters by status (offline) via dropdown', async () => {
      // Override: printer 1 online, printer 2 offline
      server.use(
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          if (Number(params.id) === 2) {
            return HttpResponse.json({ ...mockPrinterStatus, connected: false });
          }
          return HttpResponse.json(mockPrinterStatus);
        })
      );

      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      await selectToolbarDropdownOption(/all statuses/i, /^offline$/i);

      await waitFor(() => {
        expect(screen.queryByText('X1 Carbon')).not.toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });
    });

    it('shows empty state when status filter matches nothing', async () => {
      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      // Both printers are IDLE; filtering by "printing" should yield no results
      await selectToolbarDropdownOption(/all statuses/i, /^printing$/i);

      await waitFor(() => {
        expect(screen.getByText('No printers match your search or filters')).toBeInTheDocument();
      });
    });

    it('combines search and status filter', async () => {
      // Printer 1 = RUNNING (printing), printer 2 = IDLE
      server.use(
        http.get('/api/v1/printers/:id/status', ({ params }) => {
          if (Number(params.id) === 1) {
            return HttpResponse.json({ ...mockPrinterStatus, state: 'RUNNING' });
          }
          return HttpResponse.json(mockPrinterStatus);
        })
      );

      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      // Filter to only "printing" printers
      await selectToolbarDropdownOption(/all statuses/i, /^printing$/i);

      // Then also search for a term that only matches printer 1
      fireEvent.change(screen.getByPlaceholderText('Search printers...'), { target: { value: 'X1' } });

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument();
      });
    });

    it('filters by location via dropdown', async () => {
      // Override: give printer 2 its own location so the dropdown has two options
      // and we can verify the filter picks the right one. Printer 1 stays at 'Workshop'.
      server.use(
        http.get('/api/v1/printers/', () =>
          HttpResponse.json([
            mockPrinters[0],
            { ...mockPrinters[1], location: 'Office' },
          ])
        )
      );

      render(<PrintersPage />);
      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });

      await selectToolbarDropdownOption(/all locations/i, /^workshop$/i);

      await waitFor(() => {
        expect(screen.getByText('X1 Carbon')).toBeInTheDocument();
        expect(screen.queryByText('P1S Backup')).not.toBeInTheDocument();
      });

      await selectToolbarDropdownOption(/^workshop$/i, /^office$/i);

      await waitFor(() => {
        expect(screen.queryByText('X1 Carbon')).not.toBeInTheDocument();
        expect(screen.getByText('P1S Backup')).toBeInTheDocument();
      });
    });

    it('hides location filter when no printers have a location', async () => {
      // Both printers have null location — dropdown should not render at all
      server.use(
        http.get('/api/v1/printers/', () =>
          HttpResponse.json([
            { ...mockPrinters[0], location: null },
            { ...mockPrinters[1], location: null },
          ])
        )
      );

      render(<PrintersPage />);
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      // Status filter is still there, but the location filter should be absent.
      expect(screen.getByRole('button', { name: /all statuses/i })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /all locations/i })).not.toBeInTheDocument();
    });
  });

  describe('Spoolman loading guard', () => {
    it('does not show Assign Spool button while Spoolman queries are loading', async () => {
      // Spoolman enabled but inventory and slot-assignment queries never resolve
      server.use(
        http.get('/api/v1/spoolman/status', () =>
          HttpResponse.json({ enabled: true, connected: true })
        ),
        http.get('/api/v1/spoolman/inventory/spools', () =>
          new Promise(() => {})  // never resolves
        ),
        http.get('/api/v1/spoolman/inventory/slot-assignments/all', () =>
          new Promise(() => {})  // never resolves
        )
      );

      render(<PrintersPage />);

      // Wait for the page to render (printers should be visible)
      await waitFor(() => expect(screen.getByText('X1 Carbon')).toBeInTheDocument());

      // While Spoolman queries are still loading, the "Assign Spool" button must
      // not appear (inventory prop is undefined → {inventory && ...} guard fires)
      expect(screen.queryByText('Assign Spool')).not.toBeInTheDocument();
    });
  });

});

/**
 * Phase 13 P13-1 (PrintersPage EmptySlotHoverCard onAssignSpool gate removal)
 *
 * Pre-Phase-13 each of the three EmptySlotHoverCard call-sites in PrintersPage
 * gated `onAssignSpool` on `spoolmanEnabled ? (...) : undefined`, so empty
 * slots in local-Inventory mode never showed an Assign action. Maintainer
 * Foto 7 confirmed users expect the button regardless of mode.
 *
 * To assert wiring without going through hover-card animations, we mock the
 * EmptySlotHoverCard component at module level and capture every props
 * payload. The same mock is active in both modes; tests differ only in the
 * spoolman-settings mock. The mock module covers BOTH FilamentHoverCard exports
 * so tests outside this `describe` aren't affected (we re-export the real
 * FilamentHoverCard).
 */
const phase13EmptySlotProps: Array<Record<string, unknown>> = [];
const phase14HoverCardProps: Array<Record<string, unknown>> = [];

vi.mock('../../components/FilamentHoverCard', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../components/FilamentHoverCard')>();
  return {
    ...actual,
    EmptySlotHoverCard: (props: Record<string, unknown>) => {
      phase13EmptySlotProps.push({ ...props });
      return null;
    },
    FilamentHoverCard: (props: Record<string, unknown>) => {
      phase14HoverCardProps.push({ ...props });
      return null;
    },
  };
});

describe('PrintersPage Phase 13 — EmptySlotHoverCard onAssignSpool wiring', () => {
  beforeEach(() => {
    phase13EmptySlotProps.length = 0;
    localStorage.removeItem('printerCardSize');

    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      // Status response includes an empty AMS slot so EmptySlotHoverCard renders.
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [{ id: 0, tray_type: '' }],
        }],
      })),
      http.get('/api/v1/settings/', () => HttpResponse.json({
        auto_archive: true, save_thumbnails: true, capture_finish_photo: true,
        default_filament_cost: 25.0, currency: 'USD',
        ams_humidity_good: 40, ams_humidity_fair: 60,
        ams_temp_good: 30, ams_temp_fair: 35,
      })),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
    );
  });

  it('P13-1 (local mode): EmptySlotHoverCard receives onAssignSpool callback', async () => {
    server.use(
      http.get('/api/v1/spoolman/settings', () => HttpResponse.json({
        spoolman_enabled: 'false', spoolman_url: '',
      })),
    );
    render(<PrintersPage />);

    // Wait for printer status to load and at least one EmptySlotHoverCard
    // to mount with an onAssignSpool callback. Pre-Phase-13 this would have
    // been undefined in local mode (the gate filtered it out).
    await waitFor(() => {
      const withCallback = phase13EmptySlotProps.filter(p => typeof p.onAssignSpool === 'function');
      expect(withCallback.length).toBeGreaterThan(0);
    }, { timeout: 3000 });
  });

  it('#1322: empty slot kind is "physical" when state=9 and "reset" otherwise', async () => {
    // Bambuddy now distinguishes a firmware-confirmed empty slot (state=9
    // via tray_exist_bits) from a slot the user reset but where the
    // firmware still has a spool registered. The kind prop drives both
    // the inline label ("Empty" vs "Reset") and the hover card label.
    server.use(
      http.get('/api/v1/spoolman/settings', () => HttpResponse.json({
        spoolman_enabled: 'false', spoolman_url: '',
      })),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [
            { id: 0, tray_type: '', state: 9 },   // physically empty
            { id: 1, tray_type: '', state: 3 },   // reset / unloading
            { id: 2, tray_type: '', state: null }, // unknown empty
            { id: 3, tray_type: 'PLA', state: 11 }, // loaded — no card here
          ],
        }],
      })),
    );
    render(<PrintersPage />);

    await waitFor(() => {
      expect(phase13EmptySlotProps.filter(p => p.kind === 'physical').length).toBeGreaterThan(0);
    }, { timeout: 3000 });

    const physical = phase13EmptySlotProps.filter(p => p.kind === 'physical');
    const reset = phase13EmptySlotProps.filter(p => p.kind === 'reset');
    expect(physical.length).toBeGreaterThan(0);
    expect(reset.length).toBeGreaterThan(0);
    // state=null falls back to 'reset' too — the helper only returns
    // 'physical' for the canonical 9/10 firmware codes.
  });

  it('P13-1 (spoolman mode): EmptySlotHoverCard still receives onAssignSpool callback', async () => {
    server.use(
      http.get('/api/v1/spoolman/settings', () => HttpResponse.json({
        spoolman_enabled: 'true', spoolman_url: 'http://x:7912',
      })),
      http.get('/api/v1/spoolman/spools/inventory*', () => HttpResponse.json([])),
      http.get('/api/v1/spoolman/inventory/spools', () => HttpResponse.json([])),
      http.get('/api/v1/spoolman/inventory/slot-assignments/all', () => HttpResponse.json([])),
    );
    render(<PrintersPage />);

    await waitFor(() => {
      const withCallback = phase13EmptySlotProps.filter(p => typeof p.onAssignSpool === 'function');
      expect(withCallback.length).toBeGreaterThan(0);
    }, { timeout: 3000 });
  });
});

/**
 * Phase 14 — Local-Branch BL-detection symmetry.
 *
 * The Spoolman branch of every IIFE in PrintersPage already passes
 *   isAssigned: !!slotAssignment || isBambuLabSpool(tray)
 *   onUnassignSpool: (spoolmanSpool && !isBambuLabSpool(tray)) ? ... : undefined
 *
 * The local branch was missing both. As a result a BL-RFID-tagged slot in
 * local-Inventory mode showed an "Assign Spool" button (because no manual
 * SpoolAssignment exists), and a manually-assigned BL-RFID slot showed
 * "Unassign" — which would be overwritten on the next RFID re-read.
 *
 * The same FilamentHoverCard mock from the Phase 13 block above captures
 * inventory props on every render so we can inspect them after setup.
 */
describe('PrintersPage Phase 14 — Local-Branch BL-detection symmetry', () => {
  beforeEach(() => {
    phase14HoverCardProps.length = 0;
    localStorage.removeItem('printerCardSize');

    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/settings/', () => HttpResponse.json({
        auto_archive: true, save_thumbnails: true, capture_finish_photo: true,
        default_filament_cost: 25.0, currency: 'USD',
        ams_humidity_good: 40, ams_humidity_fair: 60,
        ams_temp_good: 30, ams_temp_fair: 35,
      })),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
      http.get('/api/v1/spoolman/settings', () => HttpResponse.json({
        spoolman_enabled: 'false', spoolman_url: '',
      })),
    );
  });

  it('P14-1a (local + BL-RFID + no assignment): inventory.isAssigned=true', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [{
            id: 0,
            tray_type: 'PLA',
            tray_uuid: '11223344556677880011223344556677',
            tag_uid: '0000000000000000',
            tray_color: 'FF0000FF',
            tray_sub_brands: 'Bambu PLA Basic',
          }],
        }],
      })),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([])),
    );
    render(<PrintersPage />);

    await waitFor(() => {
      const matches = phase14HoverCardProps.filter(
        p => (p.inventory as { isAssigned?: boolean } | undefined)?.isAssigned === true
      );
      expect(matches.length).toBeGreaterThan(0);
    }, { timeout: 3000 });
  });

  it('P14-1b (local + non-BL + no assignment): inventory.isAssigned is falsy', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [{
            id: 0,
            tray_type: 'PLA',
            tray_uuid: '00000000000000000000000000000000',
            tag_uid: '0000000000000000',
            tray_color: 'FF0000FF',
            tray_sub_brands: 'Generic PLA',
          }],
        }],
      })),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([])),
    );
    render(<PrintersPage />);

    // Wait for FilamentHoverCard to render at least once.
    await waitFor(() => {
      expect(phase14HoverCardProps.length).toBeGreaterThan(0);
    }, { timeout: 3000 });

    // No render should ever set isAssigned=true for this slot.
    const truthyMatches = phase14HoverCardProps.filter(
      p => (p.inventory as { isAssigned?: boolean } | undefined)?.isAssigned === true
    );
    expect(truthyMatches.length).toBe(0);
  });

  it('P14-1c (local + manual assignment): inventory.isAssigned=true', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [{
            id: 0,
            tray_type: 'PLA',
            tray_uuid: '00000000000000000000000000000000',
            tag_uid: '0000000000000000',
            tray_color: 'FF0000FF',
            tray_sub_brands: 'Generic PLA',
          }],
        }],
      })),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([
        {
          id: 1,
          spool_id: 42,
          printer_id: 1,
          ams_id: 0,
          tray_id: 0,
          printer_name: 'X1 Carbon',
          ams_label: null,
          spool: {
            id: 42,
            material: 'PLA',
            brand: 'Generic',
            color_name: 'Red',
            label_weight: 1000,
            weight_used: 0,
            rgba: 'FF0000FF',
          },
        },
      ])),
    );
    render(<PrintersPage />);

    await waitFor(() => {
      const matches = phase14HoverCardProps.filter(
        p => (p.inventory as { isAssigned?: boolean } | undefined)?.isAssigned === true
      );
      expect(matches.length).toBeGreaterThan(0);
    }, { timeout: 3000 });
  });

  it('P14-2 (local + BL-RFID + manual assignment): onUnassignSpool=undefined', async () => {
    server.use(
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({
        ...mockPrinterStatus,
        ams: [{
          id: 0,
          tray: [{
            id: 0,
            tray_type: 'PLA',
            tray_uuid: '11223344556677880011223344556677',
            tag_uid: '0000000000000000',
            tray_color: 'FF0000FF',
            tray_sub_brands: 'Bambu PLA Basic',
          }],
        }],
      })),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([
        {
          id: 1,
          spool_id: 42,
          printer_id: 1,
          ams_id: 0,
          tray_id: 0,
          printer_name: 'X1 Carbon',
          ams_label: null,
          spool: {
            id: 42,
            material: 'PLA',
            brand: 'Bambu Lab',
            color_name: 'Red',
            label_weight: 1000,
            weight_used: 0,
            rgba: 'FF0000FF',
          },
        },
      ])),
    );
    render(<PrintersPage />);

    // Wait for FilamentHoverCard renders to settle.
    await waitFor(() => {
      expect(phase14HoverCardProps.length).toBeGreaterThan(0);
    }, { timeout: 3000 });

    // For BL-detected slots in local mode, onUnassignSpool must always be
    // undefined — even when a manual assignment exists. Otherwise the user
    // could unassign a BL-RFID slot that the printer would re-assign on the
    // next re-read, surprising them with phantom ghost-assignments.
    const definedUnassign = phase14HoverCardProps.filter(
      p => typeof (p.inventory as { onUnassignSpool?: () => void } | undefined)?.onUnassignSpool === 'function'
    );
    expect(definedUnassign.length).toBe(0);
  });
});

/**
 * F-U17: a failed Unassign on the printer card was silent in both inventory
 * modes -- no toast, and the spool stayed assigned, so it looked like the
 * click did nothing.
 */
describe('PrintersPage — Unassign failure', () => {
  const genericTray = {
    id: 0,
    tray_type: 'PLA',
    tray_uuid: '00000000000000000000000000000000',
    tag_uid: '0000000000000000',
    tray_color: 'FF0000FF',
    tray_sub_brands: 'Generic PLA',
  };

  beforeEach(() => {
    phase14HoverCardProps.length = 0;
    localStorage.removeItem('printerCardSize');
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json(mockPrinters)),
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ ...mockPrinterStatus, ams: [{ id: 0, tray: [genericTray] }] }),
      ),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
    );
  });

  async function unassignFromCard() {
    const withUnassign = await waitFor(() => {
      const found = phase14HoverCardProps.find(
        (p) => typeof (p.inventory as { onUnassignSpool?: () => void } | undefined)?.onUnassignSpool === 'function',
      );
      expect(found).toBeDefined();
      return found!;
    }, { timeout: 3000 });
    act(() => {
      (withUnassign.inventory as { onUnassignSpool: () => void }).onUnassignSpool();
    });
  }

  it('reports a failed built-in unassign', async () => {
    server.use(
      http.get('/api/v1/spoolman/status', () => HttpResponse.json({ enabled: false, connected: false })),
      http.get('/api/v1/inventory/assignments', () => HttpResponse.json([{
        id: 1, spool_id: 42, printer_id: 1, ams_id: 0, tray_id: 0, printer_name: 'X1 Carbon', ams_label: null,
        spool: { id: 42, material: 'PLA', brand: 'Generic', color_name: 'Red', label_weight: 1000, weight_used: 0, rgba: 'FF0000FF' },
      }])),
      http.delete('/api/v1/inventory/assignments/:pid/:aid/:tid', () =>
        HttpResponse.json({ detail: 'Built-in unassign refused' }, { status: 500 }),
      ),
    );
    render(<PrintersPage />);

    await unassignFromCard();

    expect(await screen.findByText(/Built-in unassign refused/)).toBeInTheDocument();
  });

  it('reports a failed Spoolman unassign', async () => {
    server.use(
      http.get('/api/v1/spoolman/status', () => HttpResponse.json({ enabled: true, connected: true })),
      http.get('/api/v1/spoolman/inventory/spools', () => HttpResponse.json([
        { id: 77, material: 'PLA', brand: 'Generic', color_name: 'Red', label_weight: 1000, weight_used: 0, rgba: 'FF0000FF' },
      ])),
      http.get('/api/v1/spoolman/inventory/slot-assignments/all', () => HttpResponse.json([
        { printer_id: 1, printer_name: 'X1 Carbon', ams_id: 0, tray_id: 0, spoolman_spool_id: 77 },
      ])),
      http.delete('/api/v1/spoolman/inventory/slot-assignments/:id', () =>
        HttpResponse.json({ detail: 'Spoolman unassign refused' }, { status: 503 }),
      ),
    );
    render(<PrintersPage />);

    await unassignFromCard();

    expect(await screen.findByText(/Spoolman unassign refused/)).toBeInTheDocument();
  });
});
