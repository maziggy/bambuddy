import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SliceObjectOrientation } from '../../components/SliceObjectOrientation';
import type { EditableModelObject } from '../../components/ModelViewer';
import type { SliceRequest } from '../../api/client';
import type { ObjectPosition, ObjectPositionMap, ObjectRotationMap, RotationAngles } from '../../utils/objectRotation';

interface ViewerProps {
  url: string;
  fileType?: string;
  objectRotations: ObjectRotationMap;
  objectPositions: ObjectPositionMap;
  geometryEditing: boolean;
  rotationEditing: boolean;
  positionEditing: boolean;
  interactionMode: 'rotate' | 'move';
  selectedInstanceIndex: number | null;
  onSelectInstance: (index: number) => void;
  onObjectRotationChange: (index: number, rotation: RotationAngles) => void;
  onObjectPositionChange: (index: number, position: ObjectPosition) => void;
  onEditableObjectsChange: (objects: EditableModelObject[]) => void;
}

const viewerMock = vi.hoisted(() => ({ props: null as ViewerProps | null }));
vi.mock('../../components/ModelViewer', () => ({
  ModelViewer: (props: ViewerProps) => {
    viewerMock.props = props;
    return <div data-testid="orientation-viewer" />;
  },
}));

const apiMocks = vi.hoisted(() => ({
  getLibraryFileDownloadUrl: vi.fn(() => '/api/v1/library/files/100/download'),
  getArchiveCapabilities: vi.fn(),
  getSource3mfDownloadUrl: vi.fn(() => '/api/v1/archives/42/source-3mf'),
  getArchiveDownload: vi.fn(() => '/api/v1/archives/42/download'),
  previewLibraryGeometry: vi.fn(),
  previewArchiveGeometry: vi.fn(),
}));
vi.mock('../../api/client', () => ({ api: apiMocks }));
const { getLibraryFileDownloadUrl } = apiMocks;

interface HarnessProps {
  plate?: number | null;
  all?: boolean;
  autoOrient?: boolean;
  autoArrange?: boolean;
  copiesPlacement?: boolean;
  previewBody?: SliceRequest | null;
  filename?: string;
  initialRotations?: ObjectRotationMap;
  initialPositions?: ObjectPositionMap;
  archive?: boolean;
  hasSource?: boolean;
}

function Harness({
  plate = 1,
  all = false,
  autoOrient = false,
  autoArrange = false,
  copiesPlacement = false,
  previewBody = null,
  filename = 'copies.3mf',
  initialRotations = {},
  initialPositions = {},
  archive = false,
  hasSource,
}: HarnessProps) {
  const [rotations, setRotations] = useState<ObjectRotationMap>(initialRotations);
  const [positions, setPositions] = useState<ObjectPositionMap>(initialPositions);
  return (
    <>
      <output data-testid="rotation-state">{JSON.stringify(rotations)}</output>
      <output data-testid="position-state">{JSON.stringify(positions)}</output>
      <SliceObjectOrientation
        source={archive
          ? { kind: 'archive', id: 42, filename }
          : { kind: 'libraryFile', id: 100, filename }}
        selectedPlateId={plate}
        sliceAllPlates={all}
        rotations={rotations}
        positions={positions}
        autoOrient={autoOrient}
        autoArrange={autoArrange}
        copiesPlacement={copiesPlacement}
        hasSource={hasSource}
        onRotationsChange={setRotations}
        onPositionsChange={setPositions}
        getPreviewRequest={() => previewBody}
        previewSignature={previewBody ? JSON.stringify(previewBody) : ''}
      />
    </>
  );
}

const instances: EditableModelObject[] = [
  { instanceIndex: 0, name: 'Cube', plateId: 1 },
  { instanceIndex: 1, name: 'Cube', plateId: 1 },
];

function rotationState(): ObjectRotationMap {
  return JSON.parse(screen.getByTestId('rotation-state').textContent || '{}');
}

function positionState(): ObjectPositionMap {
  return JSON.parse(screen.getByTestId('position-state').textContent || '{}');
}

