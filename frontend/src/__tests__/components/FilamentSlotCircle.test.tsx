/**
 * Tests for the FilamentSlotCircle component.
 */

import { describe, it, expect } from 'vitest';
import { screen } from '@testing-library/react';
import { render } from '../utils';
import { FilamentSlotCircle } from '../../components/FilamentSlotCircle';

function ring(container: HTMLElement): SVGElement {
  return container.querySelector('[data-ring]') as SVGElement;
}

/** The swatch's disc: the ring itself when solid, the circle under the dashes otherwise. */
function disc(container: HTMLElement): SVGCircleElement {
  return container.querySelector('circle') as SVGCircleElement;
}

/** Start and end points of each arc in a dashed ring's path, as [x, y] pairs. */
function arcEnds(path: SVGElement): Array<[[number, number], [number, number]]> {
  const d = path.getAttribute('d')!;
  return [...d.matchAll(/M([\d.]+) ([\d.]+)A[\d.]+ [\d.]+ 0 0 1 ([\d.]+) ([\d.]+)/g)].map((m) => [
    [Number(m[1]), Number(m[2])],
    [Number(m[3]), Number(m[4])],
  ]);
}

describe('FilamentSlotCircle', () => {
  it('renders the slot number', () => {
    render(<FilamentSlotCircle trayColor="FF0000" trayType="PLA" isEmpty={false} slotNumber={1} />);
    expect(screen.getByText('1')).toBeInTheDocument();
  });

  it('renders slot number for empty slot', () => {
    render(<FilamentSlotCircle isEmpty={true} slotNumber={3} />);
    expect(screen.getByText('3')).toBeInTheDocument();
  });

  it('draws an empty slot as a dashed grey ring, quieter when only reset', () => {
    const { container } = render(<FilamentSlotCircle isEmpty={true} slotNumber={1} />);
    expect(ring(container).getAttribute('stroke')).toBe('#666');
    expect(ring(container).getAttribute('data-dashes')).toBe('3');
    const { container: reset } = render(<FilamentSlotCircle isEmpty={true} emptyKind="reset" slotNumber={1} />);
    expect(ring(reset).getAttribute('stroke')).toBe('#3d3d3d');
  });

  it('spaces the three dashes evenly from 12 o\'clock, at any size', () => {
    const { container } = render(<FilamentSlotCircle isEmpty={true} slotNumber={1} size="md" className="" />);
    const arcs = arcEnds(ring(container));
    expect(arcs).toHaveLength(3);
    // Each dash starts a third of the way round from the last; the arcs are
    // geometry in the viewBox, so the spacing holds however large the box is.
    const angle = ([x, y]: [number, number]) => Math.atan2(y - 10, x - 10);
    expect(angle(arcs[0][0])).toBeCloseTo(-Math.PI / 2, 2);
    const third = (2 * Math.PI) / 3;
    const starts = arcs.map(([start]) => (angle(start) + 2 * Math.PI) % (2 * Math.PI));
    expect((starts[1] - starts[0] + 2 * Math.PI) % (2 * Math.PI)).toBeCloseTo(third, 2);
    expect((starts[2] - starts[1] + 2 * Math.PI) % (2 * Math.PI)).toBeCloseTo(third, 2);
  });

  it('keeps the ring 1 or 2 CSS px at every card size and inside the box', () => {
    const { container: filled } = render(
      <FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={1} size="md" className="" />
    );
    const { container: empty } = render(<FilamentSlotCircle isEmpty={true} slotNumber={2} size="md" className="" />);
    for (const [container, width] of [[filled, '1'], [empty, '2']] as const) {
      const r = ring(container);
      expect(r.getAttribute('vector-effect')).toBe('non-scaling-stroke');
      expect(r.getAttribute('stroke-width')).toBe(width);
    }
    // At the smallest md box (16px) the outer edge of the 2px ring is the box edge.
    const radius = Number(disc(empty).getAttribute('r'));
    expect(radius + (1 * 20) / 16).toBeCloseTo(10, 6);
  });

  it('keeps filled rings solid', () => {
    const { container } = render(<FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={1} />);
    expect(ring(container).tagName.toLowerCase()).toBe('circle');
    expect(ring(container).getAttribute('data-dashes')).toBeNull();
  });

  it('keeps the dashed amber ring for an assigned spool not configured yet', () => {
    const { container } = render(
      <FilamentSlotCircle isEmpty={true} pendingColor="FF0000FF" slotNumber={1} />
    );
    expect(ring(container).getAttribute('stroke')).toBe('#f59e0b');
    expect(ring(container).getAttribute('data-dashes')).toBe('3');
    expect(disc(container).getAttribute('fill')).toBe('#FF0000');
  });

  it('gives a dark fill a brighter border so it does not vanish into the card', () => {
    const { container: black } = render(
      <FilamentSlotCircle trayColor="000000FF" trayType="PLA" isEmpty={false} slotNumber={1} />
    );
    const { container: white } = render(
      <FilamentSlotCircle trayColor="FFFFFFFF" trayType="PLA" isEmpty={false} slotNumber={2} />
    );
    expect(ring(black).getAttribute('stroke')).toBe('rgba(255,255,255,0.35)');
    expect(ring(white).getAttribute('stroke')).toBe('rgba(255,255,255,0.1)');
  });

  it('is a true circle of the same size in every state', () => {
    const states = [
      <FilamentSlotCircle key="filled" trayColor="000000" trayType="PLA" isEmpty={false} slotNumber={1} />,
      <FilamentSlotCircle key="empty" isEmpty={true} slotNumber={2} />,
      <FilamentSlotCircle key="pending" isEmpty={true} pendingColor="00FF00" slotNumber={3} />,
    ];
    for (const state of states) {
      const { container } = render(state);
      const box = container.firstChild as HTMLElement;
      const classes = box.className.split(' ');
      // Square box that never shrinks, and a square viewBox: the SVG keeps the
      // circle round even if the layout squeezes the box.
      expect(classes).toEqual(expect.arrayContaining(['w-3.5', 'h-3.5', 'shrink-0']));
      expect(box.querySelector('svg')!.getAttribute('viewBox')).toBe('0 0 20 20');
      const c = disc(container);
      expect([c.getAttribute('cx'), c.getAttribute('cy')]).toEqual(['10', '10']);
    }
  });

  it('has a larger size for list rows and lets the caller drop the tile margins', () => {
    const { container } = render(
      <FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={1} size="md" className="" />
    );
    const classes = (container.firstChild as HTMLElement).className.split(' ');
    expect(classes).toEqual(expect.arrayContaining(['w-[var(--pc-i4,1rem)]', 'h-[var(--pc-i4,1rem)]']));
    expect(classes).not.toContain('mx-auto');
  });

  it('centres the number on its ink, not on its text box', () => {
    // Without a canvas (jsdom) the Inter Bold digit metrics are used: the baseline
    // drops by half the cap height so the digit's middle sits on the centre.
    render(<FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={4} />);
    const text = screen.getByText('4');
    const y = Number(text.getAttribute('y'));
    const fontSize = Number(text.getAttribute('font-size'));
    expect(y - (0.727 * fontSize) / 2).toBeCloseTo(10, 5);
    expect(text.getAttribute('text-anchor')).toBeNull();
  });

  it('uses a smaller number for two-character labels', () => {
    render(<FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={12} />);
    render(<FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={2} />);
    expect(Number(screen.getByText('12').getAttribute('font-size')))
      .toBeLessThan(Number(screen.getByText('2').getAttribute('font-size')));
  });

  it('sets the fill from trayColor', () => {
    const { container } = render(
      <FilamentSlotCircle trayColor="00FF00" trayType="PLA" isEmpty={false} slotNumber={2} />
    );
    expect(disc(container).getAttribute('fill')).toBe('#00FF00');
  });

  it('uses a dark fill when trayType is set but no color', () => {
    const { container } = render(<FilamentSlotCircle trayType="PLA" isEmpty={false} slotNumber={1} />);
    expect(disc(container).getAttribute('fill')).toBe('#333');
  });

  it('uses a transparent fill when empty and no type', () => {
    const { container } = render(<FilamentSlotCircle isEmpty={true} slotNumber={1} />);
    expect(disc(container).getAttribute('fill')).toBe('transparent');
  });

  it('uses black text on light filament colors', () => {
    render(<FilamentSlotCircle trayColor="FFFFFF" isEmpty={false} slotNumber={1} />);
    expect(screen.getByText('1').getAttribute('fill')).toBe('#000');
  });

  it('uses white text on dark filament colors', () => {
    render(<FilamentSlotCircle trayColor="000000" isEmpty={false} slotNumber={1} />);
    expect(screen.getByText('1').getAttribute('fill')).toBe('#fff');
  });

  it('picks black or white for the number by contrast ratio', () => {
    // Bambu's PLA Gray: mid-grey, where black reads better than white.
    render(<FilamentSlotCircle trayColor="8E9089FF" isEmpty={false} slotNumber={8} />);
    expect(screen.getByText('8').getAttribute('fill')).toBe('#000');
    // A dark blue keeps white.
    render(<FilamentSlotCircle trayColor="0A2989FF" isEmpty={false} slotNumber={3} />);
    expect(screen.getByText('3').getAttribute('fill')).toBe('#fff');
  });

  it('draws a clear spool see-through, not solid black (#1545)', () => {
    const { container } = render(
      <FilamentSlotCircle trayColor="00000000" trayType="PLA" isEmpty={false} slotNumber={1} />
    );
    expect(disc(container).getAttribute('fill')).toBe('#000000');
    expect(disc(container).getAttribute('fill-opacity')).toBe('0');
    // The card shows through, so the number and border are those of an unpainted disc.
    expect(screen.getByText('1').getAttribute('fill')).toBe('#fff');
    expect(ring(container).getAttribute('stroke')).toBe('rgba(255,255,255,0.1)');
  });

  it('keeps a translucent colour translucent', () => {
    const { container } = render(
      <FilamentSlotCircle trayColor="FF000080" trayType="PETG" isEmpty={false} slotNumber={2} />
    );
    expect(disc(container).getAttribute('fill')).toBe('#FF0000');
    expect(Number(disc(container).getAttribute('fill-opacity'))).toBeCloseTo(128 / 255, 3);
  });

  it('leaves an opaque colour without a fill-opacity', () => {
    const { container: six } = render(<FilamentSlotCircle trayColor="FF0000" isEmpty={false} slotNumber={1} />);
    const { container: eight } = render(<FilamentSlotCircle trayColor="FF0000FF" isEmpty={false} slotNumber={2} />);
    expect(disc(six).getAttribute('fill-opacity')).toBeNull();
    expect(disc(eight).getAttribute('fill-opacity')).toBeNull();
  });

  it('keeps the number of an empty slot white', () => {
    render(<FilamentSlotCircle isEmpty={true} slotNumber={1} />);
    expect(screen.getByText('1').getAttribute('fill')).toBe('#fff');
  });
});
