/**
 * The plate check's per-camera counts in Polish, Russian, Ukrainian and Czech
 * (#3870): these need few and many forms; without them i18next shows the
 * English text for 2-4 (and in pl / ru / uk for 5+ and 0).
 */
import { describe, it, expect } from 'vitest';
import i18next from 'i18next';
import en from '../../i18n/locales/en';
import pl from '../../i18n/locales/pl';
import ru from '../../i18n/locales/ru';
import uk from '../../i18n/locales/uk';
import cs from '../../i18n/locales/cs';

async function translator(lng: string) {
  const instance = i18next.createInstance();
  await instance.init({
    lng,
    fallbackLng: 'en',
    resources: { en: { translation: en }, pl: { translation: pl }, ru: { translation: ru }, uk: { translation: uk }, cs: { translation: cs } },
    interpolation: { escapeValue: false },
  });
  return instance.t.bind(instance);
}

const KEYS = [
  'printers.plateDetection.referenceCameraHint',
  'printers.plateDetection.refsCountCamera',
  'printers.plateDetection.referenceSlotsShared',
];

describe('camera plurals in pl / ru / uk / cs (#3870)', () => {
  it.each(['pl', 'ru', 'uk', 'cs'])('%s: never falls back to English for 0, 1, 2 or 5', async (lng) => {
    const t = await translator(lng);
    const tEn = await translator('en');
    for (const key of KEYS) {
      for (const count of [0, 1, 2, 5]) {
        const text = t(key, { camera: 'BirdsEye', count });
        expect(text, `${key} count=${count}`).not.toBe(tEn(key, { camera: 'BirdsEye', count }));
        expect(text).toContain(String(count));
      }
    }
  });

  it.each([
    ['pl', ['BirdsEye: 1 wzorzec', 'BirdsEye: 2 wzorce', 'BirdsEye: 5 wzorców']],
    ['ru', ['BirdsEye: 1 эталон', 'BirdsEye: 2 эталона', 'BirdsEye: 5 эталонов']],
    ['uk', ['BirdsEye: 1 еталон', 'BirdsEye: 2 еталони', 'BirdsEye: 5 еталонів']],
    ['cs', ['BirdsEye: 1 reference', 'BirdsEye: 2 reference', 'BirdsEye – reference: 5']],
  ])('%s: the header count takes the right form for 1, 2 and 5', async (lng, expected) => {
    const t = await translator(lng);
    expect([1, 2, 5].map((count) => t('printers.plateDetection.refsCountCamera', { camera: 'BirdsEye', count }))).toEqual(
      expected,
    );
  });
});
