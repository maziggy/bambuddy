import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { X } from 'lucide-react';
import type { ApprovedColor } from '../../api/client';
import { getColorName } from '../../utils/colors';
import { FilamentSwatch } from '../FilamentSwatch';

interface ApprovedColorsProps {
  /** The further colours the slot accepts, without its own. */
  colors: ApprovedColor[];
  onChange: (colors: ApprovedColor[]) => void;
  /** The picker that adds a colour, where there is one. */
  children?: ReactNode;
}

/** The "Also accepted:" line under a ticked "Force color match" (#3721). */
export function ApprovedColors({ colors, onChange, children }: ApprovedColorsProps) {
  const { t } = useTranslation();
  if (colors.length === 0 && !children) return null;
  return (
    <div data-testid="approved-colors" className="flex flex-wrap items-center gap-1.5 text-xs text-bambu-gray pl-5">
      <span>{t('printModal.approvedColors')}</span>
      {colors.map((c) => {
        const name = c.color_name || getColorName(c.color);
        return (
          <span
            key={`${c.color}|${c.tray_info_idx ?? ''}`}
            data-testid="approved-color"
            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border border-bambu-gray/30 text-white"
          >
            <FilamentSwatch rgba={c.color} className="w-3 h-3" effectSize="table" />
            {name}
            <button
              type="button"
              onClick={() => onChange(colors.filter((other) => other !== c))}
              className="text-bambu-gray hover:text-white transition-colors"
              title={t('printModal.removeApprovedColor', { color: name })}
              aria-label={t('printModal.removeApprovedColor', { color: name })}
            >
              <X className="w-3 h-3" />
            </button>
          </span>
        );
      })}
      {children && <div className="flex flex-1 min-w-[160px]">{children}</div>}
    </div>
  );
}
