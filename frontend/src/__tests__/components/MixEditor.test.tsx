/**
 * Tuning one mix in the Slice dialog (#3919): its shares, or a gradient's ends.
 * Every share stays at 1% or more, and the new color is Bambu Studio's.
 */

import { beforeAll, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { MixEditor } from '../../components/MixEditor';
import type { MixedFilament } from '../../types/plates';
import { loadMixRecipes } from '../../utils/filamentMixer';

const twoColor: MixedFilament = {
  slot_id: 6,
  type: 'PLA',
  color: '#6F517D',
  components: [2, 3],
  ratios: [0.5, 0.5],
  gradient: null,
};
const threeColor: MixedFilament = { ...twoColor, slot_id: 7, components: [2, 3, 4], ratios: [0.3, 0.3, 0.4] };
const gradient: MixedFilament = { ...twoColor, slot_id: 8, gradient: { start: 0.9, end: 0.1 } };
const parts = [
  { slotId: 2, color: '#0090DA', label: 'Blue' },
  { slotId: 3, color: '#E24585', label: 'Pink' },
  { slotId: 4, color: '#FCE300', label: 'Yellow' },
];

describe('MixEditor', () => {
  beforeAll(async () => {
    await loadMixRecipes();
  });

  it('a two-color mix is one slider', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={twoColor} parts={parts.slice(0, 2)} onChange={onChange} />);

    fireEvent.change(screen.getByRole('slider', { name: /Blue/ }), { target: { value: '40' } });

    expect(onChange).toHaveBeenLastCalledWith({ ratios: [0.4, 0.6], color: '#7B4D77' });
  });

  it('shows the new color beside the one before', () => {
    render(
      <MixEditor mix={twoColor} parts={parts.slice(0, 2)} edit={{ ratios: [0.4, 0.6], color: '#7B4D77' }} onChange={vi.fn()} />,
    );
    expect(screen.getByTestId('mix-before').style.background).toBe('rgb(111, 81, 125)');
    expect(screen.getByTestId('mix-after').style.background).toBe('rgb(123, 77, 119)');
  });

  it('keeps every share at 1% or more', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={twoColor} parts={parts.slice(0, 2)} onChange={onChange} />);
    const slider = screen.getByRole('slider', { name: /Blue/ }) as HTMLInputElement;

    expect(slider.min).toBe('1');
    expect(slider.max).toBe('99');
    fireEvent.change(slider, { target: { value: '0' } });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ ratios: [0.01, 0.99] }));
  });

  it('a three-color mix gives the last one the rest', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={threeColor} parts={parts} onChange={onChange} />);

    expect(screen.getAllByRole('spinbutton')).toHaveLength(2);
    expect(screen.getByText(/Yellow: 40%/)).toBeDefined();
    fireEvent.change(screen.getByRole('spinbutton', { name: /Pink/ }), { target: { value: '50' } });

    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ ratios: [0.3, 0.5, 0.2] }));
  });

  it('a three-color share cannot take the last one below 1%', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={threeColor} parts={parts} onChange={onChange} />);

    fireEvent.change(screen.getByRole('spinbutton', { name: /Pink/ }), { target: { value: '80' } });

    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ ratios: [0.3, 0.69, 0.01] }));
  });

  it('a gradient tunes its two ends and keeps its color', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={gradient} parts={parts.slice(0, 2)} onChange={onChange} />);

    fireEvent.change(screen.getByRole('slider', { name: /Start/ }), { target: { value: '80' } });

    // Studio colors a gradient as its ends at 50/50, whatever its range.
    expect(onChange).toHaveBeenLastCalledWith({ gradientRange: [0.8, 0.1], color: '#6F517D' });
  });

  it('resets to the project\'s mix', async () => {
    const onChange = vi.fn();
    render(
      <MixEditor mix={twoColor} parts={parts.slice(0, 2)} edit={{ ratios: [0.4, 0.6], color: '#7B4D77' }} onChange={onChange} />,
    );

    await userEvent.setup().click(screen.getByRole('button', { name: 'Reset' }));

    expect(onChange).toHaveBeenLastCalledWith(null);
  });

  it('a mix without usable shares starts from equal ones', () => {
    const onChange = vi.fn();
    render(<MixEditor mix={{ ...twoColor, ratios: [] }} parts={parts.slice(0, 2)} onChange={onChange} />);

    expect((screen.getByRole('slider', { name: /Blue/ }) as HTMLInputElement).value).toBe('50');
    fireEvent.change(screen.getByRole('slider', { name: /Blue/ }), { target: { value: '40' } });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ ratios: [0.4, 0.6] }));
  });
});
