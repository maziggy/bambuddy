import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import i18n, { i18nReady } from '../../i18n';
import cs from '../../i18n/locales/cs';

function leaves(object: object, prefix = '', result = new Map<string, string>()) {
  for (const [name, value] of Object.entries(object)) {
    const key = prefix ? `${prefix}.${name}` : name;
    if (typeof value === 'string') result.set(key, value);
    else leaves(value, key, result);
  }
  return result;
}

const strings = leaves(cs);
const pluralKeys = [...strings.keys()]
  .filter((key) => key.endsWith('_other') && strings.has(key.slice(0, -6) + '_one'))
  .map((key) => key.slice(0, -6));
const t = i18n.getFixedT('cs');

beforeAll(async () => {
  await i18nReady;
  await i18n.loadLanguages('cs');
  expect(i18n.hasResourceBundle('cs', 'translation')).toBe(true);
});

afterEach(async () => {
  await i18n.changeLanguage('en');
});

describe('Czech plural rendering', () => {
  // Exercise the real lazy loader: checking catalog strings alone misses the
  // English fallback when Intl.PluralRules selects Czech _few or _many.
  it.each([0, 1, 2, 3, 4, 5, 21, 100, 1.5])('uses Czech for every plural pair at count %s', (count) => {
    expect(pluralKeys.length).toBeGreaterThan(0);
    for (const key of pluralKeys) {
      const options = { count, n: count };
      const expected = t(`${key}_${count === 1 ? 'one' : 'other'}`, options);
      expect(t(key, options), key).toBe(expected);
    }
  });

  it('loads Czech for a regional browser language', async () => {
    await i18n.changeLanguage('cs-CZ');
    expect(i18n.resolvedLanguage).toBe('cs');
    expect(i18n.t('nav.printers')).toBe('Tiskárny');
    expect(i18n.t('uploadModal.filesUploaded', { count: 3 })).toBe('Nahrané soubory: 3');
  });
});
