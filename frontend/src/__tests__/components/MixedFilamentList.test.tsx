/**
 * MixedFilamentList (#3901): a plate's mixed filaments, under its physical
 * ones, as a swatch and a recipe. Mixes are never slots, so nothing here picks.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { render } from '../utils';
import { MixedFilamentList } from '../../components/MixedFilamentList';
import type { MixedFilament } from '../../types/plates';

const filaments = [
  { slot_id: 1, color: '#FFFFFF' },
  { slot_id: 2, color: '#0090DA' },
  { slot_id: 3, color: '#E24585' },
  { slot_id: 5, color: '#000000' },
];
const labels = ['White', 'Cyan', 'Magenta', 'Black'];

const ratioMix: MixedFilament = {
  slot_id: 9,
  type: 'PLA',
  color: '#373737',
  components: [1, 5],
  ratios: [0.1, 0.9],
  gradient: null,
};
const gradientMix: MixedFilament = {
  slot_id: 6,
  type: 'PLA',
  color: '#6F517D',
  components: [2, 3],
  ratios: [0.5, 0.5],
  gradient: { start: 0.9, end: 0.1 },
};

describe('MixedFilamentList', () => {
  it('renders nothing without mixes', () => {
    // The test wrapper adds its own toast viewport, so look for the list's content.
    const empty = render(<MixedFilamentList mixes={[]} filaments={filaments} labels={labels} />);
    expect(screen.queryByText(/^Mixed filament/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('mix-swatch')).not.toBeInTheDocument();
    empty.unmount();

    render(<MixedFilamentList mixes={undefined} filaments={filaments} labels={labels} />);
    expect(screen.queryByText(/^Mixed filament/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('mix-swatch')).not.toBeInTheDocument();
  });

  it('never lays out more columns than there are mixes', () => {
    // A single mix takes the whole width rather than the first of several
    // 17rem columns, where a three-colour recipe wrapped half way.
    const one = render(<MixedFilamentList mixes={[ratioMix]} filaments={filaments} labels={labels} />);
    expect(screen.getByTestId('mix-grid').style.columnCount).toBe('1');
    one.unmount();

    render(<MixedFilamentList mixes={[ratioMix, gradientMix]} filaments={filaments} labels={labels} />);
    expect(screen.getByTestId('mix-grid').style.columnCount).toBe('2');
  });

  it('ratio row', () => {
    render(<MixedFilamentList mixes={[ratioMix]} filaments={filaments} labels={labels} />);

    expect(screen.getByText('Mixed filament · 1')).toBeInTheDocument();
    const row = screen.getByTestId('mix-row-9');
    expect(row).toHaveTextContent('White 10%');
    expect(row).toHaveTextContent('+');
    expect(row).toHaveTextContent('Black 90%');
  });

  it('lays many mixes out down the columns, with the count in the heading', () => {
    render(<MixedFilamentList mixes={[ratioMix, gradientMix]} filaments={filaments} labels={labels} />);

    expect(screen.getByText('Mixed filament · 2')).toBeInTheDocument();
    // Down each column, then across: CSS columns, each mix kept whole.
    const grid = screen.getByTestId('mix-grid');
    expect(grid.className).toContain('columns-[17rem]');
    expect(grid.className).not.toMatch(/(^| )grid( |$)/);
    expect(grid.children).toHaveLength(2);
    expect(screen.getByTestId('mix-row-9').className).toContain('break-inside-avoid');
  });

  it('a long recipe wraps under its first color, each "+" staying with the color after it', () => {
    const threeWay: MixedFilament = { ...ratioMix, components: [2, 3, 1], ratios: [0.4, 0.2, 0.4] };
    render(<MixedFilamentList mixes={[threeWay]} filaments={filaments} labels={labels} />);

    const row = screen.getByTestId('mix-row-9');
    // Swatch, then one block of parts: a wrapped line starts under the text, not under the swatch.
    expect(row.children).toHaveLength(2);
    expect(row.children[0]).toHaveAttribute('data-testid', 'mix-swatch');
    const parts = screen.getAllByTestId('mix-part');
    expect(parts.map((p) => p.textContent)).toEqual(['Cyan 40%', '+Magenta 20%', '+White 40%']);
    for (const part of parts) expect(part.className).toContain('whitespace-nowrap');
  });

  it('gradient row', () => {
    render(<MixedFilamentList mixes={[gradientMix]} filaments={filaments} labels={labels} />);

    const row = screen.getByTestId('mix-row-6');
    expect(row).toHaveTextContent('Cyan');
    expect(row).toHaveTextContent('→');
    expect(row).toHaveTextContent('Magenta');
    expect(row).toHaveTextContent('90% → 10%');
    const swatch = screen.getByTestId('mix-swatch');
    expect(swatch.style.backgroundImage).toContain('linear-gradient');
    // Painted from the border edge, so the far end can't repeat under the border.
    expect(swatch.style.backgroundOrigin).toBe('border-box');
  });

  it('a gradient swatch keeps its edges when its colors change', () => {
    // The gradient must start under the swatch's border: on the padding box it
    // repeats there and rims the swatch with the opposite end's color. The Slice
    // dialog recolors swatches after they render, which reset an inline origin.
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { rerender } = render(<MixedFilamentList mixes={[gradientMix]} filaments={filaments} labels={labels} />);
    rerender(
      <MixedFilamentList
        mixes={[gradientMix]}
        filaments={filaments.map((f) => (f.slot_id === 3 ? { ...f, color: '#EC008C' } : f))}
        labels={labels}
      />,
    );
    // A browser resets background-origin whenever React rewrites the background
    // shorthand, which React reports as a conflicting-style warning.
    expect(errors.mock.calls.flat().join(' ')).not.toMatch(/conflicting property/);
    errors.mockRestore();
    const swatch = screen.getByTestId('mix-swatch');
    expect(swatch.style.backgroundImage).toContain('linear-gradient');
    expect(swatch.style.backgroundOrigin).toBe('border-box');
  });
});
