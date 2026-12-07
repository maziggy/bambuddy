import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { Loader2, X } from 'lucide-react';
import { api, ApiError, type ExternalSlotSettings } from '../api/client';
import { externalSlotsQueryKey, safeExternalLink } from '../utils/externalSlot';
import { Card, CardContent } from './Card';
import { Button } from './Button';

export const EXTERNAL_SLOT_NAME_MAX = 50;
export const EXTERNAL_SLOT_LINK_MAX = 500;

interface ExternalSlotSettingsModalProps {
  printerId: number;
  /** The printer's external inputs: global tray id and the label it has without a name. */
  slots: { trayId: number; defaultLabel: string }[];
  settings: ExternalSlotSettings | undefined;
  onClose: () => void;
}

type Draft = Record<number, { name: string; link: string }>;

/**
 * Name and link of each external spool input of a printer (#3874).
 *
 * The name replaces "External" / Ext-L / Ext-R / Ext-N; the link adds an
 * "Open <name>" item to the slot's popover. Only http(s) links are accepted.
 */
export function ExternalSlotSettingsModal({ printerId, slots, settings, onClose }: ExternalSlotSettingsModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<Draft>(() =>
    Object.fromEntries(
      slots.map(({ trayId }) => [trayId, { name: settings?.[trayId]?.name ?? '', link: settings?.[trayId]?.link ?? '' }]),
    ),
  );
  const [saving, setSaving] = useState(false);
  // 'link': the API refused a link (422); 'other': permission, network, server.
  const [error, setError] = useState<'link' | 'other' | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, saving]);

  const linkInvalid = (trayId: number) => {
    const link = draft[trayId]?.link.trim() ?? '';
    return link !== '' && safeExternalLink(link) === null;
  };
  const anyInvalid = slots.some(({ trayId }) => linkInvalid(trayId));

  const save = async () => {
    if (anyInvalid) return;
    setSaving(true);
    setError(null);
    let saved = 0;
    try {
      for (const { trayId } of slots) {
        const name = draft[trayId].name.trim();
        const link = draft[trayId].link.trim();
        const before = settings?.[trayId];
        if (name === (before?.name ?? '') && link === (before?.link ?? '')) continue;
        await api.saveExternalSlot(printerId, trayId, { name: name || null, link: link || null });
        saved += 1;
      }
      onClose();
    } catch (err) {
      // The API's text is English and technical: say it in the user's language,
      // and only blame the links when the API refused one.
      setError(err instanceof ApiError && err.status === 422 ? 'link' : 'other');
    } finally {
      // Also after a failure part-way through several inputs: the card shows what was saved.
      if (saved > 0) await queryClient.invalidateQueries({ queryKey: externalSlotsQueryKey(printerId) });
      setSaving(false);
    }
  };

  const inputClass =
    'w-full px-3 py-2 bg-bambu-dark border rounded-lg text-white text-sm placeholder-bambu-gray/50 focus:outline-none';

  // Portaled out of the printer card (its scaled styles must not reach the
  // dialog), and clicks stopped: React still bubbles a portal's events to the
  // card, whose click handler opens the compact card view.
  return createPortal(
    <div
      className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4"
      onClick={(e) => {
        e.stopPropagation();
        if (!saving) onClose();
      }}
    >
      <Card
        className="w-full max-w-md max-h-[90vh] overflow-y-auto"
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="external-slot-settings-title"
      >
        <CardContent className="p-6">
          <div className="flex items-start justify-between gap-4 mb-1">
            <h3 id="external-slot-settings-title" className="text-lg font-semibold text-white">
              {t('printers.externalSlotSettings.title')}
            </h3>
            <button
              type="button"
              onClick={onClose}
              disabled={saving}
              className="p-1 text-bambu-gray hover:text-white rounded"
              aria-label={t('common.close')}
            >
              <X className="w-5 h-5" />
            </button>
          </div>
          <p className="text-sm text-bambu-gray mb-4">{t('printers.externalSlotSettings.description')}</p>

          <div className="space-y-4">
            {slots.map(({ trayId, defaultLabel }) => (
              <fieldset key={trayId} className="space-y-2" data-testid={`external-slot-settings-${trayId}`}>
                {slots.length > 1 && <legend className="text-xs font-medium text-white mb-1">{defaultLabel}</legend>}
                <label className="block">
                  <span className="block text-xs text-bambu-gray mb-1">{t('printers.externalSlotSettings.name')}</span>
                  <input
                    type="text"
                    value={draft[trayId].name}
                    maxLength={EXTERNAL_SLOT_NAME_MAX}
                    placeholder={defaultLabel}
                    onChange={(e) => setDraft((d) => ({ ...d, [trayId]: { ...d[trayId], name: e.target.value } }))}
                    className={`${inputClass} border-bambu-dark-tertiary focus:border-bambu-green`}
                  />
                </label>
                <label className="block">
                  <span className="block text-xs text-bambu-gray mb-1">{t('printers.externalSlotSettings.link')}</span>
                  <input
                    type="url"
                    inputMode="url"
                    value={draft[trayId].link}
                    maxLength={EXTERNAL_SLOT_LINK_MAX}
                    placeholder="http://feeder.local/"
                    aria-invalid={linkInvalid(trayId)}
                    onChange={(e) => setDraft((d) => ({ ...d, [trayId]: { ...d[trayId], link: e.target.value } }))}
                    className={`${inputClass} ${linkInvalid(trayId) ? 'border-red-500' : 'border-bambu-dark-tertiary focus:border-bambu-green'}`}
                  />
                  {linkInvalid(trayId) && (
                    <span className="block text-xs text-red-400 mt-1">{t('printers.externalSlotSettings.linkInvalid')}</span>
                  )}
                </label>
              </fieldset>
            ))}
          </div>

          {error && <p className="text-sm text-red-400 mt-4" role="alert">{t(error === 'link' ? 'printers.externalSlotSettings.saveFailed' : 'printers.externalSlotSettings.saveError')}</p>}

          <div className="flex gap-3 mt-6">
            <Button variant="secondary" onClick={onClose} className="flex-1" disabled={saving}>
              {t('common.cancel')}
            </Button>
            <Button onClick={save} className="flex-1" disabled={saving || anyInvalid}>
              {saving ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : null}
              {t('common.save')}
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>,
    document.body,
  );
}
