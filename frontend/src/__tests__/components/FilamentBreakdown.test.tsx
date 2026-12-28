/**
 * Where a print's filament goes (#3781): each part with its grams and share,
 * named and marked with a glyph as well as a colour, then what does not end
 * up in the part.
 */

/// <reference types="@testing-library/jest-dom" />

import { describe, it, expect } from 'vitest';
import { screen, within } from '@testing-library/react';
import { render } from '../utils';
import { FilamentBreakdown } from '../../components/FilamentBreakdown';

const parts = { model: 98.2, support: 0, prime_tower: 25.4, purges: 50.4, brim_skirt: 0, prime_line: 0.4 };

describe('FilamentBreakdown', () => {
  it('shows each part with its grams and share', () => {
    render(<FilamentBreakdown parts={parts} totalGrams={174.4} wasteGrams={76.2} />);

    const purges = screen.getByTestId('filament-part-purges');
    expect(within(purges).getByText('Purges')).toBeInTheDocument();
    expect(within(purges).getByText('50.4 g')).toBeInTheDocument();
    expect(within(purges).getByText('29%')).toBeInTheDocument();
    expect(within(screen.getByTestId('filament-part-model')).getByText('In the part')).toBeInTheDocument();
    expect(within(screen.getByTestId('filament-part-support')).getByText('0.0 g')).toBeInTheDocument();
  });

  it('says how much is not in the part', () => {
    render(<FilamentBreakdown parts={parts} totalGrams={174.4} wasteGrams={76.2} />);

    expect(screen.getByTestId('filament-not-in-part')).toHaveTextContent('Not in the part: 76.2 g (44%)');
  });

  it('marks each part with a glyph, not colour alone', () => {
    render(<FilamentBreakdown parts={parts} totalGrams={174.4} wasteGrams={76.2} />);

    const glyphs = ['model', 'support', 'prime_tower', 'purges', 'brim_skirt', 'prime_line'].map(
      (part) => within(screen.getByTestId(`filament-part-${part}`)).getByText(/^[■▲◆●▼★]$/).textContent,
    );
    expect(new Set(glyphs).size).toBe(6);
  });

  it('describes the bar for screen readers', () => {
    render(<FilamentBreakdown parts={parts} totalGrams={174.4} wasteGrams={76.2} />);

    expect(screen.getByRole('img')).toHaveAccessibleName(
      'Filament by where it goes: In the part 98.2 g, Support 0.0 g, Prime tower 25.4 g, Purges 50.4 g, Brim and skirt 0.0 g, Prime line 0.4 g',
    );
  });

  it('shows kilograms for a large total', () => {
    render(<FilamentBreakdown parts={{ ...parts, model: 1500 }} totalGrams={1576.2} wasteGrams={76.2} />);

    expect(within(screen.getByTestId('filament-part-model')).getByText('1.5kg')).toBeInTheDocument();
  });
});
