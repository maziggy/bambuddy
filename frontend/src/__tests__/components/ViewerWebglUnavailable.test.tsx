/**
 * A browser that cannot create a WebGL context (#3998).
 *
 * three.js throws from the WebGLRenderer constructor when no WebGL2 context
 * can be had (hardware acceleration off, too many live contexts). The throw
 * came out of a mount effect, so the whole page crashed instead of the
 * preview saying what was wrong. Both viewers must catch it and show a
 * message in their own area.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ controls: vi.fn() }));

vi.mock('three', async (importOriginal) => {
  const actual = await importOriginal<typeof import('three')>();
  class FailingWebGLRenderer {
    constructor() {
      throw new Error('Error creating WebGL context.');
    }
  }
  return { ...actual, WebGLRenderer: FailingWebGLRenderer };
});

vi.mock('three/examples/jsm/controls/OrbitControls.js', () => ({
  OrbitControls: class {
    constructor() {
      mocks.controls();
    }
    update() {}
    dispose() {}
  },
}));

vi.mock('../../api/client', () => ({
  getAuthToken: () => null,
}));

import { ModelViewer } from '../../components/ModelViewer';
import { GcodeToolpathViewer } from '../../components/GcodeToolpathViewer';

const MESSAGE = /The 3D preview needs WebGL/;

describe('viewers without WebGL (#3998)', () => {
  beforeEach(() => {
    mocks.controls.mockClear();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    // Keep the file load pending: the message must not depend on it.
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
    vi.restoreAllMocks();
  });

  it('model viewer shows a message instead of crashing', async () => {
    render(<ModelViewer url="/api/v1/library/files/1/download" fileType="3mf" />);

    expect(await screen.findByRole('alert')).toHaveTextContent(MESSAGE);
    // Setup stopped at the renderer: no controls, no spinner left behind.
    expect(mocks.controls).not.toHaveBeenCalled();
    expect(document.querySelector('.animate-spin')).toBeNull();
  });

  it('toolpath viewer shows a message instead of crashing', async () => {
    render(<GcodeToolpathViewer gcodeUrl="/api/v1/archives/1/gcode" />);

    expect(await screen.findByRole('alert')).toHaveTextContent(MESSAGE);
    expect(mocks.controls).not.toHaveBeenCalled();
    expect(document.querySelector('.animate-spin')).toBeNull();
  });
});
