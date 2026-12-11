/**
 * The previews draw the bed the file was prepared for (#3813).
 *
 * A library file, a printer file and the G-code viewer page all fell back to
 * a 256 x 256 mm bed, so a 300 mm part sliced for an H2D hung off the grid.
 * Each now passes the build volume its plates (or the archive capabilities)
 * report, and keeps the default when the file does not say.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ModelViewerModal } from '../../components/ModelViewerModal';
import { FileManagerModal } from '../../components/FileManagerModal';
import { GCodeViewerPage } from '../../pages/GCodeViewerPage';

type Volume = { x: number; y: number; z: number } | undefined;
const volumeText = (v: Volume) => (v ? `${v.x}x${v.y}x${v.z}` : 'default');

vi.mock('../../components/ModelViewer', () => ({
  ModelViewer: ({ buildVolume }: { buildVolume?: Volume }) => (
    <div data-testid="model-viewer" data-volume={volumeText(buildVolume)} />
  ),
}));
vi.mock('../../components/GcodeToolpathViewer', () => ({
  GcodeToolpathViewer: ({ buildVolume }: { buildVolume?: Volume }) => (
    <div data-testid="toolpath-viewer" data-volume={volumeText(buildVolume)} />
  ),
}));

const H2D = { x: 350, y: 320, z: 325 };

const plates = (build_volume: Volume | null) => ({
  file_id: 7,
  filename: 'h2d.gcode.3mf',
  is_multi_plate: false,
  plates: [],
  build_volume,
});

describe('preview bed size (#3813)', () => {
  const originalUrl = window.location.href;

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    window.history.pushState({}, '', originalUrl);
  });

  it('draws a library file on the bed it was sliced for', async () => {
    server.use(http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json(plates(H2D))));
    render(<ModelViewerModal libraryFileId={7} title="h2d" fileType="gcode.3mf" onClose={vi.fn()} />);
    const viewer = await screen.findByTestId('model-viewer');
    expect(viewer.getAttribute('data-volume')).toBe('350x320x325');
  });

  it('keeps the default bed for a library file that does not say', async () => {
    server.use(http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json(plates(null))));
    render(<ModelViewerModal libraryFileId={7} title="plain" fileType="3mf" onClose={vi.fn()} />);
    const viewer = await screen.findByTestId('model-viewer');
    expect(viewer.getAttribute('data-volume')).toBe('256x256x256');
  });

  it('draws a printer file on its bed in both tabs', async () => {
    server.use(
      http.get('/api/v1/printers/:id/files', () =>
        HttpResponse.json({
          files: [{ name: 'h2d.gcode.3mf', path: '/cache/h2d.gcode.3mf', size: 10, is_directory: false, mtime: null }],
        }),
      ),
      http.get('/api/v1/printers/:id/storage', () => HttpResponse.json({ used_bytes: 1, free_bytes: 1 })),
      http.get('/api/v1/printers/:id/files/plates', () =>
        HttpResponse.json({ printer_id: 1, path: '/cache/h2d.gcode.3mf', ...plates(H2D) }),
      ),
    );
    render(<FileManagerModal printerId={1} printerName="H2D" onClose={vi.fn()} />);
    await screen.findByText('h2d.gcode.3mf');
    fireEvent.click(screen.getByTitle('3D View'));
    // The bed comes with the plates, which can answer after the viewer mounts (#3893).
    await waitFor(() =>
      expect(screen.getByTestId('model-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
    fireEvent.click(screen.getByRole('button', { name: /G-code/i }));
    await waitFor(() =>
      expect(screen.getByTestId('toolpath-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
  });

  it('draws the G-code page of a library file on its bed', async () => {
    server.use(http.get('/api/v1/library/files/:id/plates', () => HttpResponse.json(plates(H2D))));
    window.history.pushState({}, '', '/gcode-viewer?library_file=7');
    render(<GCodeViewerPage />);
    await waitFor(() =>
      expect(screen.getByTestId('toolpath-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
  });

  it('draws the G-code page of an archive on its bed', async () => {
    server.use(
      http.get('/api/v1/archives/:id/capabilities', () =>
        HttpResponse.json({ has_model: true, has_gcode: true, has_source: false, build_volume: H2D, filament_colors: [] }),
      ),
    );
    window.history.pushState({}, '', '/gcode-viewer?archive=82');
    render(<GCodeViewerPage />);
    await waitFor(() =>
      expect(screen.getByTestId('toolpath-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
  });
});
