import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { MixedFilament } from '../types/plates';
import { useMixRecipes } from '../utils/filamentMixer';
import { MixEditor, type MixEdit } from './MixEditor';
import { describeMix, mixSwatch } from '../utils/mixedFilaments';

interface MixedFilamentListProps {
  /** The plate's mixed filaments (#3901); renders nothing when there are none. */
  mixes: MixedFilament[] | undefined;
  /** The plate's physical filaments the mixes are printed from. */
  filaments: ReadonlyArray<{ slot_id: number; color: string }>;
  /** The color label each physical row shows, index-aligned with `filaments`. */
  labels?: ReadonlyArray<string>;
  /** The Slice dialog's edits by mix slot (#3919); with `onEdit`, each mix can be tuned. */
  edits?: ReadonlyMap<number, MixEdit>;
  onEdit?: (slotId: number, edit: MixEdit | null) => void;
  /** Colors to show in place of the mixes' own, by mix slot: the Slice dialog's recolors. */
  shownColors?: ReadonlyMap<number, string>;
}

/**
 * A plate's mixed filaments, under its physical ones: what each mix looks like
 * and what it is printed from. A mix is never a slot, so nothing here maps or
 * picks; Bambuddy sends the printer -1 for it, as Bambu Studio does.
 */
export function MixedFilamentList({ mixes, filaments, labels, edits, onEdit, shownColors }: MixedFilamentListProps) {
  const { t } = useTranslation();
  // Gradient swatches use Studio's measured blends once they are loaded.
  useMixRecipes();
  const [open, setOpen] = useState<number | null>(null);
  if (!mixes || mixes.length === 0) return null;

  const slotLabel = (n: number) => t('mixedFilament.slotN', { n });

  // A CMYKW project easily has two dozen mixes, each only a few words long, so
  // they fill the width in as many columns as fit rather than one per line.
  // CSS columns rather than a grid: the list reads down each column, in slot
  // order, then across. Never more columns than mixes: the column width is a
  // minimum, so a single mix gets the whole width instead of wrapping in the
  // first of several empty columns.
  return (
    <div className="mt-2 text-xs">
      <p className="mb-1.5 text-bambu-gray" title={t('mixedFilament.hint')}>
        {`${t('mixedFilament.heading')} · ${mixes.length}`}
      </p>
      <div data-testid="mix-grid" className="columns-[17rem] gap-x-4" style={{ columnCount: mixes.length }}>
        {mixes.map((mix) => {
          const edit = edits?.get(mix.slot_id);
          // The row reads as the mix will print: an edit's shares, range and color.
          const shownColor = shownColors?.get(mix.slot_id);
          const shown = edit
            ? {
                ...mix,
                color: shownColor ?? edit.color,
                ratios: edit.ratios ?? mix.ratios,
                gradient:
                  edit.gradientRange && mix.gradient
                    ? { start: edit.gradientRange[0], end: edit.gradientRange[1] }
                    : mix.gradient,
              }
            : shownColor
              ? { ...mix, color: shownColor }
              : mix;
          const recipe = describeMix(shown, filaments, labels, slotLabel);
          const swatch = mixSwatch(shown, recipe);
          const isOpen = onEdit !== undefined && open === mix.slot_id;
          return (
            // The open mix and its editor form one raised panel, set apart from
            // the rows around it; closed, the panel has no visible edge.
            <div
              key={mix.slot_id}
              data-testid={`mix-panel-${mix.slot_id}`}
              data-open={isOpen}
              className={`-mx-2 px-2 break-inside-avoid rounded-lg border ${
                isOpen ? 'my-1.5 py-2 border-bambu-green/40 bg-bambu-dark shadow-lg' : 'border-transparent'
              }`}
            >
            <div
              data-testid={`mix-row-${mix.slot_id}`}
              className={`flex items-start gap-x-1.5 break-inside-avoid ${isOpen ? '' : 'mb-1.5'}`}
            >
              <span
                data-testid="mix-swatch"
                className="mt-0.5 w-3 h-3 rounded-full border border-white/20 flex-shrink-0"
                // Longhands only. Mixed with the background shorthand, a
                // backgroundOrigin is reset by the browser each time React
                // rewrites the background (a recolor or a tuned mix), and the
                // gradient then repeats under the border, rimming the swatch
                // with the opposite end's color.
                style={
                  swatch.startsWith('linear-gradient')
                    ? { backgroundImage: swatch, backgroundOrigin: 'border-box' }
                    : { backgroundColor: swatch }
                }
                aria-hidden="true"
              />
              {/* One block beside the swatch, so a long recipe wraps under its first
                  color; each separator stays on the line of the color after it. */}
              <span className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
                {recipe.parts.map((part, i) => (
                  <span key={part.slotId} data-testid="mix-part" className="flex items-center gap-1.5 whitespace-nowrap">
                    {i > 0 && <span className="text-bambu-gray">{recipe.gradient ? '→' : '+'}</span>}
                    <span className="flex items-center gap-1 text-white">
                      <span
                        className="w-2 h-2 rounded-full border border-white/20 flex-shrink-0"
                        style={{ background: part.color ?? 'transparent' }}
                        aria-hidden="true"
                      />
                      {part.percent === null ? part.label : `${part.label} ${part.percent}%`}
                    </span>
                  </span>
                ))}
                {recipe.gradient && (
                  <span className="whitespace-nowrap text-bambu-gray">{`${recipe.gradient.start}% → ${recipe.gradient.end}%`}</span>
                )}
              </span>
              {onEdit && (
                <button
                  type="button"
                  onClick={() => setOpen(isOpen ? null : mix.slot_id)}
                  aria-expanded={isOpen}
                  // Muted until it matters: green once the mix is tuned, white while open.
                  className={`ml-auto pl-2 whitespace-nowrap hover:underline ${
                    isOpen ? 'text-white' : edit ? 'text-bambu-green' : 'text-bambu-gray hover:text-bambu-green'
                  }`}
                >
                  {isOpen ? t('common.close') : t('slice.mixed.edit')}
                </button>
              )}
            </div>
            {isOpen && onEdit && (
              <MixEditor
                mix={mix}
                parts={recipe.parts.map((p) => ({ slotId: p.slotId, color: p.color ?? '', label: p.label }))}
                edit={edit}
                onChange={(next) => onEdit(mix.slot_id, next)}
              />
            )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
