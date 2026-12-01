import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ChevronRight } from 'lucide-react';
import { api } from '../api/client';
import { registerSettingsSearch } from '../lib/settingsSearch';
import {
  parseHiddenPatterns,
  parseHiddenPresets,
  serializeHiddenPatterns,
  serializeHiddenPresets,
  type HiddenPatternsError,
} from '../utils/hiddenFiles';

registerSettingsSearch({
  labelKey: 'settings.hiddenFiles.title',
  tab: 'general',
  keywords: 'hidden system files external folder nas eadir recycle ds_store thumbs dotfiles exclude ignore pattern glob synology qnap truenas unraid windows macos',
  anchor: 'hidden-system-files',
});

interface HiddenSystemFilesSettingsProps {
  presets: string | undefined;
  patterns: string | undefined;
  onPresetsChange: (value: string) => void;
  onPatternsChange: (value: string) => void;
}

/** File Manager settings: what scans of external folders treat as hidden (#3142). */
export function HiddenSystemFilesSettings({
  presets,
  patterns,
  onPresetsChange,
  onPatternsChange,
}: HiddenSystemFilesSettingsProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  // What is being typed; saved when the field loses focus, so a half-typed
  // pattern such as "*" is never stored.
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState<HiddenPatternsError | null>(null);
  const { data: catalog = [] } = useQuery({
    queryKey: ['library-hidden-file-presets'],
    queryFn: api.getHiddenFilePresets,
    staleTime: Infinity,
  });

  const allIds = catalog.map((preset) => preset.id);
  const enabled = parseHiddenPresets(presets, allIds);
  const saved = parseHiddenPatterns(patterns);

  const togglePreset = (id: string) => {
    const next = enabled.includes(id) ? enabled.filter((other) => other !== id) : [...enabled, id];
    onPresetsChange(serializeHiddenPresets(next, allIds));
  };

  const commitPatterns = () => {
    if (draft === null) return;
    const result = serializeHiddenPatterns(draft);
    if ('error' in result) {
      setError(result.error);
      return;
    }
    setError(null);
    setDraft(null);
    onPatternsChange(result.value);
  };

  return (
    <div id="hidden-system-files" className="border-t border-bambu-dark-tertiary pt-3 mt-3">
      <p className="text-white">{t('settings.hiddenFiles.title')}</p>
      <p className="text-xs text-bambu-gray mt-1">{t('settings.hiddenFiles.help')}</p>
      <div className="flex flex-wrap gap-1.5 mt-2" role="group" aria-label={t('settings.hiddenFiles.title')}>
        {catalog.map((preset) => {
          const on = enabled.includes(preset.id);
          return (
            <button
              key={preset.id}
              type="button"
              aria-pressed={on}
              title={preset.patterns.join(', ')}
              onClick={() => togglePreset(preset.id)}
              className={`px-2.5 py-1 rounded-full text-xs border transition-colors ${
                on
                  ? 'bg-bambu-green/20 border-bambu-green text-bambu-green'
                  : 'bg-bambu-dark border-bambu-dark-tertiary text-bambu-gray hover:text-white'
              }`}
            >
              {preset.label}
            </button>
          );
        })}
      </div>
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls="hidden-file-patterns-panel"
        onClick={() => setExpanded(!expanded)}
        className="flex items-center gap-1 mt-2 text-sm text-bambu-gray hover:text-white"
      >
        <ChevronRight className={`w-3.5 h-3.5 transition-transform ${expanded ? 'rotate-90' : ''}`} />
        {t('settings.hiddenFiles.customPatterns', { number: saved.length })}
      </button>
      {expanded && (
        <div id="hidden-file-patterns-panel" className="mt-2">
          <textarea
            aria-label={t('settings.hiddenFiles.patternsLabel')}
            aria-invalid={error !== null}
            value={draft ?? saved.join('\n')}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={commitPatterns}
            rows={3}
            spellCheck={false}
            placeholder={'*.bak\nold_*'}
            className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm font-mono placeholder-bambu-gray focus:border-bambu-green focus:outline-none"
          />
          {error ? (
            <p role="alert" className="text-xs text-red-600 dark:text-red-400 mt-1">
              {t(`settings.hiddenFiles.${error.key}`, { ...error })}
            </p>
          ) : (
            <p className="text-xs text-bambu-gray mt-1">{t('settings.hiddenFiles.patternsHelp')}</p>
          )}
        </div>
      )}
    </div>
  );
}
