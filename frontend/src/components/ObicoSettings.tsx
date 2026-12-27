import { useState, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Loader2, ScanEye, Check, X, AlertTriangle, Info } from 'lucide-react';
import { api, ApiError } from '../api/client';
import type { AppSettings } from '../api/client';
import { Card, CardContent, CardHeader } from './Card';
import { Button } from './Button';
import { Toggle } from './Toggle';
import { useToast } from '../contexts/ToastContext';
import { NumberInput } from './NumberInput';
import { DetectionPrinterList } from './DetectionCameraPicker';
import { SECRET_PLACEHOLDER, selectPlaceholderOnFocus } from '../utils/secrets';
import { NO_AUTOFILL, NO_AUTOFILL_SECRET } from '../utils/noAutofill';
import { detectionCameras, isPausedForCamera } from '../utils/aiDetection';

type TestResult = { ok: boolean; message: string } | null;

// The ML server fetches snapshots from this address, so it needs a scheme.
// Empty falls back to External URL. Mirrors the backend validator, so a value
// accepted here is never refused on save.
function isValidInternalUrl(value: string): boolean {
  const trimmed = value.trim();
  if (trimmed === '') return true;
  if (/\s/.test(trimmed) || !/^https?:\/\/[^\s/?#]/i.test(trimmed)) return false;
  try {
    return new URL(trimmed).hostname !== '';
  } catch {
    return false;
  }
}

// The printers Obico watches as stored; null is all of them.
function storedPrinterList(stored: AppSettings): number[] | null {
  try {
    const list = stored.obico_enabled_printers ? (JSON.parse(stored.obico_enabled_printers) as number[]) : null;
    return Array.isArray(list) ? list : null;
  } catch {
    return null;
  }
}

export function ObicoSettings() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();

  const [enabled, setEnabled] = useState(false);
  const [mlUrl, setMlUrl] = useState('');
  const [bambuddyInternalUrl, setBambuddyInternalUrl] = useState('');
  const [mlToken, setMlToken] = useState('');
  const [sensitivity, setSensitivity] = useState<'low' | 'medium' | 'high'>('medium');
  const [action, setAction] = useState<'notify' | 'pause' | 'pause_and_off'>('notify');
  const [pollInterval, setPollInterval] = useState(10);
  const [enabledPrinters, setEnabledPrinters] = useState<number[] | null>(null); // null = all
  const [testResult, setTestResult] = useState<TestResult>(null);
  const [initialized, setInitialized] = useState(false);
  const internalUrlValid = isValidInternalUrl(bambuddyInternalUrl);

  const { data: settings } = useQuery({
    queryKey: ['settings'],
    queryFn: api.getSettings,
  });

  const { data: status, refetch: refetchStatus } = useQuery({
    queryKey: ['obico-status'],
    queryFn: api.getObicoStatus,
    refetchInterval: 10000,
  });

  const { data: printers } = useQuery({
    queryKey: ['printers'],
    queryFn: api.getPrinters,
  });

  useEffect(() => {
    if (!settings) return;
    setEnabled(settings.obico_enabled ?? false);
    setMlUrl(settings.obico_ml_url ?? '');
    setBambuddyInternalUrl(settings.bambuddy_internal_url ?? '');
    setMlToken(settings.obico_ml_token ?? '');
    setSensitivity(settings.obico_sensitivity ?? 'medium');
    setAction(settings.obico_action ?? 'notify');
    setPollInterval(settings.obico_poll_interval ?? 10);
    setEnabledPrinters(storedPrinterList(settings));
    setInitialized(true);
  }, [settings]);

  const saveMutation = useMutation({
    mutationFn: () =>
      api.updateSettings({
        obico_enabled: enabled,
        obico_ml_url: mlUrl,
        // An invalid address is left out so the other fields still save; the
        // field shows why it was not applied.
        ...(internalUrlValid ? { bambuddy_internal_url: bambuddyInternalUrl.trim() } : {}),
        obico_ml_token: mlToken,
        obico_sensitivity: sensitivity,
        obico_action: action,
        obico_poll_interval: pollInterval,
        obico_enabled_printers: enabledPrinters === null ? '' : JSON.stringify(enabledPrinters),
      }),
    onError: async (error: Error) => {
      showToast(t('settings.toast.settingsSaveFailed', { message: error.message }), 'error');
      // A 400 is a printer deleted while this page was open. The printer list
      // goes back to what the server kept, or every later edit would send the
      // refused id again; set here, as unchanged settings keep their reference
      // and the effect would not run. Not filtered against the printers list,
      // which holds only the caller's printers. Other fields keep what was
      // typed: a half-typed address is refused with 422 until it is finished.
      if (!(error instanceof ApiError) || error.status !== 400) return;
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      try {
        const stored = await queryClient.fetchQuery({ queryKey: ['settings'], queryFn: api.getSettings, staleTime: 0 });
        setEnabledPrinters(storedPrinterList(stored));
      } catch {
        // Server not reachable: the list keeps the edit, and the next one tries again.
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['settings'] });
      queryClient.invalidateQueries({ queryKey: ['obico-status'] });
      // Printer-card AI badges (#1546) — refresh immediately on toggle instead
      // of waiting for the cards' 10s poll.
      queryClient.invalidateQueries({ queryKey: ['obico-printer-status'] });
      queryClient.invalidateQueries({ queryKey: ['octoeverywhere-status'] });
      queryClient.invalidateQueries({ queryKey: ['octoeverywhere-printer-status'] });
      showToast(t('settings.toast.settingsSaved'));
    },
  });

  const hasUnsavedChanges = useMemo(() => {
    if (!initialized || !settings) return false;
    return (
      settings.obico_enabled !== enabled ||
      settings.obico_ml_url !== mlUrl ||
      (internalUrlValid && (settings.bambuddy_internal_url ?? '') !== bambuddyInternalUrl.trim()) ||
      (settings.obico_ml_token ?? '') !== mlToken ||
      settings.obico_sensitivity !== sensitivity ||
      settings.obico_action !== action ||
      settings.obico_poll_interval !== pollInterval ||
      settings.obico_enabled_printers !== (enabledPrinters === null ? '' : JSON.stringify(enabledPrinters))
    );
  }, [settings, initialized, enabled, mlUrl, bambuddyInternalUrl, internalUrlValid, mlToken, sensitivity, action, pollInterval, enabledPrinters]);

  // A saved token does not follow a changed URL: it must be entered again, and
  // nothing is saved until it is (the backend would refuse it).
  const tokenNeedsReentry =
    mlToken === SECRET_PLACEHOLDER && (settings?.obico_ml_url ?? '') !== mlUrl;

  // Auto-save on change (debounced)
  useEffect(() => {
    if (!hasUnsavedChanges || tokenNeedsReentry) return;
    const id = setTimeout(() => saveMutation.mutate(), 500);
    return () => clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasUnsavedChanges, tokenNeedsReentry, enabled, mlUrl, bambuddyInternalUrl, mlToken, sensitivity, action, pollInterval, enabledPrinters]);

  const handleTest = async () => {
    setTestResult(null);
    try {
      // Flush first, so a green result describes the configuration the
      // detection loop is actually running with. The loop reads the saved
      // settings; this form tests what is typed in the boxes. Inside the 500ms
      // auto-save debounce — or after a save that failed — those are different
      // values, and "reachable and healthy" for a token the service never
      // received is the reassuring-green-light problem all over again (#2952).
      if (hasUnsavedChanges && !tokenNeedsReentry) {
        await saveMutation.mutateAsync();
      }
      const res = await api.testObicoConnection(mlUrl, mlToken);
      if (res.ok) {
        // auth_ok is null when the token could not be checked — don't claim it
        // works. It is true both for an accepted token and for a server that
        // requires none, which is the same outcome for the user.
        setTestResult({
          ok: true,
          message:
            res.auth_ok === null
              ? t('failureDetection.testSuccessTokenUnknown')
              : t('failureDetection.testSuccess'),
        });
      } else {
        setTestResult({
          ok: false,
          message: res.error || `HTTP ${res.status_code ?? '?'} — ${res.body ?? t('failureDetection.testFailed')}`,
        });
      }
    } catch (e: unknown) {
      setTestResult({ ok: false, message: e instanceof Error ? e.message : String(e) });
    }
  };

  const togglePrinter = (printerId: number, checked: boolean) => {
    if (enabledPrinters === null) {
      // switch from "all" to an explicit list
      const allIds = printers?.map((p) => p.id) ?? [];
      const next = checked ? allIds : allIds.filter((id) => id !== printerId);
      setEnabledPrinters(next);
      return;
    }
    if (checked) {
      setEnabledPrinters([...enabledPrinters, printerId]);
    } else {
      setEnabledPrinters(enabledPrinters.filter((id) => id !== printerId));
    }
  };

  return (
    <div className="flex flex-col lg:flex-row gap-4 lg:gap-6">
      <div className="space-y-3 flex-1 lg:max-w-xl">
        <Card id="card-fd-ml">
          <CardHeader>
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ScanEye className="w-5 h-5 text-bambu-green" />
                <h2 className="text-lg font-semibold text-white">{t('failureDetection.title')}</h2>
              </div>
              <Toggle checked={enabled} onChange={setEnabled} />
            </div>
            <p className="text-sm text-bambu-gray mt-2">{t('failureDetection.description')}</p>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <label className="block text-sm text-bambu-gray mb-1">
                {t('failureDetection.mlUrl')}
              </label>
              <div className="flex gap-2">
                <input
                  {...NO_AUTOFILL}
                  type="text"
                  value={mlUrl}
                  onChange={(e) => setMlUrl(e.target.value)}
                  placeholder="http://192.168.1.10:3333"
                  className="flex-1 bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
                  disabled={!enabled}
                />
                <Button
                  onClick={handleTest}
                  disabled={!mlUrl || saveMutation.isPending}
                  variant="secondary"
                >
                  {t('failureDetection.test')}
                </Button>
              </div>
              <p className="text-xs text-bambu-gray mt-1">{t('failureDetection.mlUrlHint')}</p>
              <label className="block text-sm text-bambu-gray mb-1 mt-3">
                {t('failureDetection.mlToken')}
              </label>
              <input
                {...NO_AUTOFILL_SECRET}
                type="password"
                value={mlToken}
                onChange={(e) => setMlToken(e.target.value)}
                onFocus={selectPlaceholderOnFocus}
                placeholder={t('failureDetection.mlTokenPlaceholder')}
                className="w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
                disabled={!enabled}
              />
              {mlToken === SECRET_PLACEHOLDER && (
                <p className={`text-xs mt-1 ${tokenNeedsReentry ? 'text-yellow-400' : 'text-bambu-gray'}`}>
                  {t(tokenNeedsReentry ? 'common.secretReenter' : 'common.secretKept')}
                </p>
              )}
              <p className="text-xs text-bambu-gray mt-1">{t('failureDetection.mlTokenHint')}</p>
              {testResult && (
                <div
                  className={`flex items-start gap-2 mt-2 text-sm ${
                    testResult.ok ? 'text-green-700 dark:text-green-400' : 'text-red-700 dark:text-red-400'
                  }`}
                >
                  {testResult.ok ? <Check className="w-4 h-4 mt-0.5" /> : <X className="w-4 h-4 mt-0.5" />}
                  <span>{testResult.message}</span>
                </div>
              )}
            </div>

            <div>
              <label className="block text-sm text-bambu-gray mb-1">
                {t('failureDetection.bambuddyInternalUrl')}
              </label>
              <input
                type="text"
                value={bambuddyInternalUrl}
                onChange={(e) => setBambuddyInternalUrl(e.target.value)}
                placeholder="http://bambuddy:8000"
                className="w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
                disabled={!enabled}
                aria-invalid={!internalUrlValid}
              />
              {!internalUrlValid && (
                <p className="text-xs text-red-700 dark:text-red-400 mt-1">
                  {t('failureDetection.bambuddyInternalUrlInvalid')}
                </p>
              )}
              <p className="text-xs text-bambu-gray mt-1">{t('failureDetection.bambuddyInternalUrlHint')}</p>
            </div>

            <div>
              <label className="block text-sm text-bambu-gray mb-1">
                {t('failureDetection.sensitivity')}
              </label>
              <select
                value={sensitivity}
                onChange={(e) => setSensitivity(e.target.value as 'low' | 'medium' | 'high')}
                disabled={!enabled}
                className="w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
              >
                <option value="low">{t('failureDetection.sensitivityLow')}</option>
                <option value="medium">{t('failureDetection.sensitivityMedium')}</option>
                <option value="high">{t('failureDetection.sensitivityHigh')}</option>
              </select>
              <p className="text-xs text-bambu-gray mt-1">{t('failureDetection.sensitivityHint')}</p>
            </div>

            <div>
              <label className="block text-sm text-bambu-gray mb-1">
                {t('failureDetection.action')}
              </label>
              <select
                value={action}
                onChange={(e) => setAction(e.target.value as 'notify' | 'pause' | 'pause_and_off')}
                disabled={!enabled}
                className="w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
              >
                <option value="notify">{t('failureDetection.actionNotify')}</option>
                <option value="pause">{t('failureDetection.actionPause')}</option>
                <option value="pause_and_off">{t('failureDetection.actionPauseOff')}</option>
              </select>
            </div>

            <div>
              <label className="block text-sm text-bambu-gray mb-1">
                {t('failureDetection.pollInterval')}
              </label>
              <NumberInput
                value={pollInterval}
                onChange={setPollInterval}
                fallback={10}
                min={5}
                max={120}
                disabled={!enabled}
                className="w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white text-sm"
              />
              <p className="text-xs text-bambu-gray mt-1">{t('failureDetection.pollIntervalHint')}</p>
            </div>

            {status && !status.external_url_configured && enabled && (
              <div className="flex items-start gap-2 p-3 bg-amber-50 dark:bg-amber-900/30 border border-amber-300 dark:border-amber-700 rounded text-sm text-amber-800 dark:text-amber-200">
                <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0" />
                <div>
                  <div className="font-medium">{t('failureDetection.externalUrlMissing')}</div>
                  <div className="text-xs mt-1">{t('failureDetection.externalUrlHint')}</div>
                </div>
              </div>
            )}
          </CardContent>
        </Card>

        <Card id="card-fd-perprinter">
          <CardHeader>
            <h2 className="text-lg font-semibold text-white">{t('failureDetection.perPrinterTitle')}</h2>
            <p className="text-sm text-bambu-gray mt-1">{t('failureDetection.perPrinterHint')}</p>
          </CardHeader>
          <CardContent className="space-y-2">
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={enabledPrinters === null}
                onChange={(e) => setEnabledPrinters(e.target.checked ? null : printers?.map((p) => p.id) ?? [])}
                disabled={!enabled}
              />
              <span className="text-white">{t('failureDetection.monitorAll')}</span>
            </label>
            {printers && (
              <DetectionPrinterList
                printers={printers}
                enabledPrinters={enabledPrinters}
                onToggle={togglePrinter}
                toggleDisabled={!enabled}
                enabled={enabled}
              />
            )}
          </CardContent>
        </Card>
      </div>

      <div className="space-y-3 flex-1 lg:max-w-xl">
        <Card id="card-fd-status">
          <CardHeader>
            <h2 className="text-lg font-semibold text-white">{t('failureDetection.statusTitle')}</h2>
          </CardHeader>
          <CardContent>
            {!status ? (
              <div className="flex items-center gap-2 text-bambu-gray">
                <Loader2 className="w-4 h-4 animate-spin" />
                <span>{t('common.loading')}</span>
              </div>
            ) : (
              <div className="space-y-3 text-sm">
                <div className="flex justify-between">
                  <span className="text-bambu-gray">{t('failureDetection.serviceRunning')}</span>
                  <span className={status.is_running ? 'text-green-700 dark:text-green-400' : 'text-red-700 dark:text-red-400'}>
                    {status.is_running ? t('common.yes') : t('common.no')}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-bambu-gray">{t('failureDetection.thresholds')}</span>
                  <span className="text-white font-mono">
                    {status.thresholds.low.toFixed(2)} / {status.thresholds.high.toFixed(2)}
                  </span>
                </div>
                {status.thresholds.pause != null && (
                  <div className="flex justify-between">
                    <span className="text-bambu-gray">{t('failureDetection.pauseThreshold')}</span>
                    <span className="text-white font-mono">{status.thresholds.pause.toFixed(2)}</span>
                  </div>
                )}
                {status.last_error && (
                  <div className="flex items-start gap-2 text-red-700 dark:text-red-400">
                    <X className="w-4 h-4 mt-0.5 flex-shrink-0" />
                    <span className="break-words">{status.last_error}</span>
                  </div>
                )}
                <div>
                  <div className="text-bambu-gray mb-1">{t('failureDetection.activePrinters')}</div>
                  {Object.keys(status.per_printer).length === 0 ? (
                    <div className="text-bambu-gray italic text-xs">{t('failureDetection.noActivePrints')}</div>
                  ) : (
                    <div className="space-y-1">
                      {Object.entries(status.per_printer).map(([pid, info]) => {
                        const printer = printers?.find((p) => String(p.id) === pid);
                        if (isPausedForCamera(info)) {
                          // A choice, not a fault: worded like the OctoEverywhere
                          // list and the card badge, translated (#3870).
                          const cams = detectionCameras(printer?.detection_camera);
                          return (
                            <div key={pid}>
                              <div className="flex justify-between gap-2">
                                <span className="text-white">{printer?.name ?? t('failureDetection.printerFallback', { id: pid })}</span>
                                <span className="text-amber-700 dark:text-amber-400">{t('printers.aiDetection.paused')}</span>
                              </div>
                              <p className="text-xs text-amber-700 dark:text-amber-400 break-words">
                                {t('printers.aiDetection.cameraNotLive', {
                                  wanted: t(`camera.switch.names.${cams.wanted}`),
                                  live: t(`camera.switch.names.${cams.other}`),
                                })}
                              </p>
                            </div>
                          );
                        }
                        const colorClass =
                          info.class === 'failure'
                            ? 'text-red-700 dark:text-red-400'
                            : info.class === 'warning'
                              ? 'text-amber-700 dark:text-amber-400'
                              : 'text-green-700 dark:text-green-400';
                        return (
                          <div key={pid} className="flex justify-between">
                            <span className="text-white">{printer?.name ?? t('failureDetection.printerFallback', { id: pid })}</span>
                            <span className={`font-mono ${colorClass}`}>
                              {info.class} ({info.score.toFixed(3)}, {info.frame_count}f)
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>
            )}
          </CardContent>
        </Card>

        <Card id="card-fd-history">
          <CardHeader>
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-semibold text-white">{t('failureDetection.historyTitle')}</h2>
              <button onClick={() => refetchStatus()} className="text-xs text-bambu-gray hover:text-white">
                {t('common.refresh')}
              </button>
            </div>
          </CardHeader>
          <CardContent>
            {!status || status.history.length === 0 ? (
              <div className="flex items-center gap-2 text-bambu-gray text-sm">
                <Info className="w-4 h-4" />
                <span>{t('failureDetection.noHistory')}</span>
              </div>
            ) : (
              <div className="space-y-1 max-h-96 overflow-y-auto text-xs font-mono">
                {status.history.map((ev, idx) => {
                  const printer = printers?.find((p) => p.id === ev.printer_id);
                  const colorClass =
                    ev.class === 'failure'
                      ? 'text-red-700 dark:text-red-400'
                      : ev.class === 'warning'
                        ? 'text-amber-700 dark:text-amber-400'
                        : 'text-bambu-gray';
                  return (
                    <div key={idx} className="flex justify-between gap-2 py-1 border-b border-gray-800">
                      <span className="text-bambu-gray">{new Date(ev.timestamp).toLocaleTimeString()}</span>
                      <span className="text-white truncate">{printer?.name ?? `#${ev.printer_id}`}</span>
                      <span className={colorClass}>
                        {ev.class} {ev.score.toFixed(3)}
                      </span>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
