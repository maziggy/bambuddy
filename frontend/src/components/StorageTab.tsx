import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useLocation } from 'react-router-dom';
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import {
  DndContext,
  DragOverlay,
  KeyboardSensor,
  PointerSensor,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
} from '@dnd-kit/core';
import type { Announcements, DragEndEvent, DragStartEvent } from '@dnd-kit/core';
import { AlertTriangle, Boxes, GripVertical, Loader2, MapPin, Pencil, Search } from 'lucide-react';
import { api, type InventorySpool, type LocationHASensorReading, type StorageLocation } from '../api/client';
import { Button } from './Button';
import { FilamentSwatch } from './FilamentSwatch';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { useUiSettings } from '../hooks/useUiSettings';
import { describeHASensorReading, iconForHASensor } from '../utils/haSensorDisplay';
import { inventoryLocationsQueryKey, invalidateInventoryLocations } from '../utils/inventoryQueries';
import { spoolMatchesQuery } from '../utils/inventorySearch';
import { locationLabelWithFreeSlots } from '../utils/locationLabels';
import {
  locationSensorReadingAlertStatus,
  locationSensorValueColorClass,
  useLocationSensorColorPrefs,
} from '../utils/locationSensorDefaults';

/** Box id for spools that have no storage location. */
const UNASSIGNED = 0;
/** A location can hold up to 1000 spools; the rest of the free slots are counted, not drawn. */
const MAX_FREE_TILES = 12;

interface StorageBox {
  /** Location id, or UNASSIGNED for the "no location" box. */
  id: number;
  name: string;
  /** Full path, for the search; the name for a top-level location. */
  path: string;
  /** Path of the location it sits in; '' at the top level and for "no location" (#4164). */
  group: string;
  maxSpools: number | null;
  spools: InventorySpool[];
}

/** The boxes under the location they sit in, top-level ones first, in path order. */
function groupBoxes(boxes: StorageBox[]): { key: string; boxes: StorageBox[] }[] {
  const groups = new Map<string, StorageBox[]>([['', []]]);
  for (const box of boxes) {
    const list = groups.get(box.group);
    if (list) list.push(box);
    else groups.set(box.group, [box]);
  }
  return [...groups.entries()].filter(([, list]) => list.length > 0).map(([key, list]) => ({ key, boxes: list }));
}

function remainingPercent(spool: InventorySpool): number {
  if (!spool.label_weight) return 0;
  return Math.max(0, Math.min(100, ((spool.label_weight - spool.weight_used) / spool.label_weight) * 100));
}

function spoolTitle(spool: InventorySpool): string {
  return [spool.brand, spool.material, spool.subtype].filter(Boolean).join(' ');
}

function isAlert(reading: LocationHASensorReading): boolean {
  const status = locationSensorReadingAlertStatus(reading);
  return status === 'above' || status === 'below';
}

function SensorRow({ readings }: { readings: LocationHASensorReading[] }) {
  const { t } = useTranslation();
  const prefs = useLocationSensorColorPrefs();
  if (readings.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 px-4 py-2 border-b border-bambu-dark-tertiary/60">
      {readings.map((reading) => {
        const Icon = iconForHASensor(reading);
        const status = locationSensorReadingAlertStatus(reading);
        const color = prefs.colorize
          ? locationSensorValueColorClass(status, prefs.aboveColor, prefs.belowColor, prefs.optimalColor) ||
            'text-bambu-gray'
          : 'text-bambu-gray';
        return (
          <span key={reading.id} className={`inline-flex items-center gap-1.5 text-sm ${color}`} title={reading.name}>
            <Icon className="w-4 h-4" />
            {describeHASensorReading(reading, t, { decimals: 1 })}
          </span>
        );
      })}
    </div>
  );
}

type DropState = 'idle' | 'target' | 'refused';

