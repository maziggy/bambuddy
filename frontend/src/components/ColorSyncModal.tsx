import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Cloud, Loader2, Search } from 'lucide-react';
import { api } from '../api/client';
import type { ColorSyncManufacturer } from '../api/client';
import { Card, CardContent } from './Card';
import { Button } from './Button';

interface ColorSyncModalProps {
  /** `null` = every manufacturer (the sync without a selection). */
  onStart: (manufacturerIds: number[] | null) => void;
  onClose: () => void;
}

// The manufacturers picked for the last sync, kept in the browser (a display preference, like the printer filters).
const REMEMBERED_SELECTION_KEY = 'colorSyncManufacturers';

function readRememberedSelection(): number[] | null {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(REMEMBERED_SELECTION_KEY) ?? 'null');
    if (Array.isArray(parsed) && parsed.every((id) => Number.isInteger(id))) return parsed as number[];
  } catch {
    // Unreadable or blocked storage: act as if nothing was remembered.
  }
  return null;
}

function rememberSelection(ids: number[]) {
  try {
    localStorage.setItem(REMEMBERED_SELECTION_KEY, JSON.stringify(ids));
  } catch {
    // Storage blocked or full: the sync still runs, the choice is just not kept.
  }
}

/** Pick the FilamentColors.xyz manufacturers to sync into the color catalog. */
export function ColorSyncModal({ onStart, onClose }: ColorSyncModalProps) {
  const { t } = useTranslation();
  const [manufacturers, setManufacturers] = useState<ColorSyncManufacturer[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [syncAll, setSyncAll] = useState(false);
  const [search, setSearch] = useState('');

  useEffect(() => {
    let cancelled = false;
    api
      .getColorSyncManufacturers()
      .then((list) => {
        if (cancelled) return;
        setManufacturers(list);
        // The last selection wins, as far as those manufacturers still exist. Without one, the
        // manufacturers the catalog already has colors for: the usual reason to sync again.
        const known = new Set(list.map((m) => m.id));
        const remembered = (readRememberedSelection() ?? []).filter((id) => known.has(id));
        setSelected(new Set(remembered.length > 0 ? remembered : list.filter((m) => m.in_catalog).map((m) => m.id)));
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return (manufacturers ?? []).filter((m) => needle === '' || m.name.toLowerCase().includes(needle));
  }, [manufacturers, search]);

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  // Select all / none act on what the search shows, so a filtered list can be ticked in one go.
  const setVisible = (checked: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      for (const m of visible) {
        if (checked) next.add(m.id);
        else next.delete(m.id);
      }
      return next;
    });
  };

  const canStart = syncAll || selected.size > 0;

  const start = () => {
    if (syncAll) {
      onStart(null);
      return;
    }
    const ids = [...selected];
    rememberSelection(ids);
    onStart(ids);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={onClose}>
      <Card className="flex max-h-[85vh] w-full max-w-lg flex-col" onClick={(e: React.MouseEvent) => e.stopPropagation()}>
        <CardContent className="flex min-h-0 flex-1 flex-col gap-4 p-6">
          <div>
            <h3 className="mb-1 text-lg font-semibold text-white">{t('settings.colorCatalog.syncSelectTitle')}</h3>
            <p className="text-sm text-bambu-gray">{t('settings.colorCatalog.syncSelectHint')}</p>
          </div>

          <label className="flex cursor-pointer items-center gap-2 text-sm text-white">
            <input
              type="checkbox"
              checked={syncAll}
              onChange={(e) => setSyncAll(e.target.checked)}
              className="h-4 w-4 cursor-pointer accent-bambu-green"
            />
            {t('settings.colorCatalog.syncAllManufacturers')}
          </label>

          {failed ? (
            <p className="py-6 text-center text-sm text-red-400">{t('settings.colorCatalog.syncLoadManufacturersFailed')}</p>
          ) : manufacturers === null ? (
            <div className="flex items-center justify-center py-8 text-bambu-gray">
              <Loader2 className="mr-2 h-5 w-5 animate-spin" />
              {t('common.loading')}
            </div>
          ) : (
            <div className={`flex min-h-0 flex-1 flex-col gap-2 ${syncAll ? 'pointer-events-none opacity-50' : ''}`}>
              <div className="flex items-center gap-2">
                <div className="relative flex-1">
                  <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-bambu-gray" />
                  <input
                    type="text"
                    className="w-full rounded-lg border border-bambu-dark-tertiary bg-bambu-dark py-2 pl-10 pr-3 text-white placeholder-bambu-gray focus:border-bambu-green focus:outline-none"
                    placeholder={t('settings.colorCatalog.syncSearchManufacturer')}
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    disabled={syncAll}
                  />
                </div>
                <button
                  type="button"
                  onClick={() => setVisible(true)}
                  disabled={syncAll}
                  className="whitespace-nowrap px-2 py-1 text-sm text-bambu-gray hover:text-white"
                >
                  {t('common.selectAll')}
                </button>
                <button
                  type="button"
                  onClick={() => setVisible(false)}
                  disabled={syncAll}
                  className="whitespace-nowrap px-2 py-1 text-sm text-bambu-gray hover:text-white"
                >
                  {t('common.deselectAll')}
                </button>
              </div>
              <ul className="min-h-0 flex-1 overflow-auto rounded-lg border border-bambu-dark-tertiary">
                {visible.map((m) => (
                  <li key={m.id} className="border-b border-bambu-dark-tertiary last:border-b-0">
                    <label className="flex cursor-pointer items-center gap-2 px-3 py-2 text-sm text-white hover:bg-bambu-dark">
                      <input
                        type="checkbox"
                        checked={selected.has(m.id)}
                        onChange={() => toggle(m.id)}
                        disabled={syncAll}
                        className="h-4 w-4 cursor-pointer accent-bambu-green"
                      />
                      {m.name}
                    </label>
                  </li>
                ))}
              </ul>
              {!syncAll && (
                <p className="text-xs text-bambu-gray">
                  {t('settings.colorCatalog.syncSelectedCount', { count: selected.size })}
                </p>
              )}
            </div>
          )}

          <div className="flex gap-3">
            <Button variant="secondary" onClick={onClose} className="flex-1">
              {t('common.cancel')}
            </Button>
            <Button
              onClick={start}
              disabled={!canStart}
              className="flex-1"
            >
              <Cloud className="h-4 w-4" />
              {t('settings.colorCatalog.syncStart')}
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
