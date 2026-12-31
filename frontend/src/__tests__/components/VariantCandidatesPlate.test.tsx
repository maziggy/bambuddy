import { describe, it, expect, vi } from 'vitest';
import { waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import { VariantCandidates, type VariantCandidate } from '../../components/PrintModal/VariantCandidates';

describe('VariantCandidates', () => {
  it('chooses the plate it shows when none was picked', async () => {
    server.use(
      http.get('/api/v1/library/files/:id/plates', () =>
        HttpResponse.json({
          is_multi_plate: true,
          plates: [
            { index: 1, name: 'Plate 1' },
            { index: 2, name: 'Plate 2' },
          ],
        }),
      ),
    );
    const onPlateChange = vi.fn();
    const candidates = [{ id: 7, filename: 'part.3mf', sliced_for_model: 'X1C' }] as VariantCandidate[];

    render(
      <VariantCandidates candidates={candidates} onReorder={vi.fn()} plateByFile={{}} onPlateChange={onPlateChange} />,
    );

    await waitFor(() => expect(onPlateChange).toHaveBeenCalledWith(7, 1));
  });
});

describe('VariantCandidates read-only (#3846)', () => {
  it("shows each queued alternative's plate and colours without offering a choice", async () => {
    server.use(
      http.get('/api/v1/library/files/:id/plates', () =>
        HttpResponse.json({
          is_multi_plate: true,
          plates: [1, 2].map((index) => ({
            index,
            name: index === 2 ? 'Gears' : null,
            filaments: [{ slot_id: 1, type: 'PLA', color: '#FFFFFF', used_grams: 10 }],
          })),
        }),
      ),
    );
    const onPlateChange = vi.fn();
    const candidates: VariantCandidate[] = [
      {
        id: 7,
        filename: 'part-p1s.3mf',
        sliced_for_model: 'P1S',
        plate_id: 2,
        filament_overrides: [
          {
            slot_id: 1, type: 'PETG', color: '#FF0000', color_name: 'Red',
            force_color_match: true, alt_colors: [{ color: '#0000FF', color_name: 'Blue' }],
          },
        ],
      },
    ];

    const { getByText, getByRole, queryByRole } = render(
      <VariantCandidates candidates={candidates} onReorder={vi.fn()} plateByFile={{}} onPlateChange={onPlateChange} readOnly />,
    );

    await waitFor(() => expect(getByText('Gears')).toBeInTheDocument());
    expect(getByRole('img', { name: /part-p1s\.3mf.*PETG Red or Blue/ })).toBeInTheDocument();
    expect(queryByRole('combobox')).toBeNull();
    expect(onPlateChange).not.toHaveBeenCalled();
  });
});
