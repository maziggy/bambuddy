/**
 * The slot cards stay inside the viewport. On a short screen (an 800 x 480
 * touch panel) a card is taller than the room above or below its slot, and
 * placing it there cut its top or bottom off.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '../utils';
import { FilamentHoverCard, EmptySlotHoverCard } from '../../components/FilamentHoverCard';

const data = {
  vendor: 'Bambu Lab' as const,
  profile: 'PLA Basic',
  colorName: 'Red',
  colorHex: 'FF0000',
  kFactor: '0.030',
  fillLevel: 75,
};

const CARD_HEIGHT = 400;

// The slot sits at the given height; every card measures CARD_HEIGHT tall.
function placeSlot(trigger: HTMLElement, top: number) {
  trigger.getBoundingClientRect = () =>
    ({ top, bottom: top + 60, left: 300, right: 360, width: 60, height: 60, x: 300, y: top, toJSON: () => ({}) }) as DOMRect;
}

function cardTop(text: string): number {
  const card = screen.getByText(text).closest('.fixed') as HTMLElement;
  return parseFloat(card.style.top);
}

describe('slot card position on a short screen', () => {
  const realInnerHeight = window.innerHeight;

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 480 });
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(CARD_HEIGHT);
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(208);
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: realInnerHeight });
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('keeps the top of a card above a low slot on screen', async () => {
    const { container } = render(
      <FilamentHoverCard data={data}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    const trigger = container.firstElementChild as HTMLElement;
    placeSlot(trigger, 300);
    fireEvent.mouseEnter(trigger);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('PLA Basic')).toBeInTheDocument());
    // Above the slot it would start at 300 - 400 - 8 = -108.
    await waitFor(() => expect(cardTop('PLA Basic')).toBe(8));
  });

  it('keeps the bottom of a card below a high slot on screen', async () => {
    const { container } = render(
      <FilamentHoverCard data={data}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    const trigger = container.firstElementChild as HTMLElement;
    placeSlot(trigger, 100);
    fireEvent.mouseEnter(trigger);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('PLA Basic')).toBeInTheDocument());
    // Below the slot it would start at 168 and end at 568, past the 480 px edge.
    await waitFor(() => expect(cardTop('PLA Basic')).toBe(480 - CARD_HEIGHT - 8));
  });

  it('leaves a card where it was when it fits', async () => {
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 1080 });
    const { container } = render(
      <FilamentHoverCard data={data}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    const trigger = container.firstElementChild as HTMLElement;
    placeSlot(trigger, 600);
    fireEvent.mouseEnter(trigger);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('PLA Basic')).toBeInTheDocument());
    await waitFor(() => expect(cardTop('PLA Basic')).toBe(600 - CARD_HEIGHT - 8));
  });

  it('keeps the top of an empty slot card on screen', async () => {
    const { container } = render(
      <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure: vi.fn() }}>
        <div>trigger</div>
      </EmptySlotHoverCard>,
    );
    const trigger = container.firstElementChild as HTMLElement;
    placeSlot(trigger, 300);
    fireEvent.mouseEnter(trigger);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Configure')).toBeInTheDocument());
    await waitFor(() => expect(cardTop('Configure')).toBe(8));
  });
});
