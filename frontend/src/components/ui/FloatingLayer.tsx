import {
  autoUpdate,
  computePosition,
  flip,
  offset,
  shift,
  size,
  type Placement,
} from '@floating-ui/dom';
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';

export type FloatingLayerProps = {
  open: boolean;
  anchorRef: RefObject<HTMLElement | null>;
  children: ReactNode;
  onDismiss: () => void;
  returnFocus?: boolean;
  className?: string;
  placement?: Placement;
  matchAnchorWidth?: boolean;
};

export function FloatingLayer({
  open,
  anchorRef,
  children,
  onDismiss,
  returnFocus = true,
  className = '',
  placement = 'bottom-start',
  matchAnchorWidth = false,
}: FloatingLayerProps) {
  const layerRef = useRef<HTMLDivElement>(null);
  const [portalContainer, setPortalContainer] = useState<Element | null>(null);

  useLayoutEffect(() => {
    if (!open) return undefined;
    const ownerDocument = anchorRef.current?.ownerDocument ?? document;
    const updatePortalContainer = () => {
      const fullscreenElement = ownerDocument.fullscreenElement;
      const anchor = anchorRef.current;
      // A body portal is outside the visible subtree when its anchor is fullscreen.
      setPortalContainer(fullscreenElement && anchor && fullscreenElement.contains(anchor)
        ? fullscreenElement
        : ownerDocument.body);
    };
    updatePortalContainer();
    ownerDocument.addEventListener('fullscreenchange', updatePortalContainer);
    return () => ownerDocument.removeEventListener('fullscreenchange', updatePortalContainer);
  }, [anchorRef, open]);

  useLayoutEffect(() => {
    if (!open) return undefined;
    const anchor = anchorRef.current;
    const layer = layerRef.current;
    if (!anchor || !layer) return undefined;

    return autoUpdate(anchor, layer, () => {
      void computePosition(anchor, layer, {
        placement,
        strategy: 'fixed',
        middleware: [
          offset(6),
          flip({ padding: 8 }),
          shift({ padding: 8 }),
          size({
            padding: 8,
            apply({ availableHeight, availableWidth, rects, elements }) {
              const width = Math.max(0, availableWidth);
              Object.assign(elements.floating.style, {
                maxHeight: `${Math.max(120, availableHeight)}px`,
                maxWidth: `${width}px`,
                width: matchAnchorWidth ? 'max-content' : '',
                minWidth: matchAnchorWidth ? `${Math.min(rects.reference.width, width)}px` : '',
              });
            },
          }),
        ],
      }).then(({ x, y }) => {
        // The 120px height floor can exceed the space beside the anchor. Overlap
        // the anchor then instead of leaving the first entries off-screen.
        const { height, bottom } = anchor.getBoundingClientRect();
        const anchorVisible = height > 0 && bottom > 0 && bottom - height < window.innerHeight;
        const top = anchorVisible
          ? Math.max(8, Math.min(y, window.innerHeight - layer.offsetHeight - 8))
          : y;
        Object.assign(layer.style, { left: `${x}px`, top: `${top}px` });
      });
    });
  }, [anchorRef, matchAnchorWidth, open, placement, portalContainer]);

  useEffect(() => {
    if (!open) return undefined;

    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && (anchorRef.current?.contains(target) || layerRef.current?.contains(target))) {
        return;
      }
      onDismiss();
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      onDismiss();
      if (returnFocus) anchorRef.current?.focus();
    };

    document.addEventListener('pointerdown', handlePointerDown, true);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown, true);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [anchorRef, onDismiss, open, returnFocus]);

  if (!open) return null;

  return createPortal(
    <div
      ref={layerRef}
      className={`fixed z-50 overflow-auto rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary shadow-xl ${className}`}
    >
      {children}
    </div>,
    portalContainer ?? document.body,
  );
}
