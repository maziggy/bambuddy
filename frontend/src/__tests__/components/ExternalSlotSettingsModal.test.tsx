/**
 * The external slot editor (#3874) as a component.
 *
 * It is portaled to <body>, but React still bubbles a portal's events to the
 * component that rendered it: the printer card, whose click handler opens the
 * compact card. The backdrop stops the click there.
 */
import { describe, it, expect, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { ExternalSlotSettingsModal } from '../../components/ExternalSlotSettingsModal';

function renderInsideCard() {
  const onCardClick = vi.fn();
  const onClose = vi.fn();
  render(
    <div data-testid="card" onClick={onCardClick}>
      <ExternalSlotSettingsModal
        printerId={1}
        slots={[{ trayId: 254, defaultLabel: 'External' }]}
        settings={undefined}
        onClose={onClose}
      />
    </div>,
  );
  return { onCardClick, onClose };
}

describe('ExternalSlotSettingsModal (#3874)', () => {
  it('is portaled out of the card that renders it', async () => {
    renderInsideCard();
    const dialog = await screen.findByRole('dialog');
    expect(screen.getByTestId('card').contains(dialog)).toBe(false);
  });

  it('a backdrop click closes it and does not reach the card', async () => {
    const user = userEvent.setup();
    const { onCardClick, onClose } = renderInsideCard();
    const dialog = await screen.findByRole('dialog');

    await user.click(dialog.parentElement!);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onCardClick).not.toHaveBeenCalled();
  });

  it('a click inside the dialog neither closes it nor reaches the card', async () => {
    const user = userEvent.setup();
    const { onCardClick, onClose } = renderInsideCard();
    await user.click(await screen.findByLabelText('Name'));
    expect(onClose).not.toHaveBeenCalled();
    expect(onCardClick).not.toHaveBeenCalled();
  });
});
