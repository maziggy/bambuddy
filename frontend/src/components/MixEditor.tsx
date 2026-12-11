import { useTranslation } from 'react-i18next';
import type { MixedFilament } from '../types/plates';
import { studioMixColor, studioRatios } from '../utils/mixedFilaments';

/** One mix's tuning in the Slice dialog (#3919), sent with the slice only. */
export interface MixEdit {
  ratios?: number[];
  gradientRange?: [number, number];
  /** Bambu Studio's color for the edited mix, written as its filament_colour. */
  color: string;
}

export interface MixPart {
  slotId: number;
  color: string;
  label: string;
}

interface MixEditorProps {
  mix: MixedFilament;
  /** The mix's components in order, with the colors picked in the dialog. */
  parts: ReadonlyArray<MixPart>;
  edit?: MixEdit;
  /** The new edit, or null to go back to the project's mix. */
  onChange: (edit: MixEdit | null) => void;
}

const MIN = 1;
const percent = (share: number) => Math.round(share * 100);
const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/**
 * Whole-percent controls for a mix: one slider for two components, a field per
 * component with the last taking the rest for three or more, and the two ends
 * for a gradient. A share never drops below 1%: tuning a filament down is the
 * point, taking it out of the mix is not.
 */
export function MixEditor({ mix, parts, edit, onChange }: MixEditorProps) {
  const { t } = useTranslation();
  const colorOf = (slotId: number) => parts.find((p) => p.slotId === slotId)?.color;
  const color = (ratios?: number[]) => studioMixColor(mix, colorOf, ratios) ?? mix.color;

  const setRatios = (ints: number[]) => {
    const ratios = ints.map((v) => v / 100);
    onChange({ ratios, color: color(ratios) });
  };

  let controls;
  if (mix.gradient) {
    const [start, end] = (edit?.gradientRange ?? [mix.gradient.start, mix.gradient.end]).map(percent);
    const setEnd = (which: 0 | 1, raw: string) => {
      const v = clamp(Math.round(Number(raw) || 0), MIN, 100 - MIN);
      const ends: [number, number] = which === 0 ? [v / 100, end / 100] : [start / 100, v / 100];
      onChange({ gradientRange: ends, color: color() });
    };
    controls = (
      <div className="space-y-1">
        {([0, 1] as const).map((which) => (
          <label key={which} className="flex items-center gap-2">
            <span className="w-14 text-bambu-gray">
              {which === 0 ? t('slice.mixed.gradientStart') : t('slice.mixed.gradientEnd')}
            </span>
            <input
              type="range"
              min={MIN}
              max={100 - MIN}
              value={which === 0 ? start : end}
              onChange={(e) => setEnd(which, e.target.value)}
              aria-label={`${which === 0 ? t('slice.mixed.gradientStart') : t('slice.mixed.gradientEnd')} (${parts[0]?.label ?? ''})`}
              className="flex-1 accent-bambu-green"
            />
            <span className="w-24 text-white tabular-nums">{`${parts[0]?.label ?? ''} ${which === 0 ? start : end}%`}</span>
          </label>
        ))}
      </div>
    );
  } else {
    const shares = (edit?.ratios ?? studioRatios(mix)).map(percent);
    // The last share is whatever the others leave, so the shares always add up to 100.
    const lead = shares.slice(0, -1);
    const rest = 100 - lead.reduce((s, v) => s + v, 0);
    const setLead = (i: number, raw: string) => {
      const others = lead.reduce((s, v, j) => (j === i ? s : s + v), 0);
      const v = clamp(Math.round(Number(raw) || 0), MIN, 100 - MIN - others);
      const next = lead.map((x, j) => (j === i ? v : x));
      setRatios([...next, 100 - next.reduce((s, x) => s + x, 0)]);
    };
    const last = parts[parts.length - 1];
    controls =
      parts.length === 2 ? (
        <label className="flex items-center gap-2">
          <span className="w-24 text-white tabular-nums">{`${parts[0].label} ${lead[0]}%`}</span>
          <input
            type="range"
            min={MIN}
            max={100 - MIN}
            value={lead[0]}
            onChange={(e) => setLead(0, e.target.value)}
            aria-label={t('slice.mixed.shareOf', { name: parts[0].label })}
            className="flex-1 accent-bambu-green"
          />
          <span className="w-24 text-right text-white tabular-nums">{`${last.label} ${rest}%`}</span>
        </label>
      ) : (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {parts.slice(0, -1).map((part, i) => (
            <label key={part.slotId} className="flex items-center gap-1 text-white">
              {part.label}
              <input
                type="number"
                min={MIN}
                max={100 - MIN}
                value={lead[i]}
                onChange={(e) => setLead(i, e.target.value)}
                aria-label={t('slice.mixed.shareOf', { name: part.label })}
                className="w-14 px-1 py-0.5 bg-bambu-dark border border-bambu-dark-tertiary rounded text-white"
              />
              %
            </label>
          ))}
          <span className="text-bambu-gray">{t('slice.mixed.remainder', { name: last.label, percent: rest })}</span>
        </div>
      );
  }

  const after = edit?.color ?? color(edit?.ratios);
  return (
    <div
      data-testid={`mix-editor-${mix.slot_id}`}
      className="mt-2 pt-2 space-y-2 border-t border-bambu-dark-tertiary text-xs"
    >
      {controls}
      <p className="text-bambu-gray/70">{t('slice.mixed.minShare')}</p>
      <div className="flex items-center gap-2 text-bambu-gray">
        <span>{t('slice.mixed.before')}</span>
        <span
          data-testid="mix-before"
          className="w-5 h-5 rounded-full border border-white/20"
          style={{ background: mix.color }}
          aria-hidden="true"
        />
        <span aria-hidden="true">→</span>
        <span
          data-testid="mix-after"
          className="w-5 h-5 rounded-full border border-white/20"
          style={{ background: after }}
          aria-hidden="true"
        />
        <span>{t('slice.mixed.after')}</span>
        {edit && (
          <button type="button" onClick={() => onChange(null)} className="ml-auto text-bambu-green hover:underline">
            {t('slice.mixed.reset')}
          </button>
        )}
      </div>
    </div>
  );
}
