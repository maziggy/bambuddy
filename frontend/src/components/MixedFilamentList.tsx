import { Fragment } from 'react';
import { useTranslation } from 'react-i18next';
import type { MixedFilament } from '../types/plates';
import { describeMix } from '../utils/mixedFilaments';

interface MixedFilamentListProps {
  /** The plate's mixed filaments (#3901); renders nothing when there are none. */
  mixes: MixedFilament[] | undefined;
  /** The plate's physical filaments the mixes are printed from. */
  filaments: ReadonlyArray<{ slot_id: number; color: string }>;
  /** The color label each physical row shows, index-aligned with `filaments`. */
  labels?: ReadonlyArray<string>;
}

/**
 * A plate's mixed filaments, under its physical ones: what each mix looks like
 * and what it is printed from. A mix is never a slot, so nothing here maps or
 * picks; Bambuddy sends the printer -1 for it, as Bambu Studio does.
 */
export function MixedFilamentList({ mixes, filaments, labels }: MixedFilamentListProps) {
  const { t } = useTranslation();
  if (!mixes || mixes.length === 0) return null;

  const slotLabel = (n: number) => t('mixedFilament.slotN', { n });

  // A CMYKW project easily has two dozen mixes, each only a few words long, so
  // they fill the width in as many columns as fit rather than one per line.
  return (
    <div className="mt-2 text-xs">
      <p className="mb-1.5 text-bambu-gray" title={t('mixedFilament.hint')}>
        {`${t('mixedFilament.heading')} · ${mixes.length}`}
      </p>
      <div data-testid="mix-grid" className="grid grid-cols-[repeat(auto-fill,minmax(14rem,1fr))] gap-x-4 gap-y-1.5">
        {mixes.map((mix) => {
          const recipe = describeMix(mix, filaments, labels, slotLabel);
          const swatch = recipe.gradient
            ? `linear-gradient(to right, ${recipe.parts.map((p) => p.color ?? '#808080').join(', ')})`
            : mix.color || '#808080';
          return (
            <div key={mix.slot_id} data-testid={`mix-row-${mix.slot_id}`} className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
              <span
                data-testid="mix-swatch"
                className="w-3 h-3 rounded-full border border-white/20 flex-shrink-0"
                style={{ background: swatch }}
                aria-hidden="true"
              />
              {recipe.parts.map((part, i) => (
                <Fragment key={part.slotId}>
                  {i > 0 && <span className="text-bambu-gray">{recipe.gradient ? '→' : '+'}</span>}
                  <span className="flex items-center gap-1 text-white">
                    <span
                      className="w-2 h-2 rounded-full border border-white/20 flex-shrink-0"
                      style={{ background: part.color ?? 'transparent' }}
                      aria-hidden="true"
                    />
                    {part.percent === null ? part.label : `${part.label} ${part.percent}%`}
                  </span>
                </Fragment>
              ))}
              {recipe.gradient && (
                <span className="text-bambu-gray">{`${recipe.gradient.start}% → ${recipe.gradient.end}%`}</span>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
