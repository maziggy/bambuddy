import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CheckCircle2, Lightbulb, Loader2, Plus, RefreshCw, Trash2, XCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { api, ApiError } from '../api/client';
import type { WLEDSpoolConnectionInfo, WLEDSpoolSearchConfig, WLEDSpoolShelfConfig } from '../api/client';
import { Button } from './Button';
import { Card, CardContent, CardHeader } from './Card';
import { useToast } from '../contexts/ToastContext';
import { registerSettingsSearch } from '../lib/settingsSearch';
import {
  MAX_LEDS_PER_WLED_SPOOL_SHELF,
  MAX_WLED_SPOOL_SHELVES,
  newWledSpoolShelf,
  validateWledSpoolSearchConfig,
} from '../utils/wledSpoolSearch';

registerSettingsSearch({
  labelKey: 'wled.spoolSearch.title',
  tab: 'wled',
  keywords: 'wled led shelf spool search highlight filament location',
  anchor: 'card-wled-spool-search',
});

const QUERY_KEY = ['wledSpoolSearchConfig'] as const;

function cloneConfig(config: WLEDSpoolSearchConfig): WLEDSpoolSearchConfig {
  return { ...config, shelves: config.shelves.map((shelf) => ({ ...shelf })) };
}

function clampInt(value: string, min: number, max: number): number {
  const parsed = Number.parseInt(value, 10);
  if (!Number.isFinite(parsed)) return min;
  return Math.max(min, Math.min(max, parsed));
}

type TestState =
  | { state: 'testing' }
  | { state: 'ok'; info: WLEDSpoolConnectionInfo }
  | { state: 'error'; message: string };