/** The card of one location (or the "no location" box); also a drop target for spools. */
function StorageCardFrame({
  boxId,
  highlighted,
  dropState,
  droppable,
  children,
}: {
  boxId: number;
  highlighted: boolean;
  dropState: DropState;
  droppable: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const { setNodeRef, isOver } = useDroppable({ id: `storage-drop-${boxId}`, data: { boxId }, disabled: !droppable });
  let border = 'border-bambu-dark-tertiary';
  if (highlighted) border = 'border-bambu-green ring-2 ring-bambu-green';
  else if (dropState === 'refused') {
    border = `border-dashed border-red-500/70 ${isOver ? 'ring-2 ring-red-500/60' : ''}`;
  } else if (dropState === 'target') {
    border = `border-dashed border-bambu-green/60 ${isOver ? 'ring-2 ring-bambu-green' : ''}`;
  }
  return (
    <section
      ref={setNodeRef}
      id={`location-${boxId}`}
      data-testid={`storage-box-${boxId}`}
      data-highlighted={highlighted ? 'true' : undefined}
      data-drop-state={dropState === 'idle' ? undefined : dropState}
      className={`relative rounded-xl border bg-bambu-dark-secondary transition-shadow ${border}`}
    >
      {dropState === 'refused' && (
        <span className="absolute left-1/2 top-0 z-10 -translate-x-1/2 -translate-y-1/2 rounded-full bg-red-900 px-2 py-0.5 text-xs text-red-300">
          {t('storage.dropFull')}
        </span>
      )}
      {children}
    </section>
  );
}

/** A spool tile that can be dragged to another card by its grip, or with the keyboard. */
function DraggableSpoolTile({
  spool,
  draggable,
  ringed,
  dimmed,
  children,
}: {
  spool: InventorySpool;
  draggable: boolean;
  ringed: boolean;
  dimmed: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, isDragging } = useDraggable({
    id: `storage-drag-${spool.id}`,
    data: { spoolId: spool.id },
    disabled: !draggable,
  });
  return (
    <div
      ref={setNodeRef}
      id={`storage-spool-${spool.id}`}
      data-highlighted={ringed ? 'true' : undefined}
      className={`relative flex flex-col gap-2 rounded-lg border bg-bambu-dark p-2 min-w-0 transition-shadow ${
        ringed ? 'border-bambu-green ring-2 ring-bambu-green' : 'border-bambu-dark-tertiary'
      } ${dimmed ? 'opacity-30' : ''} ${isDragging ? 'opacity-40' : ''}`}
    >
      {children}
      {draggable && (
        <button
          type="button"
          ref={setActivatorNodeRef}
          {...attributes}
          {...listeners}
          aria-label={t('storage.dragHandle', { id: spool.id })}
          title={t('storage.dragHandle', { id: spool.id })}
          className="absolute right-1.5 top-1.5 touch-none cursor-grab rounded p-0.5 text-bambu-gray hover:text-white active:cursor-grabbing"
        >
          <GripVertical className="h-4 w-4" />
        </button>
      )}
    </div>
  );
}

interface StorageTabProps {
  /** The inventory's spools; archived ones are left out here. */
  spools: InventorySpool[];
  spoolsLoading: boolean;
  /** Spoolman-backed inventory: spools are moved through the Spoolman endpoint. */
  spoolmanMode: boolean;
  onEditSpool: (spool: InventorySpool) => void;
  onEditLocation: (location: StorageLocation) => void;
  onManageLocations: () => void;
}

/**
 * The Storage tab of the inventory: one card per storage location with its
 * spools and free slots, so the locations can be compared side by side.
 * A link with #location-<id> or #location-<id>-spool-<spoolId> scrolls to it.
 */
export function StorageTab({
  spools,
  spoolsLoading,
  spoolmanMode,
  onEditSpool,
  onEditLocation,
  onManageLocations,
}: StorageTabProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  const canUpdate = hasPermission('inventory:update');
  const { data: uiSettings } = useUiSettings();
  const { hash, key: navigationKey } = useLocation();

  const [search, setSearch] = useState('');
  const [onlyAlerts, setOnlyAlerts] = useState(false);
  const [onlyFree, setOnlyFree] = useState(false);
  const [highlightedId, setHighlightedId] = useState<number | null>(null);
  const [highlightedSpoolId, setHighlightedSpoolId] = useState<number | null>(null);
  const [dragSpoolId, setDragSpoolId] = useState<number | null>(null);
  // The link a jump has already been done for, so a refetch does not scroll again.
  const jumpedLinkRef = useRef<string | null>(null);

  const { data: locations = [], isLoading: locationsLoading } = useQuery({
    queryKey: inventoryLocationsQueryKey,
    queryFn: api.getLocations,
  });
  const { data: sensors = [] } = useQuery({
    queryKey: ['locationHaSensors'],
    queryFn: () => api.getLocationHASensors(),
  });

  const sensorLocationIds = useMemo(() => Array.from(new Set(sensors.map((s) => s.location_id))), [sensors]);
  const pollMs = (uiSettings?.location_sensor_poll_interval || 120) * 1000;
  const readingQueries = useQueries({
    queries: sensorLocationIds.map((locationId) => ({
      queryKey: ['locationHaSensorReadings', locationId],
      queryFn: () => api.getLocationHASensorReadings(locationId, false),
      refetchInterval: pollMs,
    })),
  });
  const readingsByLocation: Record<number, LocationHASensorReading[]> = {};
  sensorLocationIds.forEach((id, i) => {
    const data = readingQueries[i]?.data;
    if (data) readingsByLocation[id] = data;
  });

  const activeSpools = useMemo(() => spools.filter((s) => !s.archived_at), [spools]);
  const dragSpool = dragSpoolId === null ? null : (activeSpools.find((s) => s.id === dragSpoolId) ?? null);

  const dndSensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(KeyboardSensor),
  );

  // A spool counts as placed only in a location this tab knows. In Spoolman mode
  // loading the spools can add locations the cached list does not have yet; such
  // a spool shows in "No location" until the list is refetched.
  const knownLocationIds = useMemo(() => new Set(locations.map((l) => l.id)), [locations]);
  const boxIdOf = useCallback(
    (spool: InventorySpool): number => {
      const id = spool.location_id ?? UNASSIGNED;
      return knownLocationIds.has(id) ? id : UNASSIGNED;
    },
    [knownLocationIds],
  );

  const unknownLocationKey = useMemo(() => {
    const ids = new Set<number>();
    for (const spool of activeSpools) {
      if (spool.location_id && !knownLocationIds.has(spool.location_id)) ids.add(spool.location_id);
    }
    return Array.from(ids)
      .sort((a, b) => a - b)
      .join(',');
  }, [activeSpools, knownLocationIds]);

  // Refetch the locations when the set of unknown ids changes. A refetch leaves the
  // key as it is when a location stays missing (deleted meanwhile), and isLoading
  // does not change on a refetch, so this runs once per set and cannot loop.
  useEffect(() => {
    if (!unknownLocationKey || locationsLoading) return;
    invalidateInventoryLocations(queryClient);
  }, [unknownLocationKey, locationsLoading, queryClient]);

  const boxes = useMemo<StorageBox[]>(() => {
    const byLocation = new Map<number, InventorySpool[]>();
    for (const spool of activeSpools) {
      const key = boxIdOf(spool);
      const list = byLocation.get(key);
      if (list) list.push(spool);
      else byLocation.set(key, [spool]);
    }
    const pathOf = new Map(locations.map((loc) => [loc.id, loc.path || loc.name]));
    const result: StorageBox[] = locations.map((loc) => ({
      id: loc.id,
      name: loc.name,
      path: loc.path || loc.name,
      group: loc.parent_id != null ? (pathOf.get(loc.parent_id) ?? '') : '',
      maxSpools: loc.max_spools,
      spools: byLocation.get(loc.id) ?? [],
    }));
    result.push({
      id: UNASSIGNED,
      name: '',
      path: '',
      group: '',
      maxSpools: null,
      spools: byLocation.get(UNASSIGNED) ?? [],
    });
    return result;
  }, [activeSpools, locations, boxIdOf]);

  const query = search.trim();
  const matchingSpoolIds = useMemo(() => {
    if (!query) return null;
    return new Set(activeSpools.filter((s) => spoolMatchesQuery(s, query)).map((s) => s.id));
  }, [activeSpools, query]);

  const visibleBoxes = boxes.filter((box) => {
    const isUnassigned = box.id === UNASSIGNED;
    // While a spool is dragged, "no location" is always there to drop it on.
    if (isUnassigned && dragSpool) return true;
    // The "no location" box only matters while something sits in it.
    if (isUnassigned && box.spools.length === 0) return false;
    if (onlyFree && (isUnassigned || box.maxSpools === null || box.spools.length >= box.maxSpools)) return false;
    if (onlyAlerts && !(readingsByLocation[box.id] ?? []).some(isAlert)) return false;
    if (matchingSpoolIds && !box.path.toLowerCase().includes(query.toLowerCase())) {
      if (!box.spools.some((s) => matchingSpoolIds.has(s.id))) return false;
    }
    return true;
  });

  const match = /^#location-(\d+)(?:-spool-(\d+))?$/.exec(hash);
  const targetId = match ? Number(match[1]) : null;
  const targetSpoolId = match?.[2] ? Number(match[2]) : null;
  const isLoading = spoolsLoading || locationsLoading;
  const linkKey = `${navigationKey}${hash}`;

  // Scroll to the linked spool (or to the card when no spool is given) once it
  // is rendered, and ring it for a moment. Filters are cleared first so the
  // target cannot be hidden.
  useEffect(() => {
    if (targetId === null || isLoading || jumpedLinkRef.current === linkKey) return;
    if (search || onlyAlerts || onlyFree) {
      setSearch('');
      setOnlyAlerts(false);
      setOnlyFree(false);
      return;
    }
    // Handled also when there is no card to go to (a deleted location, or the
    // "no location" box while it is empty), so the link does not keep clearing
    // the filters afterwards.
    jumpedLinkRef.current = linkKey;
    const boxEl = document.getElementById(`location-${targetId}`);
    if (!boxEl) return;
    // The spool only counts when it still sits in the linked location; if it
    // was moved meanwhile the jump falls back to the card.
    const spoolInBox =
      targetSpoolId !== null &&
      activeSpools.some((s) => s.id === targetSpoolId && boxIdOf(s) === targetId);
    const spoolEl = spoolInBox ? document.getElementById(`storage-spool-${targetSpoolId}`) : null;
    (spoolEl ?? boxEl).scrollIntoView({ behavior: 'smooth', block: 'center' });
    setHighlightedId(targetId);
    setHighlightedSpoolId(spoolEl ? targetSpoolId : null);
  }, [targetId, targetSpoolId, linkKey, isLoading, search, onlyAlerts, onlyFree, activeSpools, boxIdOf]);

  useEffect(() => {
    if (highlightedId === null) return;
    const timer = window.setTimeout(() => {
      setHighlightedId(null);
      setHighlightedSpoolId(null);
    }, 2000);
    return () => window.clearTimeout(timer);
  }, [highlightedId]);

  const moveMutation = useMutation({
    mutationFn: ({ spoolId, locationId }: { spoolId: number; locationId: number | null }) => {
      const data = { location_id: locationId };
      return spoolmanMode ? api.updateSpoolmanInventorySpool(spoolId, data) : api.updateSpool(spoolId, data);
    },
    onSuccess: () => {
      showToast(t('storage.moved'), 'success');
    },
    onError: (err: Error) => {
      showToast(err.message || t('storage.moveFailed'), 'error');
    },
    onSettled: () => {
      invalidateInventoryLocations(queryClient);
      queryClient.invalidateQueries({ queryKey: ['inventory-spools'] });
      queryClient.invalidateQueries({ queryKey: ['spoolman-inventory-spools'] });
    },
  });

  /** The one move call: "Move to" and a drop both go through it. */
  const moveSpool = (spoolId: number, locationId: number | null) => {
    moveMutation.mutate({ spoolId, locationId });
  };

  const isFull = (box: StorageBox) =>
    box.id !== UNASSIGNED && box.maxSpools !== null && box.spools.length >= box.maxSpools;
  const boxName = (id: unknown) =>
    id === UNASSIGNED ? t('storage.unassigned') : (locations.find((l) => l.id === id)?.name ?? '');

  const handleDragStart = (event: DragStartEvent) => {
    const spoolId = event.active.data.current?.spoolId;
    setDragSpoolId(typeof spoolId === 'number' ? spoolId : null);
  };

  const handleDragEnd = (event: DragEndEvent) => {
    setDragSpoolId(null);
    const spoolId = event.active.data.current?.spoolId;
    const targetId = event.over?.data.current?.boxId;
    if (!canUpdate || moveMutation.isPending) return;
    if (typeof spoolId !== 'number' || typeof targetId !== 'number') return;
    const spool = activeSpools.find((s) => s.id === spoolId);
    const target = boxes.find((b) => b.id === targetId);
    if (!spool || !target || boxIdOf(spool) === targetId) return;
    if (isFull(target)) {
      showToast(t('storage.dropRefused', { name: target.name }), 'error');
      return;
    }
    moveSpool(spoolId, targetId === UNASSIGNED ? null : targetId);
  };

  const announcements: Announcements = {
    onDragStart: ({ active }) => t('storage.announceStart', { id: active.data.current?.spoolId }),
    onDragOver: ({ active, over }) =>
      over ? t('storage.announceOver', { id: active.data.current?.spoolId, name: boxName(over.data.current?.boxId) }) : undefined,
    onDragEnd: ({ active, over }) =>
      over
        ? t('storage.announceDrop', { id: active.data.current?.spoolId, name: boxName(over.data.current?.boxId) })
        : t('storage.announceCancel', { id: active.data.current?.spoolId }),
    onDragCancel: ({ active }) => t('storage.announceCancel', { id: active.data.current?.spoolId }),
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-16 text-bambu-gray">
        <Loader2 className="w-6 h-6 animate-spin mr-2" />
        {t('common.loading')}
      </div>
    );
  }

  if (locations.length === 0) {
    return (
      <div className="text-center py-16 text-bambu-gray space-y-3">
        <p>{t('storage.noLocations')}</p>
        <Button onClick={onManageLocations}>{t('locations.add')}</Button>
      </div>
    );
  }

  const placed = activeSpools.filter((s) => boxIdOf(s) !== UNASSIGNED).length;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <div className="relative w-full sm:w-72">
          <Search className="w-4 h-4 text-bambu-gray absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('storage.searchPlaceholder')}
            className="w-full pl-9 pr-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:outline-none focus:border-bambu-green"
          />
        </div>
        <label className="inline-flex items-center gap-2 text-sm text-bambu-gray cursor-pointer">
          <input type="checkbox" checked={onlyAlerts} onChange={(e) => setOnlyAlerts(e.target.checked)} />
          {t('storage.filterAlerts')}
        </label>
        <label className="inline-flex items-center gap-2 text-sm text-bambu-gray cursor-pointer">
          <input type="checkbox" checked={onlyFree} onChange={(e) => setOnlyFree(e.target.checked)} />
          {t('storage.filterFree')}
        </label>
        <span className="text-sm text-bambu-gray sm:ml-auto">
          {t('storage.subtitle', { placed, total: activeSpools.length })}
        </span>
      </div>

      {visibleBoxes.length === 0 ? (
        <div className="text-center py-16 text-bambu-gray">{t('storage.noMatches')}</div>
      ) : (
        <DndContext
          sensors={dndSensors}
          accessibility={{ announcements, screenReaderInstructions: { draggable: t('storage.dragInstructions') } }}
          onDragStart={handleDragStart}
          onDragEnd={handleDragEnd}
          onDragCancel={() => setDragSpoolId(null)}
        >
          <div className="space-y-6">
            {groupBoxes(visibleBoxes).map((group) => (
              <div key={group.key || 'top'} data-testid={`storage-group-${group.key || 'top'}`} className="space-y-3">
                {group.key && (
                  <h3 className="flex items-center gap-2 text-sm font-medium text-bambu-gray">
                    <MapPin className="w-4 h-4 flex-shrink-0" />
                    <span className="truncate">{group.key}</span>
                  </h3>
                )}
              <div className="grid gap-4 grid-cols-1 lg:grid-cols-2 2xl:grid-cols-3 items-start">
                {group.boxes.map((box) => {
                  const isUnassigned = box.id === UNASSIGNED;
                  const location = locations.find((l) => l.id === box.id);
                  const count = box.spools.length;
                  const overBy = box.maxSpools !== null ? count - box.maxSpools : 0;
                  const freeSlots = Math.max(0, -overBy);
                  const shownFree = Math.min(freeSlots, MAX_FREE_TILES);
                  let dropState: DropState = 'idle';
                  if (dragSpool && boxIdOf(dragSpool) !== box.id) dropState = isFull(box) ? 'refused' : 'target';
                  return (
                    <StorageCardFrame
                      key={box.id}
                      boxId={box.id}
                      highlighted={highlightedId === box.id}
                      dropState={dropState}
                      droppable={canUpdate}
                    >
                      <header className="flex items-center justify-between gap-3 px-4 py-3 border-b border-bambu-dark-tertiary/60">
                        <h2 className="flex items-center gap-2 text-white font-semibold min-w-0">
                          {isUnassigned ? (
                            <Boxes className="w-4 h-4 text-bambu-gray flex-shrink-0" />
                          ) : (
                            <MapPin className="w-4 h-4 text-bambu-green flex-shrink-0" />
                          )}
                          <span className="truncate">{isUnassigned ? t('storage.unassigned') : box.name}</span>
                        </h2>
                        <div className="flex items-center gap-2 flex-shrink-0">
                          <span
                            className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs ${
                              overBy > 0 ? 'bg-red-500/15 text-red-400' : 'bg-bambu-dark-tertiary text-bambu-gray'
                            }`}
                            title={overBy > 0 ? t('locations.overLimit', { count: overBy }) : undefined}
                          >
                            {overBy > 0 && <AlertTriangle className="w-3 h-3" />}
                            {box.maxSpools !== null ? `${count} / ${box.maxSpools}` : count}
                          </span>
                          {canUpdate && location && (
                            <button
                              type="button"
                              onClick={() => onEditLocation(location)}
                              className="p-1.5 -mr-1.5 text-bambu-gray hover:text-bambu-green rounded"
                              title={t('locations.edit')}
                              aria-label={t('locations.editAria', { name: box.name })}
                            >
                              <Pencil className="w-4 h-4" />
                            </button>
                          )}
                        </div>
                      </header>

                      <SensorRow readings={readingsByLocation[box.id] ?? []} />

                      <div className="grid gap-2 p-3 grid-cols-[repeat(auto-fill,minmax(170px,1fr))]">
                        {box.spools.map((spool) => {
                          const percent = remainingPercent(spool);
                          const label = `${spoolTitle(spool)}${spool.color_name ? ` · ${spool.color_name}` : ''}`;
                          const ringed = highlightedSpoolId === spool.id;
                          return (
                            <DraggableSpoolTile
                              key={spool.id}
                              spool={spool}
                              draggable={canUpdate}
                              ringed={ringed}
                              dimmed={matchingSpoolIds !== null && !matchingSpoolIds.has(spool.id)}
                            >
                              <button
                                type="button"
                                disabled={!canUpdate}
                                onClick={() => onEditSpool(spool)}
                                title={`#${spool.id} ${label} — ${t('storage.remaining', { percent: Math.round(percent) })}`}
                                className={`flex items-center gap-2 min-w-0 text-left enabled:hover:text-bambu-green ${canUpdate ? 'pr-5' : ''}`}
                              >
                                <FilamentSwatch
                                  rgba={spool.rgba}
                                  extraColors={spool.extra_colors}
                                  effectType={spool.effect_type}
                                  subtype={spool.subtype}
                                  className="w-7 h-7 flex-shrink-0"
                                  effectSize="table"
                                />
                                <div className="min-w-0 flex-1">
                                  <div className="text-xs text-white truncate">{spoolTitle(spool) || `#${spool.id}`}</div>
                                  <div className="text-[11px] text-bambu-gray truncate">{spool.color_name ?? '—'}</div>
                                  <div className="mt-1 h-1 rounded bg-bambu-dark-tertiary overflow-hidden">
                                    <div
                                      className={`h-full ${percent < 15 ? 'bg-red-500' : percent < 40 ? 'bg-yellow-500' : 'bg-bambu-green'}`}
                                      style={{ width: `${percent}%` }}
                                    />
                                  </div>
                                </div>
                              </button>
                              {canUpdate && (
                                <select
                                  className="w-full px-2 py-1 bg-bambu-dark border border-bambu-dark-tertiary rounded text-bambu-gray text-xs focus:outline-none focus:border-bambu-green"
                                  value=""
                                  disabled={moveMutation.isPending}
                                  aria-label={t('storage.moveAria', { id: spool.id })}
                                  onChange={(e) => {
                                    const raw = e.target.value;
                                    if (!raw) return;
                                    moveSpool(spool.id, raw === 'none' ? null : Number(raw));
                                  }}
                                >
                                  <option value="">{t('storage.moveTo')}</option>
                                  {!isUnassigned && <option value="none">{t('storage.unassigned')}</option>}
                                  {locations
                                    .filter((target) => target.id !== box.id)
                                    .map((target) => (
                                      <option key={target.id} value={target.id}>
                                        {locationLabelWithFreeSlots(target, null, t)}
                                      </option>
                                    ))}
                                </select>
                              )}
                            </DraggableSpoolTile>
                          );
                        })}
                        {Array.from({ length: shownFree }, (_, i) => (
                          <div
                            key={`free-${i}`}
                            data-testid="storage-free-slot"
                            className="flex items-center justify-center rounded-lg border border-dashed border-bambu-dark-tertiary px-2 py-2 min-h-[56px] text-[11px] text-bambu-gray/60"
                          >
                            {t('storage.freeSlot')}
                            {i === shownFree - 1 && freeSlots > shownFree && ` +${freeSlots - shownFree}`}
                          </div>
                        ))}
                        {count === 0 && box.maxSpools === null && (
                          <div className="col-span-full text-center text-sm text-bambu-gray py-4">{t('storage.emptyBox')}</div>
                        )}
                      </div>
                    </StorageCardFrame>
                  );
                })}
              </div>
              </div>
            ))}
          </div>
          <DragOverlay>
            {dragSpool && (
              <div className="flex items-center gap-2 rounded-lg border border-bambu-green bg-bambu-dark p-2 shadow-lg">
                <FilamentSwatch
                  rgba={dragSpool.rgba}
                  extraColors={dragSpool.extra_colors}
                  effectType={dragSpool.effect_type}
                  subtype={dragSpool.subtype}
                  className="w-7 h-7 flex-shrink-0"
                  effectSize="table"
                />
                <span className="text-xs text-white">{spoolTitle(dragSpool) || `#${dragSpool.id}`}</span>
              </div>
            )}
          </DragOverlay>
        </DndContext>
      )}
    </div>
  );
}
