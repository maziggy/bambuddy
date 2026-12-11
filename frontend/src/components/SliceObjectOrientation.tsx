import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, RotateCcw } from 'lucide-react';
import { api } from '../api/client';
import {
  hasRotation,
  normalizeAngle,
  ZERO_ROTATION,
  type ObjectRotationMap,
  type RotationAngles,
} from '../utils/objectRotation';
import { Button } from './Button';
import { ModelViewer, type EditableModelObject } from './ModelViewer';
import { NumberInput } from './NumberInput';
import type { SliceSource } from './SliceModal';

interface SliceObjectOrientationProps {
  source: SliceSource;
  selectedPlateId: number | null;
  sliceAllPlates: boolean;
  rotations: ObjectRotationMap;
  disabled?: boolean;
  onRotationsChange: (rotations: ObjectRotationMap) => void;
}

export function SliceObjectOrientation({
  source,
  selectedPlateId,
  sliceAllPlates,
  rotations,
  disabled = false,
  onRotationsChange,
}: SliceObjectOrientationProps) {
  const { t } = useTranslation();
  const [objects, setObjects] = useState<EditableModelObject[]>([]);
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const [url, setUrl] = useState<string | null>(
    source.kind === 'libraryFile' ? api.getLibraryFileDownloadUrl(source.id) : null,
  );
  const [previewError, setPreviewError] = useState<string | null>(null);
  const fileType = source.filename.toLowerCase().endsWith('.stl') ? 'stl' : '3mf';

  useEffect(() => {
    let cancelled = false;
    setPreviewError(null);
    setObjects([]);
    setSelectedIndex(null);
    if (source.kind === 'libraryFile') {
      setUrl(api.getLibraryFileDownloadUrl(source.id));
    } else {
      setUrl(null);
      // Re-slicing uses the source 3MF when the archive has one. Besides being
      // the geometry the backend reads, this preserves matching build indexes.
      api.getArchiveCapabilities(source.id)
        .then((capabilities) => {
          if (cancelled) return;
          setUrl(capabilities.has_source
            ? api.getSource3mfDownloadUrl(source.id)
            : api.getArchiveDownload(source.id));
        })
        .catch((error: unknown) => {
          if (!cancelled) setPreviewError(error instanceof Error ? error.message : String(error));
        });
    }
    return () => { cancelled = true; };
  }, [source.kind, source.id]);

  const activeObjects = useMemo(() => {
    if (sliceAllPlates || selectedPlateId == null || !objects.some((object) => object.plateId != null)) {
      return objects;
    }
    const filtered = objects.filter((object) => object.plateId === selectedPlateId);
    return filtered.length > 0 ? filtered : objects;
  }, [objects, selectedPlateId, sliceAllPlates]);

  useEffect(() => {
    if (selectedIndex != null && activeObjects.some((object) => object.instanceIndex === selectedIndex)) return;
    setSelectedIndex(activeObjects[0]?.instanceIndex ?? null);
  }, [activeObjects, selectedIndex]);

  const changeRotation = (index: number, rotation: RotationAngles) => {
    const next = { ...rotations };
    if (hasRotation(rotation)) next[index] = rotation;
    else delete next[index];
    onRotationsChange(next);
  };

  const selectedObject = activeObjects.find((object) => object.instanceIndex === selectedIndex);
  const selectedRotation = (selectedIndex == null ? undefined : rotations[selectedIndex]) ?? ZERO_ROTATION;
  const objectLabel = (object: EditableModelObject) => object.name
    || t('slice.orientation.objectFallback', { index: object.instanceIndex + 1 });

  return (
    <section className="rounded-md border border-bambu-dark-tertiary bg-bambu-dark/20 p-3" aria-label={t('slice.orientation.title')}>
      <div className="flex items-start justify-between gap-3 mb-3">
        <div>
          <h4 className="text-sm text-white font-medium flex items-center gap-2">
            <Box className="w-4 h-4" />
            {t('slice.orientation.title')}
          </h4>
          <p className="text-xs text-bambu-gray/80 mt-1">{t('slice.orientation.hint')}</p>
        </div>
        {Object.keys(rotations).length > 0 && (
          <Button variant="secondary" size="sm" disabled={disabled} onClick={() => onRotationsChange({})}>
            <RotateCcw className="w-3.5 h-3.5" />
            {t('slice.orientation.resetAll')}
          </Button>
        )}
      </div>
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(16rem,2fr)]">
        <div className="relative min-h-[400px] overflow-hidden rounded-md border border-bambu-dark-tertiary bg-bambu-dark">
          {previewError ? (
            <div className="absolute inset-0 flex items-center justify-center p-4 text-sm text-red-400" role="alert">
              {t('slice.orientation.previewFailed', { error: previewError })}
            </div>
          ) : url ? (
            <ModelViewer
              url={url}
              fileType={fileType}
              selectedPlateId={sliceAllPlates ? null : selectedPlateId}
              rotationEditing={!disabled}
              objectRotations={rotations}
              selectedInstanceIndex={selectedIndex}
              onSelectInstance={setSelectedIndex}
              onObjectRotationChange={changeRotation}
              onEditableObjectsChange={setObjects}
              className="h-[400px]"
            />
          ) : null}
        </div>
        <div className="min-w-0 flex flex-col gap-3">
          <div className="max-h-40 overflow-y-auto flex flex-wrap gap-1.5" aria-label={t('slice.orientation.objects')}>
            {activeObjects.map((object) => (
              <button
                key={object.instanceIndex}
                type="button"
                disabled={disabled}
                onClick={() => setSelectedIndex(object.instanceIndex)}
                aria-pressed={selectedIndex === object.instanceIndex}
                className={`px-2 py-1 rounded text-xs border transition-colors disabled:opacity-50 ${
                  selectedIndex === object.instanceIndex
                    ? 'border-bambu-green bg-bambu-green/20 text-white'
                    : 'border-bambu-dark-tertiary text-bambu-gray hover:text-white'
                }`}
              >
                {objectLabel(object)}
                <span className="ml-1 text-bambu-gray/70">#{object.instanceIndex + 1}</span>
                {hasRotation(rotations[object.instanceIndex]) && <span className="ml-1 text-bambu-green">●</span>}
              </button>
            ))}
            {activeObjects.length === 0 && !previewError && (
              <p className="text-xs text-bambu-gray" role="status">{t('slice.orientation.empty')}</p>
            )}
          </div>
          {selectedObject && selectedIndex != null && (
            <div className="space-y-3 rounded-md border border-bambu-dark-tertiary p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm text-white truncate" title={objectLabel(selectedObject)}>
                  {objectLabel(selectedObject)}
                </span>
                <button
                  type="button"
                  disabled={disabled || !hasRotation(rotations[selectedIndex])}
                  onClick={() => changeRotation(selectedIndex, ZERO_ROTATION)}
                  className="text-xs text-bambu-gray hover:text-white disabled:opacity-40"
                >
                  {t('slice.orientation.resetObject')}
                </button>
              </div>
              {(['x', 'y', 'z'] as const).map((axis) => (
                <div key={`${selectedIndex}-${axis}`} className="grid grid-cols-[1.25rem_minmax(5rem,1fr)_auto_auto] items-center gap-1.5">
                  <label className="uppercase text-xs font-medium text-bambu-gray" htmlFor={`rotation-${selectedIndex}-${axis}`}>
                    {axis}
                  </label>
                  <NumberInput
                    id={`rotation-${selectedIndex}-${axis}`}
                    aria-label={t('slice.orientation.axisLabel', { axis: axis.toUpperCase() })}
                    value={selectedRotation[axis]}
                    integer={false}
                    step={1}
                    fallback={0}
                    disabled={disabled}
                    onChange={(value) => changeRotation(selectedIndex, { ...selectedRotation, [axis]: value })}
                    className="w-full px-2 py-1.5 rounded bg-bambu-dark border border-bambu-dark-tertiary text-white text-sm"
                  />
                  <button
                    type="button"
                    disabled={disabled}
                    aria-label={t('slice.orientation.rotateMinus', { axis: axis.toUpperCase(), degrees: 90 })}
                    onClick={() => changeRotation(selectedIndex, {
                      ...selectedRotation,
                      [axis]: normalizeAngle(selectedRotation[axis] - 90),
                    })}
                    className="px-2 py-1 rounded border border-bambu-dark-tertiary text-xs text-bambu-gray hover:text-white disabled:opacity-50"
                  >
                    −90°
                  </button>
                  <button
                    type="button"
                    disabled={disabled}
                    aria-label={t('slice.orientation.rotatePlus', { axis: axis.toUpperCase(), degrees: 90 })}
                    onClick={() => changeRotation(selectedIndex, {
                      ...selectedRotation,
                      [axis]: normalizeAngle(selectedRotation[axis] + 90),
                    })}
                    className="px-2 py-1 rounded border border-bambu-dark-tertiary text-xs text-bambu-gray hover:text-white disabled:opacity-50"
                  >
                    +90°
                  </button>
                </div>
              ))}
              <p className="text-xs text-bambu-gray/70">{t('slice.orientation.degreesHint')}</p>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
