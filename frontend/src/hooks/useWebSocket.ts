import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useToast } from '../contexts/ToastContext';
import { useTranslation } from 'react-i18next';
import { api, ApiError, getAuthSessionId } from '../api/client';
import { inventoryLocationsQueryKey } from '../utils/inventoryQueries';

// A 4401 on an accepted socket asks the tab to check its session again.
// A refused HTTP handshake appears to the browser as an unopened socket.
const WS_CLOSE_UNAUTHORIZED = 4401;
const RECONNECT_MS = 3000;
const AUTH_RECONNECT_MAX_MS = 300000;
const HANDSHAKE_RECONNECT_MAX_MS = 30000;
// The client pings every 30s; a healthy server answers pong well within this
// budget. Used to detect the half-open sockets iOS leaves behind after a
// background suspension (readyState stays OPEN but nothing flows).
const PONG_TIMEOUT_MS = 10000;

interface WebSocketMessage {
  type: string;
  printer_id?: number;
  data?: Record<string, unknown>;
  printer_name?: string;
  reason?: string;
  slot?: string;
  verified?: boolean;
  kprofile_applied?: boolean;
  missing_slots?: Array<{ slot?: string }>;
  // Slicer Pipeline run events (#1425 PR C). ``run`` carries the full
  // PipelineRunResponse payload — typed loosely here so the WebSocket hook
  // doesn't pull the full client.ts types in.
  run?: { pipeline_id?: number | null };
}

