import type { LucideIcon } from 'lucide-react';

export interface MobileTabItem {
  id: string;
  to: string;
  icon: LucideIcon;
  labelKey: string;
  defaultLabel?: string;
  defaultLabelDe?: string;
}

// The curated core destinations for phones: status, printers, queue. Which of
// them actually appear (permissions, user-hidden items) and in what order is
// decided by the sidebar list passed to selectMobileTabItems.
const MOBILE_TAB_ITEM_IDS = ['dashboard', 'printers', 'queue'];

/**
 * Picks the bottom-tab-bar destinations from the permission- and order-aware
 * sidebar list: an item appears only if the sidebar shows it, and the tab
 * order follows the sidebar order (user reordering and hiding included).
 */
export function selectMobileTabItems(
  orderedSidebarIds: string[],
  navItemsById: Map<string, MobileTabItem>,
): MobileTabItem[] {
  const wanted = new Set(MOBILE_TAB_ITEM_IDS);
  return orderedSidebarIds
    .filter((id) => wanted.has(id))
    .map((id) => navItemsById.get(id))
    .filter((item): item is MobileTabItem => Boolean(item));
}
