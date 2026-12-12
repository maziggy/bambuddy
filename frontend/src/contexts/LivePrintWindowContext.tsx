import { createContext, lazy, Suspense, useCallback, useContext, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useLocation } from 'react-router-dom';
import { api } from '../api/client';
import { useAuth } from './AuthContext';
import type { LivePrintPlayback } from '../lib/printPlaybackTimeline';

const PrintPlaybackModal = lazy(() => import('../components/PrintPlaybackModal'));

interface PrintJob {
  printerId: number;
  archiveId: number | null;
  plate: number | null;
  title: string;
}

const LivePrintWindowContext = createContext<((job: PrintJob) => void) | null>(null);

export function useOpenLivePrintWindow() {
  return useContext(LivePrintWindowContext);
}

export function LivePrintWindowProvider({ children }: { children: ReactNode }) {
  const onPrintersPage = useLocation().pathname === '/';
  const [jobs, setJobs] = useState<PrintJob[]>([]);
  const open = useCallback((job: PrintJob) => {
    setJobs((current) => [...current.filter((item) => item.printerId !== job.printerId), job]);
  }, []);
  const close = useCallback((printerId: number) => {
    setJobs((current) => current.filter((job) => job.printerId !== printerId));
  }, []);
  const focus = useCallback((printerId: number) => {
    setJobs((current) => {
      const job = current.find((item) => item.printerId === printerId);
      if (!job || current.at(-1) === job) return current;
      return [...current.filter((item) => item !== job), job];
    });
  }, []);
  return (
    <LivePrintWindowContext.Provider value={open}>
      {children}
      {onPrintersPage && jobs.map((job) => <LivePrintWindow key={`${job.printerId}:${job.archiveId}:${job.plate}`}
        job={job} close={close} focus={focus} front={job === jobs.at(-1)} />)}
    </LivePrintWindowContext.Provider>
  );
}

function LivePrintWindow({ job, close, focus, front }: {
  job: PrintJob;
  close: (printerId: number) => void;
  focus: (printerId: number) => void;
  front: boolean;
}) {
  const onClose = useCallback(() => close(job.printerId), [close, job.printerId]);
  const onFocus = useCallback(() => focus(job.printerId), [focus, job.printerId]);
  const { hasPermission } = useAuth();
  const canWatchAll = hasPermission('camera:view');
  const { data: status, dataUpdatedAt, isLoading: checkingStatus } = useQuery({
    queryKey: ['printerStatus', job.printerId],
    queryFn: () => api.getPrinterStatus(job.printerId),
    enabled: job.archiveId != null,
    // WebSocket cache writes reset this interval. Read the current printer
    // state sooner during a live print if those pushes stop arriving.
    refetchInterval: ({ state: { data } }) => data?.state === 'RUNNING' &&
      data.connected && data.current_archive_id === job.archiveId ? 2000 : 30000,
  });
  const sameJob = job.archiveId != null && status?.connected === true && status.current_archive_id === job.archiveId &&
    (status.current_plate_id == null || job.plate == null || status.current_plate_id === job.plate);
  const { data: access, isLoading: checkingAccess } = useQuery({
    queryKey: ['live-print-camera-access', job.printerId, job.archiveId, status?.subtask_name],
    queryFn: () => api.getCameraAccess(job.printerId),
    enabled: !canWatchAll && hasPermission('camera:view_own') && sameJob &&
      (status?.state === 'RUNNING' || status?.state === 'PAUSE'),
    refetchInterval: 30000,
  });
  const canReadArchive = hasPermission('archives:read_all') || hasPermission('archives:read_own');
  const canWatch = canReadArchive && (canWatchAll || hasPermission('camera:view_own') && sameJob &&
    (status?.state === 'RUNNING' || status?.state === 'PAUSE') && access?.allowed === true);
  const { data: plates, isLoading: checkingPlates } = useQuery({
    queryKey: ['archive-plates', job.archiveId],
    queryFn: () => api.getArchivePlates(job.archiveId!),
    enabled: canWatch && sameJob,
    staleTime: 5 * 60 * 1000,
  });
  const plate = job.plate ?? (plates?.plates.length === 1 ? plates.plates[0].index : null);
  const hasPlate = plate != null && plates?.plates.some((entry) => entry.index === plate);
  const url = canWatch && job.archiveId != null && hasPlate
    ? `${api.getArchiveGcode(job.archiveId)}?plate=${plate}` : null;
  const loading = checkingStatus || checkingAccess || checkingPlates;
  let state: LivePrintPlayback['state'] = 'waiting';
  if (status?.connected) {
    if (status.current_archive_id != null && status.current_archive_id !== job.archiveId ||
             status.current_plate_id != null && plate != null && status.current_plate_id !== plate) state = 'ended';
    else if (status.state === 'FINISH') state = 'finished';
    else if (status.state !== 'RUNNING' && status.state !== 'PAUSE') state = 'ended';
    else if (status.current_archive_id === job.archiveId) {
      if (status.state === 'PAUSE') state = 'paused';
      else if (status.layer_num && [0, -1, 255].includes(status.stg_cur)) state = 'running';
    }
  }
  const telemetry: LivePrintPlayback = {
    state, layer: status?.layer_num ?? 0, total: status?.total_layers ?? 0,
    remainingMinutes: status?.remaining_time ?? null, receivedAt: dataUpdatedAt,
    progress: status?.progress, speedLevel: status?.speed_level,
  };
  return (
    <Suspense fallback={null}>
      <PrintPlaybackModal
        key={url}
        url={url}
        awaitingSource={loading}
        title={job.title}
        live={telemetry}
        printerId={job.printerId}
        front={front}
        onFocus={onFocus}
        onClose={onClose}
      />
    </Suspense>
  );
}
