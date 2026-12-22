/**
 * prefersTouchUi: the pointer that last touched the page decides, and the
 * primary pointer before any pointer event.
 */

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { prefersTouchUi, __resetPointerTypeForTests } from '../../utils/touchUi';

function setPointer(matches: string[]) {
  window.matchMedia = ((query: string) => ({
    matches: matches.includes(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
}

function pointer(type: 'pointerdown' | 'pointermove', pointerType: string) {
  const e = new Event(type, { bubbles: true });
  Object.defineProperty(e, 'pointerType', { value: pointerType });
  document.body.dispatchEvent(e);
}

describe('prefersTouchUi', () => {
  const realMatchMedia = window.matchMedia;
  beforeEach(() => __resetPointerTypeForTests());
  afterEach(() => {
    window.matchMedia = realMatchMedia;
    __resetPointerTypeForTests();
  });

  it('follows the primary pointer before any input', () => {
    setPointer(['(pointer: coarse)', '(any-pointer: coarse)']);
    expect(prefersTouchUi()).toBe(true);
    setPointer(['(pointer: fine)', '(any-pointer: coarse)', '(any-pointer: fine)']);
    expect(prefersTouchUi()).toBe(false);
  });

  it('is on after a finger tap, even where the primary pointer reports fine', () => {
    // Chromium on a Raspberry Pi touch panel under cage.
    setPointer(['(pointer: fine)', '(any-pointer: coarse)', '(any-pointer: fine)']);
    pointer('pointerdown', 'touch');
    expect(prefersTouchUi()).toBe(true);
  });

  it('is off once a mouse or a pen is used', () => {
    setPointer(['(pointer: coarse)']);
    pointer('pointerdown', 'touch');
    pointer('pointermove', 'mouse');
    expect(prefersTouchUi()).toBe(false);
    pointer('pointerdown', 'pen');
    expect(prefersTouchUi()).toBe(false);
  });
});
