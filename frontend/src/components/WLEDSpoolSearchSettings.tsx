import { useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Lightbulb, RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { api, ApiError } from '../api/client';
import type { WLEDSpoolSearchConfig } from '../api/client';
import { Button } from './Button';
import { Card, CardContent, CardHeader } from './Card';
import { useToast } from '../contexts/ToastContext';
import { registerSettingsSearch } from '../lib/settingsSearch';

registerSettingsSearch({
  labelKey: 'wled.spoolSearch.title',
  tab: 'wled',
  keywords: 'wled led spool search highlight filament storage location',
  anchor: 'card-wled-spool-search',
});

const QUERY_KEY = ['wledSpoolSearchConfig'] as const;

function cloneConfig(config: WLEDSpoolSearchConfig): WLEDSpoolSearchConfig {
  return { ...config };
}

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

  useEffect(() => {
    if (data && !initialized.current) {
      initialized.current = true;
      setDraft(cloneConfig(data));
    }
  }, [data]);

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

  if (isLoading) return <p className="text-bambu-gray">{t('common.loading')}</p>;

  return (
    <div id="card-wled-spool-search" className="mt-8 max-w-7xl space-y-5">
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

              <p className="text-xs text-bambu-gray">{t('wled.spoolSearch.hint')}</p>

              <label className="block max-w-md">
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
                  checked={draft.spool_color}
                  onChange={(event) => update((current) => ({ ...current, spool_color: event.target.checked }))}
                  className="h-5 w-5 accent-bambu-green"
                />
                {t('wled.spoolSearch.spoolColor')}
              </label>
            </CardContent>
          </Card>

          <div className="flex justify-end">
            <Button
              onClick={() => saveMutation.mutate(draft)}
              disabled={saveMutation.isPending}
            >
              {saveMutation.isPending ? t('common.saving') : t('common.save')}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