describe('SliceObjectOrientation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    viewerMock.props = null;
    getLibraryFileDownloadUrl.mockReturnValue('/api/v1/library/files/100/download');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('selects duplicate mesh instances independently for numeric and handle edits', () => {
    render(<Harness />);
    act(() => viewerMock.props!.onEditableObjectsChange(instances));

    expect(screen.getAllByRole('button', { name: /Cube/ })).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: /Cube #2/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Rotate X by +90 degrees' }));
    expect(rotationState()).toEqual({ 1: { x: 90, y: 0, z: 0 } });

    // An edit originating at TransformControls follows the same controlled
    // state path as the numeric buttons, without being applied twice.
    act(() => viewerMock.props!.onObjectRotationChange(1, { x: 90, y: 15, z: 0 }));
    expect(rotationState()).toEqual({ 1: { x: 90, y: 15, z: 0 } });
    expect(viewerMock.props!.objectRotations).toEqual({ 1: { x: 90, y: 15, z: 0 } });

    fireEvent.click(screen.getByRole('button', { name: 'Reset object' }));
    expect(rotationState()).toEqual({});
  });

  it('keeps original instance indexes when a plate filter changes the visible list', () => {
    render(<Harness plate={2} />);
    act(() => viewerMock.props!.onEditableObjectsChange([
      { instanceIndex: 0, name: 'First', plateId: 1 },
      { instanceIndex: 8, name: 'Second', plateId: 2 },
    ]));

    expect(screen.queryByRole('button', { name: /First/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Rotate X by +90 degrees' }));
    expect(rotationState()).toEqual({ 8: { x: 90, y: 0, z: 0 } });
  });

  it('retains edits across plates when slicing the whole project', () => {
    render(<Harness plate={1} all />);
    act(() => viewerMock.props!.onEditableObjectsChange([
      { instanceIndex: 0, name: 'First', plateId: 1 },
      { instanceIndex: 8, name: 'Second', plateId: 2 },
    ]));

    fireEvent.click(screen.getByRole('button', { name: /Second #9/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Rotate Z by +90 degrees' }));
    expect(rotationState()).toEqual({ 8: { x: 0, y: 0, z: 90 } });
    fireEvent.click(screen.getByRole('button', { name: 'Reset all changes' }));
    expect(rotationState()).toEqual({});
  });

  it('moves an independent instance by exact millimetre values', () => {
    render(<Harness />);
    act(() => viewerMock.props!.onEditableObjectsChange(instances));
    fireEvent.click(screen.getByRole('button', { name: 'Move' }));
    fireEvent.click(screen.getByRole('button', { name: /Cube #2/ }));
    fireEvent.change(screen.getByLabelText('Position X (mm)'), { target: { value: '12.5' } });
    fireEvent.change(screen.getByLabelText('Position Y (mm)'), { target: { value: '-8' } });

    expect(positionState()).toEqual({ 1: { x: 12.5, y: -8 } });
    act(() => viewerMock.props!.onObjectPositionChange(1, { x: 10, y: 20 }));
    expect(positionState()).toEqual({ 1: { x: 10, y: 20 } });
    fireEvent.click(screen.getByRole('button', { name: 'Rotate X by +90 degrees' }));
    expect(rotationState()).toEqual({ 1: { x: 90, y: 0, z: 0 } });
    expect(viewerMock.props!.objectRotations).toEqual({ 1: { x: 90, y: 0, z: 0 } });
    fireEvent.click(screen.getByRole('button', { name: 'Reset object' }));
    expect(positionState()).toEqual({});
    expect(rotationState()).toEqual({});
  });

  it('locks only the controls owned by the corresponding automatic option', () => {
    render(<Harness autoOrient autoArrange={false} />);
    act(() => viewerMock.props!.onEditableObjectsChange(instances));

    expect(screen.getByLabelText('X rotation in degrees')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Rotate' })).toBeDisabled();
    expect(viewerMock.props!.geometryEditing).toBe(true);
    expect(viewerMock.props!.rotationEditing).toBe(false);
    expect(viewerMock.props!.positionEditing).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Move' }));
    expect(viewerMock.props!.rotationEditing).toBe(false);
    expect(viewerMock.props!.positionEditing).toBe(true);
    expect(screen.getByLabelText('Position X (mm)')).toBeEnabled();
  });

  it('loads the actual preview and revokes its blob URL when replaced or closed', async () => {
    vi.useFakeTimers();
    const createObjectURL = vi.fn(() => 'blob:slicer-preview');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL });
    const previewBody: SliceRequest = {
      printer_preset: { source: 'local', id: '1' },
      process_preset: { source: 'local', id: '2' },
      filament_presets: [{ source: 'local', id: '3' }],
      auto_arrange: true,
    };
    apiMocks.previewLibraryGeometry.mockResolvedValue(new Blob(['actual-3mf']));
    const initialRotations = { 0: { x: 0, y: 0, z: 90 } };
    const initialPositions = { 0: { x: 10, y: -4 } };
    const view = render(<Harness
      autoArrange
      filename="one.stl"
      previewBody={previewBody}
      initialRotations={initialRotations}
      initialPositions={initialPositions}
    />);
    expect(viewerMock.props!.fileType).toBe('stl');
    expect(viewerMock.props!.geometryEditing).toBe(true);
    expect(viewerMock.props!.rotationEditing).toBe(true);
    expect(viewerMock.props!.objectRotations).toEqual(initialRotations);
    // Auto-arrange owns translations, so stale placement never overlays the
    // source geometry while the slicer generates its arranged result.
    expect(viewerMock.props!.objectPositions).toEqual({});

    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    vi.useRealTimers();
    await waitFor(() => expect(viewerMock.props!.url).toBe('blob:slicer-preview'));
    expect(viewerMock.props!.fileType).toBe('3mf');
    expect(viewerMock.props!.geometryEditing).toBe(false);
    expect(viewerMock.props!.rotationEditing).toBe(false);
    expect(viewerMock.props!.positionEditing).toBe(false);
    expect(viewerMock.props!.objectRotations).toEqual({});
    expect(viewerMock.props!.objectPositions).toEqual({});
    expect(apiMocks.previewLibraryGeometry).toHaveBeenCalledWith(
      100,
      previewBody,
      expect.any(AbortSignal),
    );

    view.unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:slicer-preview');
  });

  it('keeps automatic translation controls disabled while rotation remains editable', () => {
    render(<Harness autoArrange />);
    act(() => viewerMock.props!.onEditableObjectsChange(instances));
    expect(screen.getByRole('button', { name: 'Move' })).toBeDisabled();
    expect(screen.getByLabelText('X rotation in degrees')).toBeEnabled();
  });

  it('says the slicer places the copies when copies lock the moves (#3865)', () => {
    const view = render(<Harness />);
    act(() => viewerMock.props!.onEditableObjectsChange(instances));
    fireEvent.click(screen.getByRole('button', { name: 'Move' }));

    view.rerender(<Harness autoArrange copiesPlacement />);
    expect(screen.getByText(/The slicer places the copies when it slices/)).toBeInTheDocument();
    expect(screen.queryByText(/during preview and slicing/)).not.toBeInTheDocument();

    view.rerender(<Harness autoArrange />);
    expect(screen.getByText(/during preview and slicing/)).toBeInTheDocument();
  });

  it('does not substitute G-code or request a preview when the archive has no source', async () => {
    vi.useFakeTimers();
    render(<Harness archive hasSource={false} autoArrange previewBody={{
      printer_preset: { source: 'local', id: '1' },
      process_preset: { source: 'local', id: '2' },
      filament_presets: [{ source: 'local', id: '3' }],
      auto_arrange: true,
    }} />);

    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(apiMocks.getArchiveCapabilities).not.toHaveBeenCalled();
    expect(apiMocks.getArchiveDownload).not.toHaveBeenCalled();
    expect(apiMocks.previewArchiveGeometry).not.toHaveBeenCalled();
    expect(screen.queryByTestId('orientation-viewer')).toBeNull();
  });

  it('ignores a stale preview response after an options change', async () => {
    vi.useFakeTimers();
    const createObjectURL = vi.fn(() => 'blob:new-preview');
    vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL: vi.fn() });
    let resolveSlow: ((blob: Blob) => void) | undefined;
    apiMocks.previewLibraryGeometry
      .mockImplementationOnce(() => new Promise<Blob>((resolve) => { resolveSlow = resolve; }))
      .mockResolvedValueOnce(new Blob(['fresh-preview']));
    const firstBody: SliceRequest = {
      printer_preset: { source: 'local', id: '1' },
      process_preset: { source: 'local', id: '2' },
      filament_presets: [{ source: 'local', id: '3' }],
    };
    const secondBody: SliceRequest = { ...firstBody, auto_orient: true };
    const view = render(<Harness autoArrange previewBody={firstBody} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });

    view.rerender(<Harness autoArrange previewBody={secondBody} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(apiMocks.previewLibraryGeometry.mock.calls[0][2].aborted).toBe(true);

    resolveSlow!(new Blob(['stale-preview']));
    await view.rerender(<Harness autoArrange previewBody={secondBody} />);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect((await createObjectURL.mock.results[0].value) === 'blob:new-preview').toBe(true);
    expect(viewerMock.props!.url).toBe('blob:new-preview');
    view.unmount();
  });
});
