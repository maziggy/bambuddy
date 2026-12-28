import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { Tooltip } from '../../../components/ui';

let originalFullscreenDescriptor: PropertyDescriptor | undefined;
beforeEach(() => {
  originalFullscreenDescriptor = Object.getOwnPropertyDescriptor(document, 'fullscreenElement');
  Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => null });
});
afterEach(() => {
  if (originalFullscreenDescriptor) Object.defineProperty(document, 'fullscreenElement', originalFullscreenDescriptor);
  else Reflect.deleteProperty(document, 'fullscreenElement');
});

function renderTooltip(label: string) {
  return render(
    <Tooltip label={label}>
      <button type="button" aria-label={label}>
        swatch
      </button>
    </Tooltip>,
  );
}

describe('Tooltip', () => {
  it('keeps the accessible name on the control, not on the tooltip', () => {
    renderTooltip('Galaxy PLA (Bambu Lab — PLA)');

    const control = screen.getByRole('button', { name: 'Galaxy PLA (Bambu Lab — PLA)' });
    expect(control).toBeVisible();
    expect(control).not.toHaveAttribute('title');
  });

  it('shows no tooltip until the control is hovered', () => {
    renderTooltip('White');
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();

    fireEvent.pointerEnter(screen.getByRole('button', { name: 'White' }), { pointerType: 'mouse' });
    expect(screen.getByRole('tooltip')).toHaveTextContent('White');

    fireEvent.pointerLeave(screen.getByRole('button', { name: 'White' }));
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
  });

  it('shows the tooltip on keyboard focus and hides it on blur', () => {
    renderTooltip('Plain Red');

    fireEvent.focus(screen.getByRole('button', { name: 'Plain Red' }));
    expect(screen.getByRole('tooltip')).toHaveTextContent('Plain Red');

    fireEvent.blur(screen.getByRole('button', { name: 'Plain Red' }));
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
  });

  it('renders the child unchanged when there is no label', () => {
    render(
      <Tooltip label="">
        <button type="button" aria-label="bare">
          bare
        </button>
      </Tooltip>,
    );

    expect(screen.getByRole('button', { name: 'bare' })).toBeVisible();
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
  });
});
