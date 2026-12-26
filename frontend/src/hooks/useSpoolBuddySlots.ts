import { useMemo } from 'react';
import { useQueries, useQuery } from '@tanstack/react-query';
import { api, type Printer, type PrinterStatus } from '../api/client';
import { amsUnitSlotCount, getEmptySlotKind } from '../utils/amsHelpers';

/** A slot with a spool assigned, the same for the built-in inventory and Spoolman. */
export interface AssignedSlot {
  printerId: number;
  amsId: number;
  trayId: number;
  spoolId: number;
  assignedAt: string;
  /** Nothing has reached the printer yet, e.g. it was off (#3771). */
  notSent: boolean;
  /** Assigned to an empty slot: its settings go out when a spool is inserted. */
  waitsForInsert: boolean;
}

/**
 * The assigned slots of all printers, from the inventory in use. Always read
 * again: nothing announces that a printer that is back got its assignments.
 */
export function useAssignedSlots(spoolmanMode: boolean, enabled: boolean, refetchInterval: number | false = false) {
  const local = useQuery({
    queryKey: ['spool-assignments'],
    queryFn: () => api.getAssignments(),
    enabled: enabled && !spoolmanMode,
    refetchInterval,
    staleTime: 0,
  });
  const spoolman = useQuery({
    queryKey: ['spoolman-slot-assignments'],
    queryFn: () => api.getSpoolmanSlotAssignments(),
    enabled: enabled && spoolmanMode,
    refetchInterval,
    staleTime: 0,
  });
  const slots = useMemo((): AssignedSlot[] => {
    // A query that is off still answers with what another page has loaded.
    if (!enabled) return [];
    if (spoolmanMode) {
      return (spoolman.data ?? []).map((row) => ({
        printerId: row.printer_id,
        amsId: row.ams_id,
        trayId: row.tray_id,
        spoolId: row.spoolman_spool_id,
        assignedAt: row.assigned_at,
        notSent: row.pending_config,
        waitsForInsert: false,
      }));
    }
    return (local.data ?? []).map((row) => ({
      printerId: row.printer_id,
      amsId: row.ams_id,
      trayId: row.tray_id,
      spoolId: row.spool_id,
      assignedAt: row.created_at,
      // The backend keeps no fingerprint for what it could not send, and an
      // empty one for a slot that had no filament.
      notSent: row.fingerprint_type == null,
      waitsForInsert: row.fingerprint_type?.trim() === '',
    }));
  }, [enabled, spoolmanMode, local.data, spoolman.data]);
  return { slots, isFetched: spoolmanMode ? spoolman.isFetched : local.isFetched };
}

export interface PrinterChoice {
  id: number;
  name: string;
  online: boolean;
  /** Whether Bambuddy has seen the printer's slots since it started. */
  slotsKnown: boolean;
  /** AMS slots without a spool in them or assigned to them; null without an AMS. */
  freeSlots: number | null;
}

/** The external inputs don't count: they are nearly always empty. */
export function countFreeSlots(
  printerId: number,
  ams: PrinterStatus['ams'] | undefined,
  assigned: Pick<AssignedSlot, 'printerId' | 'amsId' | 'trayId'>[],
): number | null {
  if (!ams?.length) return null;
  const taken = new Set(
    assigned.filter((slot) => slot.printerId === printerId).map((slot) => `${slot.amsId}-${slot.trayId}`),
  );
  let free = 0;
  for (const unit of ams) {
    const count = amsUnitSlotCount(unit);
    for (const tray of unit.tray ?? []) {
      if (tray.id < count && getEmptySlotKind(tray) === 'physical' && !taken.has(`${unit.id}-${tray.id}`)) free += 1;
    }
  }
  return free;
}

/** The printers as the kiosk's assign screen offers them: the ones that are online first. */
export function usePrinterChoices(printers: Printer[], assigned: AssignedSlot[], enabled: boolean): PrinterChoice[] {
  const statuses = useQueries({
    queries: printers.map((printer) => ({
      queryKey: ['printerStatus', printer.id],
      queryFn: () => api.getPrinterStatus(printer.id),
      refetchInterval: 10000,
      enabled,
    })),
  });
  const choices = printers.flatMap((printer, i): PrinterChoice[] => {
    const { data: status, isPending } = statuses[i];
    if (isPending) return [];
    return [{
      id: printer.id,
      name: printer.name,
      online: !!status?.connected,
      slotsKnown: !!status?.ams?.length || !!status?.vt_tray?.length,
      freeSlots: countFreeSlots(printer.id, status?.ams, assigned),
    }];
  });
  return [...choices.filter((choice) => choice.online), ...choices.filter((choice) => !choice.online)];
}
