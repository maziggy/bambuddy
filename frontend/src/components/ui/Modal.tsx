import { X } from 'lucide-react';
import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import { useBodyScrollLock } from '../../hooks/useBodyScrollLock';

import { IconButton } from './IconButton';
import { ScrollArea } from './ScrollArea';

export type ModalProps = {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  description?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  closeOnBackdrop?: boolean;
  closeDisabled?: boolean;
  closeLabel?: string;
  initialFocusRef?: RefObject<HTMLElement | null>;
  className?: string;
};

const FOCUSABLE_SELECTOR = [
  'button:not([disabled])',
  'a[href]',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

const focusableElements = (container: HTMLElement) =>
  Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (element) => element.getAttribute('aria-hidden') !== 'true' && !element.matches(':disabled'),
  );

export function Modal({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  closeOnBackdrop = true,
  closeDisabled = false,
  closeLabel = 'Close',
  initialFocusRef,
  className = '',
}: ModalProps) {
  const generatedId = useId().replace(/:/g, '');
  const titleId = `modal-${generatedId}-title`;
  const descriptionId = description ? `modal-${generatedId}-description` : undefined;
  const dialogRef = useRef<HTMLDivElement>(null);
  const previouslyFocused = useRef<HTMLElement | null>(null);

  // iOS does not resize the layout viewport for the on-screen keyboard — only
  // the visual viewport shrinks. Without this clamp, inputs in the lower half
  // of a tall dialog stay behind the keyboard while body scroll is locked.
  // --vv-h tracks visualViewport.height while the modal is open; engines
  // without visualViewport keep the previous geometry.
  const [visualViewportHeight, setVisualViewportHeight] = useState<number | null>(null);
  useEffect(() => {
    if (!open) {
      setVisualViewportHeight(null);
      return undefined;
    }
    const viewport = window.visualViewport;
    if (!viewport) return undefined;
    const sync = () => setVisualViewportHeight(viewport.height);
    sync();
    viewport.addEventListener('resize', sync);
    return () => {
      viewport.removeEventListener('resize', sync);
      setVisualViewportHeight(null);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return undefined;
    previouslyFocused.current = document.activeElement as HTMLElement | null;
    const dialog = dialogRef.current;
    if (dialog) {
      const focusable = focusableElements(dialog);
      const target =
        initialFocusRef?.current ??
        focusable.find((element) => !element.hasAttribute('data-modal-close')) ??
        focusable[0] ??
        dialog;
      target.focus();
    }

    return () => {
      previouslyFocused.current?.focus();
    };
  }, [initialFocusRef, open]);

  // Shared counter-based lock: an auto-opened modal can sit on top of the
  // compact drawer; whoever locked first must unlock last.
  useBodyScrollLock(open);

  if (!open) return null;

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!event.currentTarget.contains(event.target as Node)) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== 'Tab' || !dialogRef.current) return;

    const focusable = focusableElements(dialogRef.current);
    if (!focusable.length) {
      event.preventDefault();
      dialogRef.current.focus();
      return;
    }
    const current = document.activeElement as HTMLElement;
    const currentIndex = focusable.indexOf(current);
    const nextIndex = event.shiftKey
      ? currentIndex <= 0
        ? focusable.length - 1
        : currentIndex - 1
      : currentIndex < 0 || currentIndex === focusable.length - 1
        ? 0
        : currentIndex + 1;
    event.preventDefault();
    focusable[nextIndex].focus();
  };

  return createPortal(
    <div
      className="fixed inset-x-0 top-0 bottom-0 z-50 flex items-center justify-center bg-black/60 pt-[calc(1rem+var(--safe-top))] pb-[calc(1rem+var(--safe-bottom))] pl-[calc(1rem+var(--safe-left))] pr-[calc(1rem+var(--safe-right))]"
      style={(visualViewportHeight !== null
        ? { height: `${visualViewportHeight}px`, '--vv-h': `${visualViewportHeight}px` }
        : { '--vv-h': '100dvh' }) as unknown as CSSProperties}
      onPointerDown={(event) => {
        if (closeOnBackdrop && event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descriptionId}
        tabIndex={-1}
        className={`flex max-h-[min(90dvh,calc(var(--vv-h,100dvh)-2rem))] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-bambu-dark-tertiary bg-bambu-dark-secondary shadow-lg ${className}`}
        onKeyDown={handleKeyDown}
      >
        <div className="flex shrink-0 items-start justify-between gap-4 border-b border-bambu-dark-tertiary px-6 py-4">
          <div className="min-w-0">
            <h2 id={titleId} className="text-lg font-semibold text-white">
              {title}
            </h2>
            {description ? (
              <p id={descriptionId} className="mt-1 text-sm text-bambu-gray">
                {description}
              </p>
            ) : null}
          </div>
          <IconButton
            data-modal-close
            label={closeLabel}
            icon={X}
            size="sm"
            disabled={closeDisabled}
            onClick={onClose}
          />
        </div>
        <ScrollArea className="min-h-0 flex-1 p-6" scrollbar="thin">
          {children}
        </ScrollArea>
        {footer && (
          <div className="flex shrink-0 flex-wrap justify-end gap-3 border-t border-bambu-dark-tertiary px-4 py-3 sm:px-6">
            {footer}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
