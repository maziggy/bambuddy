import { useCallback } from 'react';
import { NavLink } from 'react-router';
import { Menu } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { MobileTabItem } from '../utils/mobileTabBar';

interface MobileTabBarProps {
  items: MobileTabItem[];
  moreLabel: string;
  onMore: () => void;
}

/**
 * Bottom tab bar for phones (hidden from the `md` breakpoint up, so tablets
 * keep their drawer-based navigation). Shows the core operator destinations
 * and a "more" button that opens the existing sidebar drawer, so nothing is
 * reachable only through the bar. Which items appear and in what order is
 * decided by the caller from the permission- and order-aware sidebar list —
 * this component only renders what it is given.
 */
export function MobileTabBar({ items, moreLabel, onMore }: MobileTabBarProps) {
  const { t, i18n } = useTranslation();

  const label = useCallback((item: MobileTabItem) => {
    const defaultValue = i18n.resolvedLanguage?.startsWith('de')
      ? item.defaultLabelDe ?? item.defaultLabel
      : item.defaultLabel;
    return t(item.labelKey, { defaultValue });
  }, [i18n.resolvedLanguage, t]);

  if (items.length === 0) return null;

  return (
    <nav
      aria-label={moreLabel}
      className="fixed bottom-0 left-0 right-0 z-40 bg-bambu-dark-secondary border-t border-bambu-dark-tertiary pb-[var(--safe-bottom)] pl-[max(0px,var(--safe-left))] pr-[max(0px,var(--safe-right))] md:hidden"
    >
      <div className="mx-auto flex h-14 w-full max-w-md items-stretch">
        {items.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            className={({ isActive }) =>
              `flex min-h-11 flex-1 flex-col items-center justify-center gap-0.5 px-2 text-center transition-colors ${
                isActive ? 'text-bambu-green' : 'text-bambu-gray hover:text-white'
              }`
            }
          >
            <item.icon className="h-5 w-5 shrink-0" aria-hidden="true" />
            <span className="w-full truncate text-[10px] leading-tight">{label(item)}</span>
          </NavLink>
        ))}
        <button
          onClick={onMore}
          className="flex min-h-11 flex-1 flex-col items-center justify-center gap-0.5 px-2 text-center text-bambu-gray transition-colors hover:text-white"
          aria-label={moreLabel}
        >
          <Menu className="h-5 w-5 shrink-0" aria-hidden="true" />
          <span className="w-full truncate text-[10px] leading-tight">{moreLabel}</span>
        </button>
      </div>
    </nav>
  );
}
