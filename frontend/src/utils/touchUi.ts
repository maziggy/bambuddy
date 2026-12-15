// A touchscreen gets the large-button slot controls: there is no keyboard
// for a search box and no mouse for small targets.
//
// The pointer that last touched the page decides: a finger tap gets them, a
// mouse or a pen does not. So a laptop or monitor with a touchscreen that is
// used with a mouse keeps the usual layout. The media queries can't tell the
// two apart everywhere: Chromium on a Raspberry Pi touch panel under cage
// (wlroots) reports the primary pointer as fine, and any-pointer as both
// coarse and fine, just as on a touch laptop. Before any pointer event, the
// primary pointer decides, (pointer: coarse), as on a phone.
let lastPointerType: string | null = null;

function recordPointer(e: PointerEvent) {
  if (e.pointerType) lastPointerType = e.pointerType;
}

if (typeof window !== 'undefined') {
  window.addEventListener('pointerdown', recordPointer, { capture: true, passive: true });
  window.addEventListener('pointermove', recordPointer, { capture: true, passive: true });
}

export function prefersTouchUi(): boolean {
  if (typeof window === 'undefined') return false;
  if (lastPointerType) return lastPointerType === 'touch';
  return !!window.matchMedia?.('(pointer: coarse)')?.matches;
}

export function __resetPointerTypeForTests() {
  lastPointerType = null;
}
