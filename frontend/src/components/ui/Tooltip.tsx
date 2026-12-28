import { useRef, useState, type FocusEvent, type PointerEvent, type ReactNode } from 'react';
import type { Placement } from '@floating-ui/dom';

import { FloatingLayer } from './FloatingLayer';

export type TooltipProps = {
  /** Text shown while the child is hovered or focused. An empty label renders the child unchanged. */
  label: ReactNode;
  /** The single element the tooltip describes. Give it an accessible name of its own. */
  children: ReactNode;
  placement?: Placement;
  className?: string;
};

/**
 * A hover and focus tooltip that stays inside the viewport.
 *
 * This exists because a native `title` attribute cannot be positioned: the
 * browser anchors it at the element's top-left corner and lets it run past the
 * screen edge instead of flipping. `FloatingLayer` brings `flip` and `shift`,
 * so a tooltip on a swatch in the leftmost column stays whole.
 *
 * A tooltip is decoration, never the accessible name: pass `aria-label` on the
 * child so the control is announced without hovering it.
 */
export function Tooltip({ label, children, placement = 'top', className = '' }: TooltipProps) {
  const anchorRef = useRef<HTMLSpanElement>(null);
  const [open, setOpen] = useState(false);

  if (label === null || label === undefined || label === '') {
    return <>{children}</>;
  }

  return (
    <>
      <span
        ref={anchorRef}
        className="inline-flex"
        onPointerEnter={(event: PointerEvent<HTMLSpanElement>) => {
          if (event.pointerType === 'touch') return;
          setOpen(true);
        }}
        onPointerLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={(event: FocusEvent<HTMLSpanElement>) => {
          if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
          setOpen(false);
        }}
      >
        {children}
      </span>
      <FloatingLayer
        open={open}
        anchorRef={anchorRef}
        onDismiss={() => setOpen(false)}
        returnFocus={false}
        placement={placement}
        className={className}
      >
        <div role="tooltip" className="whitespace-nowrap px-2 py-1 text-xs text-white">
          {label}
        </div>
      </FloatingLayer>
    </>
  );
}
