/**
 * Only English is bundled; the other languages load when used (#3175).
 */
import { describe, it, expect, afterEach } from 'vitest';
import i18n, { localeBackend, withPluralForms } from '../../i18n';
import en from '../../i18n/locales/en';
import de from '../../i18n/locales/de';
import pl from '../../i18n/locales/pl';

function read(language: string) {
  return new Promise<{ error: unknown; data: unknown }>((resolve) => {
    localeBackend.read(language, 'translation', (error, data) => resolve({ error, data }));
  });
}

afterEach(async () => {
  await i18n.changeLanguage('en');
});

describe('locale loading', () => {
  it('starts with English only', () => {
    expect(i18n.hasResourceBundle('en', 'translation')).toBe(true);
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(false);
    expect(i18n.t('nav.printers')).toBe(en.nav.printers);
  });

  it('hands i18next the file of the language asked for', async () => {
    const { error, data } = await read('de');

    expect(error).toBeNull();
    expect(data).toEqual(de);
  });

  it('answers an unknown language with nothing, so English stays the fallback', async () => {
    const { error, data } = await read('xx');

    expect(error).toBeNull();
    expect(data).toEqual({});
  });

  it('loads a language before switching to it', async () => {
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(false);

    await i18n.changeLanguage('ja');

    expect(i18n.language).toBe('ja');
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(true);
    expect(i18n.t('nav.printers')).not.toBe(en.nav.printers);
  });

  it('loads a regional language by its full code', async () => {
    await i18n.changeLanguage('pt-BR');

    expect(i18n.hasResourceBundle('pt-BR', 'translation')).toBe(true);
    expect(i18n.t('nav.printers')).not.toBe(en.nav.printers);
  });

  it('maps a browser region to its supported language', async () => {
    await i18n.changeLanguage('de-AT');

    expect(i18n.t('nav.printers')).toBe(de.nav.printers);
  });

  it('counts in a language with more plural forms read in that language, not English', async () => {
    await i18n.changeLanguage('pl');

    for (const count of [3, 7, 1.5]) {
      expect(i18n.t('archives.card.reprintCount', { count })).toBe(
        pl.archives.card.reprintCount_other.replace('{{count}}', String(count)),
      );
    }
    expect(i18n.t('archives.card.reprintCount', { count: 1 })).toBe(
      pl.archives.card.reprintCount_one.replace('{{count}}', '1'),
    );
  });

  it('fills only the plural forms a language lacks', () => {
    const filled = withPluralForms({ a: { n_one: 'one', n_other: 'other', n_few: 'few', plain: 'x' } }, 'cs');

    expect(filled).toEqual({ a: { n_one: 'one', n_other: 'other', n_few: 'few', n_many: 'other', plain: 'x' } });
    // English and German have no other forms: the file is handed over as it is.
    expect(withPluralForms(de, 'de')).toBe(de);
  });
});
