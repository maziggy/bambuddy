/**
 * Statistics shows where the filament of completed prints went (#3781): the
 * parts added up, and the prints that wasted the most.
 */

import { describe, it, expect } from 'vitest';
import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { StatsPage } from '../../pages/StatsPage';

const baseStats = {
  total_prints: 3,
  successful_prints: 3,
  failed_prints: 0,
  cancelled_prints: 0,
  total_print_time_hours: 5,
  total_filament_grams: 300,
  total_cost: 6,
  prints_by_filament_type: { PLA: 3 },
  prints_by_printer: { '1': 3 },
  average_time_accuracy: null,
  time_accuracy_by_printer: null,
  total_energy_kwh: 0,
  total_energy_cost: 0,
  total_wear_cost: 0,
};

describe('Statistics filament split (#3781)', () => {
  it('adds up the completed prints and lists the most waste', async () => {
    server.use(
      http.get('*/api/v1/archives/stats', () =>
        HttpResponse.json({
          ...baseStats,
          filament_breakdown: {
            prints: 3,
            parts: { model: 180, support: 10, prime_tower: 30, purges: 75, brim_skirt: 0, prime_line: 5 },
            total_grams: 300,
            waste_grams: 120,
            top_waste: [{ archive_id: 7, print_name: 'Tree', prints: 1, total_grams: 174.3, waste_grams: 76.1 }],
          },
        }),
      ),
    );

    render(<StatsPage />);

    expect(await screen.findByTestId('filament-not-in-part')).toHaveTextContent('Not in the part: 120.0 g (40%)');
    expect(screen.getByText('Completed prints with a breakdown: 3', { exact: false })).toBeInTheDocument();
    const most = screen.getByTestId('filament-most-waste');
    expect(within(most).getByText('Tree')).toBeInTheDocument();
    expect(within(most).getByText('76.1 g of 174.3 g (44%)')).toBeInTheDocument();
  });

  it('says so when no completed print has a breakdown', async () => {
    server.use(http.get('*/api/v1/archives/stats', () => HttpResponse.json({ ...baseStats, filament_breakdown: null })));

    render(<StatsPage />);

    expect(await screen.findByText('No completed print in this range has a breakdown yet.')).toBeInTheDocument();
  });
});
