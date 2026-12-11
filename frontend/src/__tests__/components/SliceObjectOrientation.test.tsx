import { act, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SliceObjectOrientation } from '../../components/SliceObjectOrientation';
import type { EditableModelObject } from '../../components/ModelViewer';
import type { ObjectRotationMap, RotationAngles } from '../../utils/objectRotation';

interface ViewerProps {
  objectRotations: ObjectRotationMap;
  selectedInstanceIndex: number | null;
  onSelectInstance: (index: number) => void;
  onObjectRotationChange: (index: number, rotation: RotationAngles) => void;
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
}));
vi.mock('../../api/client', () => ({ api: apiMocks }));
const { getLibraryFileDownloadUrl } = apiMocks;

function Harness({ plate = 1, all = false }: { plate?: number | null; all?: boolean }) {
  const [rotations, setRotations] = useState<ObjectRotationMap>({});
  return (
    <>
      <output data-testid="rotation-state">{JSON.stringify(rotations)}</output>
      <SliceObjectOrientation
        source={{ kind: 'libraryFile', id: 100, filename: 'copies.3mf' }}
        selectedPlateId={plate}
        sliceAllPlates={all}
        rotations={rotations}
        onRotationsChange={setRotations}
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

describe('SliceObjectOrientation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    viewerMock.props = null;
    getLibraryFileDownloadUrl.mockReturnValue('/api/v1/library/files/100/download');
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
    fireEvent.click(screen.getByRole('button', { name: 'Reset all rotations' }));
    expect(rotationState()).toEqual({});
  });
});
