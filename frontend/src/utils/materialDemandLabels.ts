import type { ShoppingListDemand } from '../api/procurement';

const ORIGIN_OFFER_KEY = 'orders.runtimeDomain.materialDemand.originOffer';
const ORIGIN_ORDER_KEY = 'orders.runtimeDomain.materialDemand.originOrder';
const ORIGIN_SEPARATOR = '|';

type Translate = (key: string) => string;

export function formatOriginLabel(label: string | null | undefined, translate: Translate): string {
  if (!label) return '';
  return label
    .split(ORIGIN_SEPARATOR)
    .map((part) => {
      const separator = part.indexOf(':');
      if (separator <= 0) return part;
      const kind = part.slice(0, separator);
      const number = part.slice(separator + 1);
      return `${translate(kind === 'offer' ? ORIGIN_OFFER_KEY : ORIGIN_ORDER_KEY)} ${number}`;
    })
    .join(', ');
}

export function formatDemandOrigins(demands: ShoppingListDemand[] | undefined, translate: Translate): string {
  return (demands ?? [])
    .map((demand) => `${translate(demand.origin === 'offer' ? ORIGIN_OFFER_KEY : ORIGIN_ORDER_KEY)} ${demand.origin_number}`)
    .join(', ');
}