export function useWebSocket() {
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<number | null>(null);
  const connectionRunRef = useRef(0);
  const unauthorizedDelayRef = useRef(0);
  const handshakeDelayRef = useRef(0);
  const pongTimeoutRef = useRef<number | null>(null);
  // True while connect() is between entry and assigning wsRef.current (token
  // fetch, socket construction). Resume listeners firing in that window must
  // not start a second, racing connection.
  const connectingRef = useRef(false);
  const queryClient = useQueryClient();
  const [isConnected, setIsConnected] = useState(false);
  const lastMissingSpoolWarningRef = useRef<Map<number, string>>(new Map());
  const { showToast } = useToast();
  const { t } = useTranslation();

  // Debounce invalidations to prevent rapid re-render cascades
  const pendingInvalidations = useRef<Set<string>>(new Set());
  const invalidationTimeoutRef = useRef<number | null>(null);

  // Throttle printer status updates to prevent freeze during rapid messages
  const pendingPrinterStatus = useRef<Map<number, Record<string, unknown>>>(new Map());
  const printerStatusTimeoutRef = useRef<number | null>(null);

  // Throttle message processing to prevent browser freeze
  const messageQueueRef = useRef<WebSocketMessage[]>([]);
  const processingRef = useRef(false);

  // Use ref for handleMessage to avoid stale closure in connect
  const handleMessageRef = useRef<(message: WebSocketMessage) => void>(() => {});

  // Process message queue with throttling to prevent UI freeze
  const processMessageQueue = useCallback(() => {
    if (processingRef.current || messageQueueRef.current.length === 0) {
      return;
    }

    processingRef.current = true;

    const processNext = () => {
      const message = messageQueueRef.current.shift();
      if (message) {
        // Use requestAnimationFrame to yield to the browser
        requestAnimationFrame(() => {
          handleMessageRef.current(message);
          // Small delay between messages to prevent overwhelming the browser
          if (messageQueueRef.current.length > 0) {
            setTimeout(processNext, 16); // ~60fps
          } else {
            processingRef.current = false;
          }
        });
      } else {
        processingRef.current = false;
      }
    };

    processNext();
  }, []);

  // Arm the dead-socket detector: if no pong lands within PONG_TIMEOUT_MS
  // of a ping, the socket is half-open (typical after iOS suspends the app
  // in the background) and is force-closed so the normal reconnect runs.
  const armPongTimeout = useCallback(() => {
    if (pongTimeoutRef.current) {
      clearTimeout(pongTimeoutRef.current);
    }
    pongTimeoutRef.current = window.setTimeout(() => {
      pongTimeoutRef.current = null;
      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        if (import.meta.env.MODE !== 'test') console.log('[WebSocket] Pong timeout — forcing reconnect');
        ws.close();
      }
    }, PONG_TIMEOUT_MS);
  }, []);

  const connect = useCallback(async (run: number) => {
    if (run !== connectionRunRef.current || wsRef.current || connectingRef.current) return;
    connectingRef.current = true;

    const reconnect = (delay: number) => {
      reconnectTimeoutRef.current = window.setTimeout(() => void connect(run), delay);
    };
    const retryHandshake = () => {
      const delay = handshakeDelayRef.current || RECONNECT_MS;
      handshakeDelayRef.current = Math.min(delay * 2, HANDSHAKE_RECONNECT_MAX_MS);
      reconnect(delay);
    };
    const requestSession = getAuthSessionId();
    let token: string;
    try {
      token = (await api.getWebSocketToken()).token;
    } catch (error) {
      if (run !== connectionRunRef.current) {
        connectingRef.current = false;
        return;
      }
      if (requestSession !== getAuthSessionId()) {
        reconnect(RECONNECT_MS);
      } else if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        window.dispatchEvent(new CustomEvent('auth:recheck'));
      } else {
        retryHandshake();
      }
      connectingRef.current = false;
      return;
    }
    if (run !== connectionRunRef.current) {
      connectingRef.current = false;
      return;
    }
    if (requestSession !== getAuthSessionId()) {
      reconnect(RECONNECT_MS);
      connectingRef.current = false;
      return;
    }

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const tokenParam = token ? `?token=${encodeURIComponent(token)}` : '';
    const wsUrl = `${protocol}//${window.location.host}/api/v1/ws${tokenParam}`;

    const ws = new WebSocket(wsUrl);

    let pingInterval: number | null = null;
    let opened = false;

    ws.onopen = () => {
      if (run !== connectionRunRef.current) return;
      opened = true;
      handshakeDelayRef.current = 0;
      if (import.meta.env.MODE !== 'test') console.log('[WebSocket] Connected');
      setIsConnected(true);
      // Start ping interval
      pingInterval = window.setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'ping' }));
          armPongTimeout();
        }
      }, 30000);
    };

    ws.onmessage = (event) => {
      if (run !== connectionRunRef.current || wsRef.current !== ws) return;
      try {
        const message: WebSocketMessage = JSON.parse(event.data);
        // Any server message — pong included — proves the socket is live and
        // authorized, so the 4401 backoff budget starts fresh.
        unauthorizedDelayRef.current = 0;
        if (message.type === 'pong') {
          if (pongTimeoutRef.current) {
            clearTimeout(pongTimeoutRef.current);
            pongTimeoutRef.current = null;
          }
          return;
        }
        // Handle printer_status directly (already throttled) to avoid queue delays
        // This prevents the "timelapse" effect where status updates are applied slowly
        if (message.type === 'printer_status' && message.printer_id !== undefined && message.data) {
          handleMessageRef.current(message);
        } else {
          // Queue other messages for throttled processing
          messageQueueRef.current.push(message);
          processMessageQueue();
        }
      } catch {
        // Ignore parse errors
      }
    };

    ws.onclose = (event) => {
      if (import.meta.env.MODE !== 'test') console.log('[WebSocket] Closed', event.code, event.reason);
      if (pingInterval) {
        clearInterval(pingInterval);
        pingInterval = null;
      }
      if (pongTimeoutRef.current) {
        clearTimeout(pongTimeoutRef.current);
        pongTimeoutRef.current = null;
      }
      if (run !== connectionRunRef.current || wsRef.current !== ws) return;
      setIsConnected(false);
      wsRef.current = null;

      if (event.code === WS_CLOSE_UNAUTHORIZED) {
        window.dispatchEvent(new CustomEvent('auth:recheck'));
        const delay = unauthorizedDelayRef.current || RECONNECT_MS;
        unauthorizedDelayRef.current = Math.min(delay * 2, AUTH_RECONNECT_MAX_MS);
        reconnect(delay);
      } else if (!opened) {
        retryHandshake();
      } else {
        reconnect(RECONNECT_MS);
      }
    };

    ws.onerror = (error) => {
      if (import.meta.env.MODE !== 'test') console.error('[WebSocket] Error', error);
    };

    wsRef.current = ws;
    connectingRef.current = false;
  }, [processMessageQueue, armPongTimeout]);

  // Throttled printer status update - coalesces rapid updates per printer
  const throttledPrinterStatusUpdate = useCallback((printerId: number, data: Record<string, unknown>) => {
    // Merge with any pending data for this printer
    const existing = pendingPrinterStatus.current.get(printerId) || {};
    pendingPrinterStatus.current.set(printerId, { ...existing, ...data });

    // Schedule update if not already scheduled
    if (!printerStatusTimeoutRef.current) {
      printerStatusTimeoutRef.current = window.setTimeout(() => {
        const updates = new Map(pendingPrinterStatus.current);
        pendingPrinterStatus.current.clear();
        printerStatusTimeoutRef.current = null;

        // Apply all pending updates
        requestAnimationFrame(() => {
          updates.forEach((statusData, id) => {
            queryClient.setQueryData(
              ['printerStatus', id],
              (old: Record<string, unknown> | undefined) => {
                const merged = { ...old, ...statusData };
                if (merged.wifi_signal == null && old?.wifi_signal != null) {
                  merged.wifi_signal = old.wifi_signal;
                }
                return merged;
              }
            );
          });
        });
      }, 100); // Update at most every 100ms
    }
  }, [queryClient]);

  // Debounced invalidation helper - coalesces multiple rapid invalidations
  const debouncedInvalidate = useCallback((queryKey: string) => {
    pendingInvalidations.current.add(queryKey);

    // Clear existing timeout
    if (invalidationTimeoutRef.current) {
      clearTimeout(invalidationTimeoutRef.current);
    }

    // Schedule invalidation after a delay (3s to prevent browser freeze on print completion)
    invalidationTimeoutRef.current = window.setTimeout(() => {
      const keys = Array.from(pendingInvalidations.current);
      pendingInvalidations.current.clear();
      invalidationTimeoutRef.current = null;

      // Invalidate queries one at a time with delays to prevent freeze
      let delay = 0;
      keys.forEach((key) => {
        setTimeout(() => {
          requestAnimationFrame(() => {
            queryClient.invalidateQueries({ queryKey: [key] });
          });
        }, delay);
        delay += 500; // 500ms between each invalidation
      });
    }, 3000);
  }, [queryClient]);

  const handleMessage = useCallback((message: WebSocketMessage) => {
    switch (message.type) {
      case 'printer_status':
        if (message.printer_id !== undefined && message.data) {
          throttledPrinterStatusUpdate(message.printer_id, message.data);
        }
        break;

      case 'print_start':
        debouncedInvalidate('project');
        // Refetch printer status immediately when print starts to get printable_objects_count
        if (message.printer_id !== undefined) {
          queryClient.invalidateQueries({ queryKey: ['printerStatus', message.printer_id] });
        }
        break;

      case 'missing_spool_assignment': {
        if (message.printer_id === undefined || !Array.isArray(message.missing_slots)) {
          break;
        }

        const missingSlotLabels = message.missing_slots
          .map((slot) => (slot && typeof slot.slot === 'string' ? slot.slot : 'Unknown'))
          .filter((slot) => slot.length > 0);

        if (missingSlotLabels.length === 0) {
          lastMissingSpoolWarningRef.current.delete(message.printer_id);
          break;
        }

        const signature = missingSlotLabels.join('|');
        if (lastMissingSpoolWarningRef.current.get(message.printer_id) === signature) {
          break;
        }
        lastMissingSpoolWarningRef.current.set(message.printer_id, signature);

        const printerName = message.printer_name || `Printer ${message.printer_id}`;
        const toastMsg = t('printers.toast.missingSpoolAssignment', {
          printer: printerName,
          slots: missingSlotLabels.join(', '),
        });
        showToast(toastMsg, 'warning');
        break;
      }

      case 'print_confirm_request':
        debouncedInvalidate('archives');
        debouncedInvalidate('batches');
        if (message.data && Number.isSafeInteger(message.data.archive_id)) {
          window.dispatchEvent(new CustomEvent('printops:confirm-outcome', { detail: message.data }));
        }
        break;

      case 'print_complete':
        // Don't invalidate printerStatus here - it causes re-render cascade and browser freeze
        // The printer_status websocket messages will naturally update the status
        debouncedInvalidate('archives');
        debouncedInvalidate('archiveStats');
        debouncedInvalidate('project');
        break;

      case 'archive_created':
        debouncedInvalidate('archives');
        debouncedInvalidate('archiveStats');
        break;

      case 'archive_updated':
        debouncedInvalidate('archives');
        debouncedInvalidate('project');
        debouncedInvalidate('archive-runs');
        debouncedInvalidate('print-log');
        if (typeof message.data?.status === 'string' && message.data.status !== 'printing') {
          debouncedInvalidate('archiveStats');
        }
        break;

      case 'pong':
        // Keepalive response, ignore
        break;

      case 'plate_not_empty':
        // Plate detection found objects - print was paused
        // Dispatch event for toast notification
        window.dispatchEvent(new CustomEvent('plate-not-empty', {
          detail: {
            printer_id: message.printer_id,
            printer_name: (message as unknown as { printer_name?: string }).printer_name,
            message: (message as unknown as { message?: string }).message,
          }
        }));
        break;

      case 'plate_check_failed':
        window.dispatchEvent(new CustomEvent('plate-check-failed', {
          detail: { printer_id: message.printer_id, printer_name: message.printer_name, reason: message.reason },
        }));
        break;

      case 'inventory_changed':
        debouncedInvalidate('linked-spools');
        debouncedInvalidate('spool-assignments');
        // Spool created/updated/deleted/archived/restored - refresh inventory across all tabs
        debouncedInvalidate('inventory-spools');
        debouncedInvalidate('spoolman-inventory-spools');
        debouncedInvalidate(inventoryLocationsQueryKey[0]);
        break;

      case 'spool_assignment_changed':
        debouncedInvalidate('spoolman-slot-assignments');
        debouncedInvalidate('linked-spools');
        debouncedInvalidate('unlinked-spools');
        debouncedInvalidate('spoolman-inventory-spools');
        // Spool assigned/unassigned - refresh assignment data across all tabs
        debouncedInvalidate('spool-assignments');
        debouncedInvalidate('slotPresets');
        break;

      case 'spool_assignment_verified': {
        if (typeof message.verified !== 'boolean') break;
        const printer = message.printer_name || 'Printer';
        const slot = message.slot || '?';
        if (message.verified) {
          if (message.kprofile_applied === false) {
            showToast(t('printers.toast.assignmentVerifiedNoKprofile', { slot, printer }), 'warning');
          } else {
            showToast(t('printers.toast.assignmentVerified', { slot, printer }), 'success');
          }
        } else {
          showToast(t('printers.toast.assignmentNotConfirmed', { slot, printer }), 'warning');
        }
        break;
      }

      case 'spool_auto_assigned':
        // RFID tag matched - refresh inventory and assignment data
        debouncedInvalidate('inventory-spools');
        debouncedInvalidate('spool-assignments');
        break;

      case 'spool_usage_logged':
        debouncedInvalidate('spool-assignments');
        debouncedInvalidate('inventory-spools');
        debouncedInvalidate('spool-usage');
        debouncedInvalidate('all-usage-history-forecast');
        debouncedInvalidate('spoolman-inventory-spools');
        debouncedInvalidate('printer-inventory-remain');
        break;

      case 'unknown_tag': {
        // Unknown RFID tag detected — dispatch event for UI. The backend
        // ships the slot's current tray data alongside the event so
        // consumers don't have to look it up from the (frequently stale)
        // cached printerStatus query.
        const m = message as unknown as {
          printer_id?: number;
          ams_id?: number;
          tray_id?: number;
          tag_uid?: string;
          tray_uuid?: string;
          tray_type?: string | null;
          tray_color?: string | null;
          tray_sub_brands?: string | null;
          tray_count?: number | null;
        };
        window.dispatchEvent(new CustomEvent('unknown-tag', {
          detail: {
            printer_id: m.printer_id,
            ams_id: m.ams_id,
            tray_id: m.tray_id,
            tag_uid: m.tag_uid,
            tray_uuid: m.tray_uuid,
            tray_type: m.tray_type,
            tray_color: m.tray_color,
            tray_sub_brands: m.tray_sub_brands,
            tray_count: m.tray_count,
          }
        }));
        break;
      }

      case 'spoolbuddy_weight':
        window.dispatchEvent(new CustomEvent('spoolbuddy-weight', { detail: message }));
        break;

      case 'spoolbuddy_tag_matched':
        window.dispatchEvent(new CustomEvent('spoolbuddy-tag-matched', { detail: message }));
        debouncedInvalidate('inventory-spools');
        break;

      case 'spoolbuddy_unknown_tag':
        window.dispatchEvent(new CustomEvent('spoolbuddy-unknown-tag', { detail: message }));
        break;

      case 'spoolbuddy_tag_removed':
        window.dispatchEvent(new CustomEvent('spoolbuddy-tag-removed', { detail: message }));
        break;

      case 'spoolbuddy_tag_written':
        window.dispatchEvent(new CustomEvent('spoolbuddy-tag-written', { detail: message }));
        debouncedInvalidate('inventory-spools');
        break;

      case 'spoolbuddy_tag_write_failed':
      case 'spoolbuddy_tag_link_failed':
        window.dispatchEvent(new CustomEvent('spoolbuddy-tag-write-failed', { detail: message }));
        break;

      case 'spoolbuddy_online':
        window.dispatchEvent(new CustomEvent('spoolbuddy-online', { detail: message }));
        debouncedInvalidate('spoolbuddy-devices');
        debouncedInvalidate('spoolbuddy-update-check');
        break;

      case 'spoolbuddy_offline':
        window.dispatchEvent(new CustomEvent('spoolbuddy-offline', { detail: message }));
        debouncedInvalidate('spoolbuddy-devices');
        break;

      case 'spoolbuddy_update':
        debouncedInvalidate('spoolbuddy-devices');
        debouncedInvalidate('spoolbuddy-update-check');
        break;

      // Dispatch toast lifecycle (#1625 follow-up — restored the upload
      // progress UI that the scheduler unification removed). Four backend
      // event types collapse to one frontend channel. No
      // `queue_item_queued` (the toast must wait for the upload to
      // actually start) and no `queue_item_dispatched` (the legacy
      // background-dispatch flow kept status='processing' from upload
      // start until printer ack — the "Awaiting printer…" subtitle is
      // derived from upload_progress_pct >= 99.9, not from a separate
      // event).
      case 'queue_item_uploading':
      case 'queue_item_upload_progress':
      case 'queue_item_acked':
      case 'queue_item_failed':
        if (message.type === 'queue_item_failed') debouncedInvalidate('project');
        window.dispatchEvent(new CustomEvent('printops:dispatch-toast', { detail: message }));
        break;
      // File-manager single-file download progress (percent/speed/ETA for
      // large printer files, e.g. logs) — a separate channel from the
      // dispatch-toast queue-job lifecycle above since this isn't a queue row.
      case 'file_download_progress':
        window.dispatchEvent(new CustomEvent('printops:file-download-progress', { detail: message }));
        break;
      // Slicer Pipeline runs (#1425 PR C). State transitions on the run
      // refresh both the dashboard list AND the per-pipeline "Last run"
      // chip in Settings → Pipelines.
      case 'pipeline_run_updated':
        queryClient.invalidateQueries({ queryKey: ['pipeline-runs-all'] });
        if (message.run?.pipeline_id) {
          queryClient.invalidateQueries({ queryKey: ['pipeline-runs', message.run.pipeline_id] });
        }
        break;
    }
  }, [queryClient, debouncedInvalidate, throttledPrinterStatusUpdate, showToast, t]);

  // Keep the ref updated with latest handleMessage
  useEffect(() => {
    handleMessageRef.current = handleMessage;
  }, [handleMessage]);

  useEffect(() => {
    const run = ++connectionRunRef.current;
    handshakeDelayRef.current = 0;
    unauthorizedDelayRef.current = 0;
    void connect(run);

    // Returning from the background (unlock, app switch) must not leave the
    // app on stale data until some timer happens to fire: iOS freezes timers
    // while suspended, so a dropped or half-open socket is only noticed once
    // the page is visible again. Reconnect immediately when needed, and make
    // a still-open socket prove liveness with an out-of-band ping. HTTP
    // queries are refreshed separately by react-query's focus refetch.
    const resumeFromBackground = () => {
      if (document.visibilityState !== 'visible') return;
      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ type: 'ping' }));
          armPongTimeout();
        } catch {
          // Sending on a closing socket throws; the close path reconnects.
        }
        return;
      }
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current);
        reconnectTimeoutRef.current = null;
      }
      void connect(run);
    };
    document.addEventListener('visibilitychange', resumeFromBackground);
    window.addEventListener('online', resumeFromBackground);
    window.addEventListener('pageshow', resumeFromBackground);

    return () => {
      connectionRunRef.current += 1;
      document.removeEventListener('visibilitychange', resumeFromBackground);
      window.removeEventListener('online', resumeFromBackground);
      window.removeEventListener('pageshow', resumeFromBackground);
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current);
      }
      if (pongTimeoutRef.current) {
        clearTimeout(pongTimeoutRef.current);
        pongTimeoutRef.current = null;
      }
      if (invalidationTimeoutRef.current) {
        clearTimeout(invalidationTimeoutRef.current);
      }
      if (printerStatusTimeoutRef.current) {
        clearTimeout(printerStatusTimeoutRef.current);
      }
      const socket = wsRef.current;
      wsRef.current = null;
      socket?.close();
    };
  }, [connect, armPongTimeout]);

  const sendMessage = useCallback((message: Record<string, unknown>) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(message));
    }
  }, []);

  return { isConnected, sendMessage };
}
