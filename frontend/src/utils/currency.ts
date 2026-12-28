const CURRENCY_SYMBOLS: Record<string, string> = {
  USD: '$',
  EUR: '€',
  GBP: '£',
  CHF: 'Fr.',
  JPY: '¥',
  CNY: '¥',
  CAD: '$',
  AUD: '$',
  INR: '₹',
  HKD: 'HK$',
  KRW: '₩',
  SEK: 'kr',
  NOK: 'kr',
  DKK: 'kr',
  PLN: 'zł',
  BRL: 'R$',
  TWD: 'NT$',
  SGD: 'S$',
  NZD: 'NZ$',
  MXN: 'MX$',
  BZD: 'BZ$',
  MYR: 'RM',
  CZK: 'Kč',
  THB: '฿',
  ZAR: 'R',
  TRY: '₺',
  RUB: '₽',
  HUF: 'Ft',
  ILS: '₪',
  UAH: '₴',
  IDR: 'Rp',
  PHP: '₱',
  EGP: 'E£',
  DOP: 'RD$',
  // The Saudi riyal sign (Unicode 17, 2025): most system fonts lack it yet,
  // so index.css supplies it from a one-glyph Noto Naskh Arabic subset (#3845).
  SAR: '\u20C1',
  RON: 'RON',
};

export function getCurrencySymbol(currencyCode: string): string {
  return CURRENCY_SYMBOLS[currencyCode.toUpperCase()] || currencyCode;
}

export const SUPPORTED_CURRENCIES = Object.entries(CURRENCY_SYMBOLS).map(([code, symbol]) => ({
  code,
  label: `${code} (${symbol})`,
}));
