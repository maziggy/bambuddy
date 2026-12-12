/**
 * How the toolpath viewer is sized (#2887).
 *
 * The viewer appends its canvas into the same element it measures with
 * `clientWidth`/`clientHeight` and watches with a ResizeObserver. If that
 * element can take its height from its contents, the canvas ends up sizing the
 * box that sizes the canvas: every resize grew the container, which fired the
 * observer, which resized again. On `/gcode-viewer` the page climbed about
 * 190px a second and never rendered a frame, because a fresh ~18-megapixel
 * buffer was allocated and cleared before the previous one could finish.
 *
 * jsdom does no layout, so the loop itself cannot be reproduced here. What can
 * be pinned down is the structure that makes it impossible: the canvas is out
 * of flow, so it contributes nothing to its parent's height, and the measured
 * element takes a definite height from the pane above it rather than a
 * percentage that resolves to `auto`.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';

// Everything three.js does here is arithmetic except creating a GL context,
// which jsdom has no answer for -- so only WebGLRenderer is replaced. Keeping
// Scene/PerspectiveCamera/GridHelper real means the component runs its actual
// setup path rather than one written for the test.
vi.mock('three', async (importOriginal) => {
  const actual = await importOriginal<typeof import('three')>();
  class FakeWebGLRenderer {
    domElement = document.createElement('canvas');
    setSize(width: number, height: number) {
      // Mirror three.js: the size is written onto the canvas as inline style,
      // which is what fed back into the container's height.
      this.domElement.style.width = `${width}px`;
      this.domElement.style.height = `${height}px`;
    }
    setPixelRatio() {}
    getDrawingBufferSize(size: InstanceType<typeof actual.Vector2>) {
      return size.set(this.domElement.width, this.domElement.height);
    }
    render() {}
    dispose() {}
    forceContextLoss() {}
  }
  return { ...actual, WebGLRenderer: FakeWebGLRenderer };
});

vi.mock('three/examples/jsm/controls/OrbitControls.js', () => ({
  OrbitControls: class {
    target = { copy() {} };
    enableDamping = false;
    dampingFactor = 0;
    update() {}
    dispose() {}
    addEventListener() {}
    removeEventListener() {}
  },
}));

import { GcodeToolpathViewer } from '../../components/GcodeToolpathViewer';
import PrintPlaybackModal from '../../components/PrintPlaybackModal';
import { preparePrintPlayback } from '../../lib/printPlayback';
import type { PlaybackResult } from '../../lib/printPlayback.worker';
import type { PlaybackControls } from '../../hooks/usePrintPlaybackScene';

const canvas = () => document.querySelector('canvas') as HTMLCanvasElement;

describe('GcodeToolpathViewer sizing', () => {
  beforeEach(() => {
    // Hold the component in its loading state so the canvas stays mounted;
    // an error would swap the whole tree for a message.
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise(() => {})),
    );
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('puts the canvas out of flow so it cannot size its own container', () => {
    render(<GcodeToolpathViewer gcodeUrl="/api/v1/archives/224/gcode" />);

    const element = canvas();
    expect(element).toBeTruthy();
    expect(element.style.position).toBe('absolute');
    // An in-flow canvas is `display: inline` by default, and the line box then
    // adds descender space on top of the height just set -- the ~33px per round
    // that drove the growth.
    expect(element.style.display).toBe('block');
    expect(element.style.inset).toBe('0');
  });

  it('measures an element with a definite height, not a percentage one', () => {
    render(<GcodeToolpathViewer gcodeUrl="/api/v1/archives/224/gcode" />);

    const measured = canvas().parentElement as HTMLElement;
    // `h-full` is `height: 100%`, which resolves to `auto` unless every ancestor
    // has a definite height -- on the full-page route none does. `inset-0`
    // against the positioned pane is definite whatever the page does.
    expect(measured.className).toContain('absolute');
    expect(measured.className).toContain('inset-0');
    expect(measured.className).not.toContain('h-full');
  });

  it('keeps the measured element inside a positioned pane', () => {
    const { container } = render(
      <GcodeToolpathViewer gcodeUrl="/api/v1/archives/224/gcode" className="flex-1 min-h-0" />,
    );

    // `inset-0` only means anything against a positioned ancestor; without the
    // `relative` pane the canvas would escape to the viewport.
    const pane = container.firstElementChild as HTMLElement;
    expect(pane.className).toContain('relative');
    expect(pane.className).toContain('flex-1');
    expect(pane.contains(canvas())).toBe(true);
  });

  it('clips the canvas to its pane so a stale width cannot reach the page (#3371)', () => {
    const { container } = render(
      <GcodeToolpathViewer gcodeUrl="/api/v1/archives/224/gcode" className="flex-1 min-h-0" />,
    );

    // The canvas width lags the container by one observer round. Unclipped, the
    // overflow gave `<main>` a scrollbar, which narrowed the container, which
    // shrank the canvas, which removed the scrollbar -- forever, on lg+ screens.
    const pane = container.firstElementChild as HTMLElement;
    expect(pane.className.split(/\s+/)).toContain('overflow-hidden');
  });

  it('uses the same canvas for an already prepared playback without fetching a second copy', () => {
    const path = preparePrintPlayback('M83\nG1 X1 Y2 Z0.2\nM73 L1\nG1 X20 E1');
    const controller: PlaybackControls['controller'] = { current: null };
    const { container, unmount } = render(<GcodeToolpathViewer playbackPath={path}
      playbackControls={{ controller, slider: { current: null },
        current: { current: { playing: false, speed: 1, minimized: false, layerDetail: 'auto' } }, onCompleted: vi.fn() }}
      onWebglError={vi.fn()} />);
    expect(container.querySelectorAll('canvas')).toHaveLength(1);
    expect(controller.current).not.toBeNull();
    expect(fetch).not.toHaveBeenCalled();
    unmount();
    expect(controller.current).toBeNull();
  });

  it('switches layer detail in the 3D window without reloading the toolpath', () => {
    let receiveResult: (result: PlaybackResult) => void = () => {};
    const request = vi.fn();
    vi.stubGlobal('Worker', class {
      onmessage?: (event: MessageEvent<PlaybackResult>) => void;
      constructor() {
        receiveResult = (data) => this.onmessage?.(new MessageEvent('message', { data }));
      }
      postMessage = request;
      terminate() {}
    });
    const path = preparePrintPlayback('M83\nG1 X1 Y2 Z0.2\nM73 L1\nG1 X20 E1');
    render(<PrintPlaybackModal title="Test print" url="/archive/gcode" onClose={vi.fn()} />);
    act(() => receiveResult({ path }));

    const group = within(screen.getByRole('group', { name: 'Layer display' }));
    const initialCanvas = canvas();
    expect(group.getByRole('button', { name: 'Auto', pressed: true })).toBeVisible();
    for (const [label, mode] of [['Layers', 'layers'], ['Smooth', 'smooth'], ['Auto', 'auto']]) {
      fireEvent.click(group.getByRole('button', { name: label }));
      expect(group.getByRole('button', { name: label, pressed: true })).toBeVisible();
      expect(localStorage.setItem).toHaveBeenLastCalledWith('print-playback-layer-detail', mode);
      expect(canvas()).toBe(initialCanvas);
    }
    expect(request).toHaveBeenCalledTimes(1);
  });
});
