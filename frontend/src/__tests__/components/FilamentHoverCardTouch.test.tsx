/**
 * On a touchscreen the slot card leads with Change filament and Spool from
 * inventory as large buttons, in place of the small Configure and Assign rows.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '../utils';
import { FilamentHoverCard, EmptySlotHoverCard } from '../../components/FilamentHoverCard';
import { __resetPointerTypeForTests } from '../../utils/touchUi';

const data = {
  vendor: 'Generic' as const,
  profile: 'Overture PLA',
  colorName: 'Black',
  colorHex: '000000',
  kFactor: '0.020',
  fillLevel: 50,
};

// on: the primary pointer is a touchscreen. secondary: a touchscreen is
// there, but the primary pointer is a mouse or touchpad.
function setTouch(on: boolean, secondary = false) {
  window.matchMedia = ((query: string) => ({
    matches: (on && query === '(pointer: coarse)') || ((on || secondary) && query === '(any-pointer: coarse)'),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
}

// A finger on the screen; jsdom has no PointerEvent to carry pointerType.
function touchDown(el: Element) {
  const ev = new Event('pointerdown', { bubbles: true, cancelable: true });
  Object.defineProperty(ev, 'pointerType', { value: 'touch' });
  el.dispatchEvent(ev);
}

describe('slot cards on a touchscreen', () => {
  const realMatchMedia = window.matchMedia;
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    __resetPointerTypeForTests();
  });
  afterEach(() => {
    window.matchMedia = realMatchMedia;
    __resetPointerTypeForTests();
    vi.useRealTimers();
  });

  it('a filled slot offers Change filament and Spool from inventory', async () => {
    setTouch(true);
    const onConfigure = vi.fn();
    const onAssignSpool = vi.fn();
    const { container } = render(
      <FilamentHoverCard
        data={data}
        configureSlot={{ enabled: true, onConfigure }}
        inventory={{ assignedSpool: null, onAssignSpool }}
      >
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    fireEvent.mouseEnter(container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByTestId('slot-touch-actions')).toBeInTheDocument());
    expect(screen.queryByText('Configure')).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('Change filament'));
    expect(onConfigure).toHaveBeenCalled();
  });

  it('a filled slot with a mouse keeps the small rows', async () => {
    setTouch(false);
    const { container } = render(
      <FilamentHoverCard data={data} configureSlot={{ enabled: true, onConfigure: vi.fn() }}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    fireEvent.mouseEnter(container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Configure')).toBeInTheDocument());
    expect(screen.queryByText('Change filament')).not.toBeInTheDocument();
  });

  it('an empty slot offers the same two buttons', async () => {
    setTouch(true);
    const onAssignSpool = vi.fn();
    const { container } = render(
      <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure: vi.fn() }} onAssignSpool={onAssignSpool}>
        <div>trigger</div>
      </EmptySlotHoverCard>,
    );
    fireEvent.mouseEnter(container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Change filament')).toBeInTheDocument());
    fireEvent.click(screen.getByText('Spool from inventory'));
    expect(onAssignSpool).toHaveBeenCalled();
  });

  it('a filled slot on a laptop with a touchscreen keeps the small rows', async () => {
    setTouch(false, true);
    const { container } = render(
      <FilamentHoverCard data={data} configureSlot={{ enabled: true, onConfigure: vi.fn() }}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    fireEvent.mouseEnter(container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Configure')).toBeInTheDocument());
    expect(screen.queryByText('Change filament')).not.toBeInTheDocument();
  });

  it('a tap opens the large buttons where the primary pointer reports fine', async () => {
    // Chromium on a Raspberry Pi touch panel under cage reports a fine
    // primary pointer; the tap itself is a touch.
    setTouch(false, true);
    const onConfigure = vi.fn();
    const { container } = render(
      <FilamentHoverCard data={data} configureSlot={{ enabled: true, onConfigure }}>
        <div>trigger</div>
      </FilamentHoverCard>,
    );
    const trigger = container.firstElementChild as HTMLElement;
    touchDown(trigger);
    fireEvent.click(trigger);
    await waitFor(() => expect(screen.getByText('Change filament')).toBeInTheDocument());
    expect(screen.queryByText('Configure')).not.toBeInTheDocument();
  });
});
