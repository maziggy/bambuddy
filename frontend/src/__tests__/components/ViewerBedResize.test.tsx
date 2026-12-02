/**
 * The previews resize their bed in place when it arrives (#3813).
 *
 * The bed of a library or printer file comes with its plates, which can
 * answer after the model or the G-code has loaded. Both viewers used to build
 * their whole scene from it: a new bed tore down the WebGL renderer, reloaded
 * the model (another download) or left the G-code camera unframed at the
 * origin. Now the bed is replaced on its own.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render } from '@testing-library/react';

const made = vi.hoisted(() => ({ renderers: 0, grids: [] as number[] }));

vi.mock('three', async (importOriginal) => {
  const actual = await importOriginal<typeof import('three')>();
  class FakeWebGLRenderer {
    domElement = document.createElement('canvas');
    shadowMap = { enabled: false, type: 0 };
    outputColorSpace = '';
    toneMapping = 0;
    toneMappingExposure = 1;
    constructor() {
      made.renderers += 1;
    }
    setSize() {}
    setPixelRatio() {}
    render() {}
    dispose() {}
  }
  class FakePMREMGenerator {
    fromScene() {
      return { texture: new actual.Texture(), dispose() {} };
    }
    dispose() {}
  }
  class RecordingGridHelper extends actual.GridHelper {
    constructor(size?: number, divisions?: number, c1?: number, c2?: number) {
      super(size, divisions, c1, c2);
      made.grids.push(size ?? 0);
    }
  }
  return { ...actual, WebGLRenderer: FakeWebGLRenderer, PMREMGenerator: FakePMREMGenerator, GridHelper: RecordingGridHelper };
});

vi.mock('three/examples/jsm/controls/OrbitControls.js', () => ({
  OrbitControls: class {
    enableDamping = false;
    dampingFactor = 0;
    target = { set() {}, copy() {} };
    update() {}
    dispose() {}
    addEventListener() {}
    removeEventListener() {}
  },
}));

import { GcodeToolpathViewer } from '../../components/GcodeToolpathViewer';
import { ModelViewer } from '../../components/ModelViewer';
import { bedFromGcode } from '../../lib/gcodeToolpath';

const H2D = { x: 350, y: 320, z: 325 };

describe('viewer bed (#3813)', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    made.renderers = 0;
    made.grids = [];
    // Held pending: the scene is what is under test, not the file.
    fetchMock = vi.fn(() => new Promise(() => {}));
    vi.stubGlobal('fetch', fetchMock);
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

  it('the G-code viewer swaps its grid, not its renderer or its G-code', () => {
    const { rerender } = render(<GcodeToolpathViewer gcodeUrl="/api/v1/library/files/7/gcode" />);
    rerender(<GcodeToolpathViewer gcodeUrl="/api/v1/library/files/7/gcode" buildVolume={H2D} />);
    expect(made.renderers).toBe(1);
    expect(made.grids).toEqual([256, 350]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('the G-code viewer takes the bed the G-code states', async () => {
    const gcode = '; printable_area = 0x0,350x0,350x320,0x320\n; printable_height = 325\nG28\n';
    fetchMock.mockImplementation(() => Promise.resolve(new Response(gcode, { status: 200 })));
    render(<GcodeToolpathViewer gcodeUrl="/api/v1/printers/1/files/gcode?path=/cache/part.gcode" />);
    await vi.waitFor(() => expect(made.grids).toEqual([256, 350]));
    expect(made.renderers).toBe(1);
  });

  it('the model viewer resizes its bed without loading the model again', () => {
    const { rerender } = render(<ModelViewer url="/api/v1/library/files/7/download" fileType="stl" />);
    rerender(<ModelViewer url="/api/v1/library/files/7/download" fileType="stl" buildVolume={H2D} />);
    expect(made.renderers).toBe(1);
    expect(made.grids).toEqual([256, 350]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('an unchanged bed of a new identity changes nothing', () => {
    const { rerender } = render(<ModelViewer url="/m.stl" fileType="stl" buildVolume={{ ...H2D }} />);
    rerender(<ModelViewer url="/m.stl" fileType="stl" buildVolume={{ ...H2D }} />);
    expect(made.grids).toEqual([350]);
    expect(made.renderers).toBe(1);
  });
});

describe('bedFromGcode (#3813)', () => {
  it('reads the bed a slicer wrote into the G-code', () => {
    const gcode = 'G28\n; printable_area = 0x0,350x0,350x320,0x320\n; printable_height = 325\n';
    expect(bedFromGcode(gcode)).toEqual({ x: 350, y: 320, z: 325, minX: 0, minY: 0 });
  });

  it('keeps an area that does not start at 0,0', () => {
    const gcode = '; printable_area = -10x-10,246x-10,246x246,-10x246\n';
    expect(bedFromGcode(gcode)).toEqual({ x: 256, y: 256, z: 256, minX: -10, minY: -10 });
  });

  it('says nothing for G-code without the setting, or with a broken one', () => {
    expect(bedFromGcode('G28\nG1 X10\n')).toBeNull();
    expect(bedFromGcode('; printable_area = 0x0,junk\n')).toBeNull();
  });
});