export function WLEDSpoolSearchSettings() {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: api.getWledSpoolSearchConfig,
  });
  const [draft, setDraft] = useState<WLEDSpoolSearchConfig | null>(null);
  const draftRef = useRef<WLEDSpoolSearchConfig | null>(null);
  draftRef.current = draft;
  const initialized = useRef(false);
  const [tests, setTests] = useState<Record<number, TestState>>({});

  useEffect(() => {
    if (data && !initialized.current) {
      initialized.current = true;
      setDraft(cloneConfig(data));
    }
  }, [data]);

  const validationKey = useMemo(
    () => (draft ? validateWledSpoolSearchConfig(draft) : null),
    [draft],
  );

  const saveMutation = useMutation({
    mutationFn: (config: WLEDSpoolSearchConfig) => api.updateWledSpoolSearchConfig(config),
    onSuccess: (saved, sent) => {
      queryClient.setQueryData(QUERY_KEY, saved);
      if (draftRef.current !== sent) return;
      setDraft(cloneConfig(saved));
      showToast(t('wled.spoolSearch.saved'), 'success');
    },
    onError: (error, sent) => {
      if (draftRef.current !== sent) return;
      if (error instanceof ApiError && error.status === 422) showToast(error.message, 'error');
      else showToast(t('wled.spoolSearch.saveError'), 'error');
    },
  });

  const update = (change: (current: WLEDSpoolSearchConfig) => WLEDSpoolSearchConfig) => {
    setDraft((current) => {
      if (!current) return current;
      const next = change(current);
      draftRef.current = next;
      return next;
    });
  };

  const updateShelf = (index: number, patch: Partial<WLEDSpoolShelfConfig>) => {
    setTests((current) => {
      const next = { ...current };
      delete next[index];
      return next;
    });
    update((current) => ({
      ...current,
      shelves: current.shelves.map((shelf, i) => (i === index ? { ...shelf, ...patch } : shelf)),
    }));
  };

  const addShelf = () => {
    update((current) => (current.shelves.length >= MAX_WLED_SPOOL_SHELVES
      ? current
      : { ...current, shelves: [...current.shelves, newWledSpoolShelf()] }));
  };

  const removeShelf = (index: number) => {
    setTests({});
    update((current) => ({
      ...current,
      shelves: current.shelves.filter((_, i) => i !== index),
    }));
  };

  const testConnection = async (index: number, shelf: WLEDSpoolShelfConfig) => {
    const url = shelf.url?.trim();
    if (!url) return;
    setTests((current) => ({ ...current, [index]: { state: 'testing' } }));
    const stillCurrent = () => (draftRef.current?.shelves[index]?.url?.trim() ?? '') === url;
    try {
      const info = await api.testWledSpoolConnection(url);
      if (!stillCurrent()) return;
      setTests((current) => ({ ...current, [index]: { state: 'ok', info } }));
    } catch (error) {
      if (!stillCurrent()) return;
      if (error instanceof ApiError && error.status === 422) {
        setTests((current) => ({ ...current, [index]: { state: 'error', message: error.message } }));
        showToast(error.message, 'error');
      } else {
        setTests((current) => ({
          ...current,
          [index]: { state: 'error', message: t('wled.spoolSearch.testFailed') },
        }));
      }
    }
  };

  const testText = (test: TestState): string => {
    if (test.state !== 'ok') return test.state === 'testing' ? t('wled.spoolSearch.testing') : test.message;
    const { info } = test;
    return t('wled.spoolSearch.testOk', {
      name: info.name ? ` (${info.name})` : '',
      version: info.version ? ` · v${info.version}` : '',
      leds: info.leds != null ? ` · ${t('wled.spoolSearch.shelfLeds', { count: info.leds })}` : '',
    });
  };

  if (isLoading) return <p className="text-bambu-gray">{t('common.loading')}</p>;

  return (
    <div id="card-wled-spool-search" className="max-w-7xl space-y-5">
      <div>
        <h2 className="text-lg font-semibold text-white flex items-center gap-2">
          <Lightbulb className="w-5 h-5 text-yellow-400" />
          {t('wled.spoolSearch.title')}
        </h2>
        <p className="mt-2 text-sm text-bambu-gray">{t('wled.spoolSearch.description')}</p>
      </div>

      {isError || !draft ? (
        <Card>
          <CardContent className="space-y-3">
            <p className="text-sm text-red-400">{t('wled.spoolSearch.loadError')}</p>
            <Button variant="secondary" onClick={() => void refetch()}>
              <RefreshCw className="w-4 h-4" />
              {t('wled.spoolSearch.retry')}
            </Button>
          </CardContent>
        </Card>
      ) : (
        <>
          <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-5 items-start">
            <Card>
              <CardHeader>
                <h3 className="font-semibold text-white">{t('wled.spoolSearch.optionsSection')}</h3>
              </CardHeader>
              <CardContent className="space-y-4">
                <label className="flex items-center gap-3 text-white">
                  <input
                    type="checkbox"
                    checked={draft.enabled}
                    onChange={(event) => update((current) => ({ ...current, enabled: event.target.checked }))}
                    className="h-5 w-5 accent-bambu-green"
                  />
                  {t('wled.spoolSearch.enabled')}
                </label>

                <label className="block">
                  <span className="block text-sm text-bambu-gray mb-1">{t('wled.spoolSearch.locationFormat')}</span>
                  <input
                    type="text"
                    aria-label={t('wled.spoolSearch.locationFormat')}
                    value={draft.location_format}
                    onChange={(event) => update((current) => ({ ...current, location_format: event.target.value }))}
                    placeholder="{shelf} Row {row} Col {col}"
                    spellCheck={false}
                    className="w-full bg-bambu-dark border border-bambu-dark-tertiary rounded-lg px-3 py-2 text-white font-mono text-sm"
                  />
                  <span className="block text-xs text-bambu-gray mt-1">{t('wled.spoolSearch.locationFormatHint')}</span>
                </label>

                <label className="block">
                  <span className="block text-sm text-bambu-gray mb-1">
                    {t('wled.spoolSearch.brightness')}
                    <span className="ml-2 text-white">{draft.brightness}%</span>
                  </span>
                  <input
                    type="range"
                    aria-label={t('wled.spoolSearch.brightness')}
                    min="0"
                    max="100"
                    step="1"
                    value={draft.brightness}
                    onChange={(event) => update((current) => ({ ...current, brightness: Number(event.target.value) }))}
                    className="w-full accent-bambu-green"
                  />
                </label>

                <div className="flex items-center gap-3">
                  <label className="flex items-center gap-2 text-sm text-bambu-gray">
                    <span>{t('wled.spoolSearch.color')}</span>
                    <input
                      type="color"
                      aria-label={t('wled.spoolSearch.color')}
                      value={draft.color}
                      onChange={(event) => update((current) => ({ ...current, color: event.target.value.toUpperCase() }))}
                      className="h-8 w-12 cursor-pointer rounded border border-bambu-dark-tertiary bg-bambu-dark p-0.5"
                    />
                    <span className="font-mono text-xs text-white">{draft.color}</span>
                  </label>
                </div>

                <label className="flex items-center gap-3 text-white">
                  <input
                    type="checkbox"
                    checked={draft.pulse}
                    onChange={(event) => update((current) => ({ ...current, pulse: event.target.checked }))}
                    className="h-5 w-5 accent-bambu-green"
                  />
                  {t('wled.spoolSearch.pulse')}
                </label>

                <label className="flex items-center gap-3 text-white">
                  <input
                    type="checkbox"
                    checked={draft.spool_color}
                    onChange={(event) => update((current) => ({ ...current, spool_color: event.target.checked }))}
                    className="h-5 w-5 accent-bambu-green"
                  />
                  {t('wled.spoolSearch.spoolColor')}
                </label>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="font-semibold text-white">{t('wled.spoolSearch.shelves')}</h3>
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    onClick={addShelf}
                    disabled={draft.shelves.length >= MAX_WLED_SPOOL_SHELVES}
                  >
                    <Plus className="w-4 h-4" />
                    {t('wled.spoolSearch.addShelf')}
                  </Button>
                </div>
              </CardHeader>
              <CardContent className="space-y-4">
                <p className="text-xs text-bambu-gray">{t('wled.spoolSearch.shelvesHint')}</p>
                {draft.shelves.length === 0 && (
                  <p className="text-sm text-bambu-gray">{t('wled.spoolSearch.noShelves')}</p>
                )}
                {draft.shelves.map((shelf, index) => {
                  const number = index + 1;
                  const ledCount = shelf.rows * shelf.cols * shelf.pixels_per_spool;
                  const test = tests[index];
                  const inputClass = 'w-full bg-bambu-dark border border-bambu-dark-tertiary rounded-lg px-3 py-2 text-white';
                  return (
                    <div
                      key={index}
                      data-testid={`wled-spool-shelf-${number}`}
                      className="rounded-lg border border-bambu-dark-tertiary bg-bambu-dark-secondary/40 p-4 space-y-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <label className="flex items-center gap-2 text-white">
                          <input
                            type="checkbox"
                            aria-label={t('wled.spoolSearch.shelfEnabled', { number })}
                            checked={shelf.enabled}
                            onChange={(event) => updateShelf(index, { enabled: event.target.checked })}
                            className="h-4 w-4 accent-bambu-green"
                          />
                          <span className="text-sm font-medium">
                            {shelf.name.trim() || t('wled.spoolSearch.shelfNumber', { number })}
                          </span>
                        </label>
                        <button
                          type="button"
                          aria-label={t('wled.spoolSearch.removeShelf', { number })}
                          title={t('wled.spoolSearch.removeShelf', { number })}
                          onClick={() => removeShelf(index)}
                          className="p-1.5 text-bambu-gray hover:text-red-400 rounded transition-colors"
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </div>

                      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                        <label className="block">
                          <span className="block text-xs text-bambu-gray mb-1">
                            {t('wled.spoolSearch.shelfName', { number })}
                          </span>
                          <input
                            type="text"
                            aria-label={t('wled.spoolSearch.shelfName', { number })}
                            value={shelf.name}
                            onChange={(event) => updateShelf(index, { name: event.target.value })}
                            placeholder={t('wled.spoolSearch.shelfNamePlaceholder')}
                            maxLength={100}
                            className={inputClass}
                          />
                        </label>
                        <label className="block">
                          <span className="block text-xs text-bambu-gray mb-1">
                            {t('wled.spoolSearch.shelfSegment', { number })}
                          </span>
                          <input
                            type="number"
                            aria-label={t('wled.spoolSearch.shelfSegment', { number })}
                            min={0}
                            max={31}
                            value={shelf.segment_id}
                            onChange={(event) => updateShelf(index, { segment_id: clampInt(event.target.value, 0, 31) })}
                            className={inputClass}
                          />
                        </label>
                      </div>

                      <label className="block">
                        <span className="block text-xs text-bambu-gray mb-1">
                          {t('wled.spoolSearch.shelfUrl', { number })}
                        </span>
                        <div className="flex flex-wrap gap-2">
                          <input
                            type="url"
                            aria-label={t('wled.spoolSearch.shelfUrl', { number })}
                            value={shelf.url ?? ''}
                            onChange={(event) => updateShelf(index, { url: event.target.value || null })}
                            placeholder="http://192.168.1.50"
                            className={`${inputClass} min-w-0 flex-1`}
                          />
                          <Button
                            type="button"
                            variant="secondary"
                            size="sm"
                            onClick={() => void testConnection(index, shelf)}
                            disabled={!shelf.url?.trim() || test?.state === 'testing'}
                          >
                            {test?.state === 'testing' ? (
                              <Loader2 className="w-4 h-4 animate-spin" />
                            ) : (
                              <CheckCircle2 className="w-4 h-4" />
                            )}
                            {t('wled.spoolSearch.testConnection')}
                          </Button>
                        </div>
                      </label>

                      {test && (
                        <div aria-live="polite" className="flex items-start gap-2 text-sm">
                          {test.state === 'ok' && (
                            <>
                              <CheckCircle2 className="w-4 h-4 mt-0.5 shrink-0 text-green-400" />
                              <span className="text-green-400">{testText(test)}</span>
                            </>
                          )}
                          {test.state === 'error' && (
                            <>
                              <XCircle className="w-4 h-4 mt-0.5 shrink-0 text-red-400" />
                              <span className="text-red-400">{testText(test)}</span>
                            </>
                          )}
                          {test.state === 'testing' && (
                            <span className="text-bambu-gray">{testText(test)}</span>
                          )}
                        </div>
                      )}

                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                        <label className="block">
                          <span className="block text-xs text-bambu-gray mb-1">
                            {t('wled.spoolSearch.shelfRows', { number })}
                          </span>
                          <input
                            type="number"
                            aria-label={t('wled.spoolSearch.shelfRows', { number })}
                            min={1}
                            max={12}
                            value={shelf.rows}
                            onChange={(event) => updateShelf(index, { rows: clampInt(event.target.value, 1, 12) })}
                            className={inputClass}
                          />
                        </label>
                        <label className="block">
                          <span className="block text-xs text-bambu-gray mb-1">
                            {t('wled.spoolSearch.shelfCols', { number })}
                          </span>
                          <input
                            type="number"
                            aria-label={t('wled.spoolSearch.shelfCols', { number })}
                            min={1}
                            max={12}
                            value={shelf.cols}
                            onChange={(event) => updateShelf(index, { cols: clampInt(event.target.value, 1, 12) })}
                            className={inputClass}
                          />
                        </label>
                        <label className="block">
                          <span className="block text-xs text-bambu-gray mb-1">
                            {t('wled.spoolSearch.shelfPixels', { number })}
                          </span>
                          <input
                            type="number"
                            aria-label={t('wled.spoolSearch.shelfPixels', { number })}
                            min={1}
                            max={8}
                            value={shelf.pixels_per_spool}
                            onChange={(event) => updateShelf(index, { pixels_per_spool: clampInt(event.target.value, 1, 8) })}
                            className={inputClass}
                          />
                        </label>
                        <div className="flex items-end pb-2">
                          <span
                            className={`text-sm font-medium ${
                              ledCount > MAX_LEDS_PER_WLED_SPOOL_SHELF ? 'text-red-400' : 'text-bambu-gray'
                            }`}
                          >
                            {t('wled.spoolSearch.shelfLeds', { count: ledCount })}
                          </span>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </CardContent>
            </Card>
          </div>

          <div className="flex flex-wrap items-center justify-end gap-3">
            {validationKey && <span className="text-sm text-red-400">{t(validationKey)}</span>}
            <Button
              onClick={() => {
                if (draft && !validationKey) saveMutation.mutate(draft);
              }}
              disabled={saveMutation.isPending || !!validationKey}
            >
              {saveMutation.isPending ? t('common.saving') : t('common.save')}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
