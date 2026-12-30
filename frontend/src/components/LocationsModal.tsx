import { useState, useEffect, useCallback } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, MapPin, Plus, Loader2, Pencil, Trash2, X } from 'lucide-react';
import { api, type StorageLocation } from '../api/client';
import { locationBranchIds, parseMaxSpools } from '../utils/locationLabels';
import { Button } from './Button';
import { ConfirmModal } from './ConfirmModal';
import { useToast } from '../contexts/ToastContext';
import { inventoryLocationsQueryKey, invalidateInventoryLocations } from '../utils/inventoryQueries';

interface LocationsModalProps {
  open: boolean;
  onClose: () => void;
  // Optional even with startCreating: a caller that just wants the inline
  // "create a location" dialog without picking one afterward can omit it.
  // The save always closes the modal regardless of whether this is set.
  onPickLocation?: (locationId: number) => void;
  startCreating?: boolean;
  /** Show only the editor for this location; saving or cancelling closes. */
  editLocation?: StorageLocation | null;
}

export function LocationsModal({
  open,
  onClose,
  onPickLocation,
  startCreating,
  editLocation = null,
}: LocationsModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();

  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<StorageLocation | null>(null);
  const [name, setName] = useState('');
  const [maxSpools, setMaxSpools] = useState('');
  // '' = top level; otherwise the id of the location it sits in (#4164).
  const [parentId, setParentId] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<StorageLocation | null>(null);
  const { data: locations = [], isLoading } = useQuery({
    queryKey: inventoryLocationsQueryKey,
    queryFn: api.getLocations,
    enabled: open,
  });

  const { data: locationSensors = [] } = useQuery({
    queryKey: ['locationHaSensors'],
    queryFn: () => api.getLocationHASensors(),
    enabled: open,
  });

  const sensorCountByLocation = locationSensors.reduce<Record<number, number>>((acc, sensor) => {
    acc[sensor.location_id] = (acc[sensor.location_id] ?? 0) + 1;
    return acc;
  }, {});

  const invalidate = () => {
    invalidateInventoryLocations(queryClient);
    queryClient.invalidateQueries({ queryKey: ['inventory-spools'] });
    queryClient.invalidateQueries({ queryKey: ['spoolman-inventory-spools'] });
    queryClient.invalidateQueries({ queryKey: ['locationHaSensors'] });
    queryClient.invalidateQueries({ queryKey: ['locationHaSensorReadings'] });
  };

  const saveMutation = useMutation({
    mutationFn: async () => {
      const trimmed = name.trim();
      if (!trimmed) throw new Error(t('locations.nameRequired'));
      const parsedMax = parseMaxSpools(maxSpools);
      if (parsedMax === undefined) {
        throw new Error(t('locations.maxSpoolsInvalid'));
      }
      // Only sent when set or changed: leaving it out keeps where a location sits.
      const parent_id = parentId ? Number(parentId) : null;
      if (editing) {
        const moved = parent_id !== (editing.parent_id ?? null);
        return api.updateLocation(editing.id, { name: trimmed, max_spools: parsedMax, ...(moved ? { parent_id } : {}) });
      }
      return api.createLocation({ name: trimmed, max_spools: parsedMax, ...(parent_id !== null ? { parent_id } : {}) });
    },
    onSuccess: (saved) => {
      showToast(t(editing ? 'locations.updated' : 'locations.created'), 'success');
      invalidate();
      // startCreating mode has no location-list view to fall back to (see the
      // render branch below and closeEditor's own unconditional onClose), so
      // a save here must always close — with or without onPickLocation, which
      // is optional by design for a caller that only wants location
      // management, not a picker. Gating this on onPickLocation being set
      // used to leave editorOpen false with open still true: nothing left to
      // render, but the caller never told to close.
      if (!editing && startCreating) {
        onPickLocation?.(saved.id);
        onClose();
        return;
      }
      if (editLocation) {
        onClose();
        return;
      }
      setEditorOpen(false);
      setEditing(null);
      setName('');
      setMaxSpools('');
      setParentId('');
    },
    onError: (err: Error) => {
      showToast(err.message || t('locations.saveFailed'), 'error');
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: number) => api.deleteLocation(id),
    onSuccess: () => {
      showToast(t('locations.deleted'), 'success');
      setDeleteTarget(null);
      invalidate();
    },
    onError: (err: Error) => {
      showToast(err.message || t('locations.deleteFailed'), 'error');
    },
  });

  const openCreate = () => {
    setEditing(null);
    setName('');
    setMaxSpools('');
    setParentId('');
    setEditorOpen(true);
  };

  useEffect(() => {
    if (open && startCreating) {
      setEditing(null);
      setName('');
      setMaxSpools('');
      setParentId('');
      setEditorOpen(true);
    }
  }, [open, startCreating]);

  const openEdit = (location: StorageLocation) => {
    setEditing(location);
    setName(location.name);
    setMaxSpools(location.max_spools === null ? '' : String(location.max_spools));
    setParentId(location.parent_id == null ? '' : String(location.parent_id));
    setEditorOpen(true);
  };

  useEffect(() => {
    if (open && editLocation) {
      setEditing(editLocation);
      setName(editLocation.name);
      setMaxSpools(editLocation.max_spools === null ? '' : String(editLocation.max_spools));
      setParentId(editLocation.parent_id == null ? '' : String(editLocation.parent_id));
      setEditorOpen(true);
    }
  }, [open, editLocation]);

  const closeEditor = useCallback(() => {
    if (saveMutation.isPending) return;
    if (startCreating || editLocation) {
      onClose();
      return;
    }
    setEditorOpen(false);
    setEditing(null);
    setName('');
    setMaxSpools('');
    setParentId('');
  }, [saveMutation.isPending, startCreating, editLocation, onClose]);

  // Esc closes the inner editor first; if it's closed, Esc closes the outer
  // modal — but only when neither save nor delete is mid-flight, so a stray
  // keypress during a network round-trip doesn't drop the user back into the
  // inventory page with an orphaned spinner.
  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (saveMutation.isPending || deleteMutation.isPending) return;
      if (editorOpen) {
        closeEditor();
      } else if (!deleteTarget) {
        onClose();
      }
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open, editorOpen, deleteTarget, saveMutation.isPending, deleteMutation.isPending, closeEditor, onClose]);

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    saveMutation.mutate();
  };

  if (!open) return null;

  const modalTitleId = 'locations-modal-title';
  const editorTitleId = 'location-editor-title';

  // A location can't sit inside itself or anything below it.
  const blockedParents = editing ? locationBranchIds(locations, editing.id) : new Set<number>();
  const parentOptions = locations.filter((loc) => !blockedParents.has(loc.id));

  const editorForm = (
    <form onSubmit={handleSave}>
      <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="location-name">
        {t('locations.name')}
      </label>
      <input
        id="location-name"
        type="text"
        maxLength={255}
        className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green mb-4"
        placeholder={t('locations.createPlaceholder')}
        value={name}
        onChange={(e) => setName(e.target.value)}
        autoFocus
      />
      <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="location-max-spools">
        {t('locations.maxSpools')}
      </label>
      <input
        id="location-max-spools"
        type="number"
        min={1}
        max={1000}
        step={1}
        className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green mb-1"
        placeholder={t('locations.maxSpoolsPlaceholder')}
        value={maxSpools}
        onChange={(e) => setMaxSpools(e.target.value)}
      />
      <p className="text-xs text-bambu-gray mb-4">{t('locations.maxSpoolsHint')}</p>
      <label className="block text-sm font-medium text-bambu-gray mb-1" htmlFor="location-parent">
        {t('locations.parent')}
      </label>
      <select
        id="location-parent"
        className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green mb-4"
        value={parentId}
        onChange={(e) => setParentId(e.target.value)}
      >
        <option value="">{t('locations.parentNone')}</option>
        {parentOptions.map((loc) => (
          <option key={loc.id} value={String(loc.id)}>
            {loc.path || loc.name}
          </option>
        ))}
      </select>
      <div className="flex justify-end gap-2">
        <Button type="button" variant="secondary" onClick={closeEditor}>
          {t('common.cancel')}
        </Button>
        <Button type="submit" disabled={saveMutation.isPending || !name.trim()}>
          {saveMutation.isPending && <Loader2 className="w-4 h-4 animate-spin" />}
          {t('common.save')}
        </Button>
      </div>
    </form>
  );

  if (startCreating || editLocation) {
    return editorOpen ? (
      <div className="fixed inset-0 z-50 flex items-center justify-center">
        <div className="absolute inset-0 bg-black/60" onClick={closeEditor} />
        <div
          className="relative w-full max-w-md mx-4 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl p-6 shadow-2xl"
          role="dialog"
          aria-modal="true"
          aria-labelledby={editorTitleId}
        >
          <h3 id={editorTitleId} className="text-lg font-semibold text-white mb-4">
            {editing ? t('locations.edit') : t('locations.add')}
          </h3>
          {editorForm}
        </div>
      </div>
    ) : null;
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center">
      <div
        className="absolute inset-0 bg-black/60"
        onClick={() => {
          if (saveMutation.isPending || deleteMutation.isPending) return;
          onClose();
        }}
      />
      <div
        className="relative w-full max-w-3xl mx-4 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl shadow-2xl max-h-[90vh] flex flex-col"
        role="dialog"
        aria-modal="true"
        aria-labelledby={modalTitleId}
      >
        <div className="flex items-center justify-between gap-4 px-6 py-4 border-b border-bambu-dark-tertiary">
          <div>
            <h2 id={modalTitleId} className="text-lg font-semibold text-white flex items-center gap-2">
              <MapPin className="w-5 h-5 text-bambu-green" />
              {t('locations.title')}
            </h2>
            <p className="text-bambu-gray text-sm mt-0.5">{t('locations.subtitle')}</p>
          </div>
          <div className="flex items-center gap-2">
            <Button onClick={openCreate}>
              <Plus className="w-4 h-4" />
              {t('locations.add')}
            </Button>
            <button
              type="button"
              className="p-1.5 text-bambu-gray hover:text-white rounded"
              onClick={onClose}
              aria-label={t('common.close')}
            >
              <X className="w-5 h-5" />
            </button>
          </div>
        </div>

        <div className="overflow-y-auto">
          {isLoading ? (
            <div className="flex items-center justify-center py-16 text-bambu-gray">
              <Loader2 className="w-6 h-6 animate-spin mr-2" />
              {t('common.loading')}
            </div>
          ) : locations.length === 0 ? (
            <div className="py-16 text-center text-bambu-gray">{t('locations.empty')}</div>
          ) : (
            <table className="w-full text-sm table-fixed">
              <thead>
                <tr className="border-b border-bambu-dark-tertiary text-left text-bambu-gray">
                  <th className="px-4 py-3 font-medium">{t('locations.name')}</th>
                  <th className="px-2 py-3 font-medium text-right w-24">{t('locations.sensors')}</th>
                  <th className="pl-[28px] pr-4 py-3 font-medium text-right w-28">{t('locations.spools')}</th>
                  <th className="px-4 py-3 font-medium text-right w-32">{t('common.actions')}</th>
                </tr>
              </thead>
              <tbody>
                {locations.map((loc) => {
                  const overBy = loc.max_spools ? loc.spool_count - loc.max_spools : 0;
                  return (
                    <tr
                      key={loc.id}
                      className="border-b border-bambu-dark-tertiary/60 hover:bg-bambu-dark-tertiary/30 cursor-pointer"
                      onClick={() => {
                        if (onPickLocation) {
                          onPickLocation(loc.id);
                          onClose();
                        }
                      }}
                    >
                      <td className="px-4 py-3 text-white font-medium truncate" title={loc.path || loc.name}>
                        {loc.path || loc.name}
                      </td>
                      <td className="px-2 py-3 text-right text-bambu-gray">{sensorCountByLocation[loc.id] ?? 0}</td>
                      <td className="pl-[28px] pr-4 py-3 text-right text-bambu-gray">
                        {overBy > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-red-400"
                            title={t('locations.overLimit', { count: overBy })}
                          >
                            <AlertTriangle className="w-3.5 h-3.5" />
                            {`${loc.spool_count} / ${loc.max_spools}`}
                          </span>
                        ) : loc.max_spools ? (
                          `${loc.spool_count} / ${loc.max_spools}`
                        ) : (
                          loc.spool_count
                        )}
                      </td>
                      <td className="px-4 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                        <div className="flex items-center justify-end gap-1">
                          <button
                            type="button"
                            className="p-1.5 text-bambu-gray hover:text-bambu-green rounded"
                            onClick={() => openEdit(loc)}
                            title={t('common.edit')}
                            aria-label={t('locations.editAria', { name: loc.name, defaultValue: `Edit ${loc.name}` })}
                          >
                            <Pencil className="w-4 h-4" />
                          </button>
                          <button
                            type="button"
                            className="p-1.5 text-bambu-gray hover:text-red-600 dark:hover:text-red-400 rounded disabled:opacity-40"
                            disabled={loc.spool_count > 0}
                            onClick={() => setDeleteTarget(loc)}
                            title={loc.spool_count > 0 ? t('locations.deleteBlocked') : t('common.delete')}
                            aria-label={t('locations.deleteAria', { name: loc.name, defaultValue: `Delete ${loc.name}` })}
                          >
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </div>

      {editorOpen && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center">
          <div className="absolute inset-0 bg-black/60" onClick={closeEditor} />
          <div
            className="relative w-full max-w-md mx-4 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-xl p-6 shadow-2xl"
            role="dialog"
            aria-modal="true"
            aria-labelledby={editorTitleId}
          >
            <h3 id={editorTitleId} className="text-lg font-semibold text-white mb-4">
              {editing ? t('locations.edit') : t('locations.add')}
            </h3>
            {editorForm}
          </div>
        </div>
      )}

      {deleteTarget && (
        <ConfirmModal
          title={t('locations.confirmDelete', { name: deleteTarget.name })}
          message={
            sensorCountByLocation[deleteTarget.id]
              ? t('locations.confirmDeleteMessageWithSensors')
              : t('locations.confirmDeleteMessage')
          }
          confirmText={t('common.delete')}
          variant="danger"
          isLoading={deleteMutation.isPending}
          onConfirm={() => deleteMutation.mutate(deleteTarget.id)}
          onCancel={() => setDeleteTarget(null)}
        />
      )}
    </div>
  );
}
