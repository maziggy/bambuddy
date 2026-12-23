import i18n, { type BackendModule, type ResourceLanguage } from 'i18next';
import { initReactI18next } from 'react-i18next';
import LanguageDetector from 'i18next-browser-languagedetector';
import { recoverFromMissingChunk } from '../utils/lazyPage';

// English is bundled: it is the fallback for every missing key. The other
// languages are separate files, and only the one in use is loaded (#3175).
import en from './locales/en';

const LOCALE_LOADERS: Record<string, () => Promise<{ default: ResourceLanguage }>> = {
  cs: () => import('./locales/cs'),
  de: () => import('./locales/de'),
  es: () => import('./locales/es'),
  fr: () => import('./locales/fr'),
  ja: () => import('./locales/ja'),
  it: () => import('./locales/it'),
  nl: () => import('./locales/nl'),
  pl: () => import('./locales/pl'),
  ko: () => import('./locales/ko'),
  'pt-BR': () => import('./locales/pt-BR'),
  'zh-CN': () => import('./locales/zh-CN'),
  'zh-TW': () => import('./locales/zh-TW'),
  sv: () => import('./locales/sv'),
  tr: () => import('./locales/tr'),
  ru: () => import('./locales/ru'),
  uk: () => import('./locales/uk'),
  vi: () => import('./locales/vi'),
};

/** A language's file with the plural forms it lacks filled in from `_other`.
 *
 *  The locale files carry English's two forms, `_one` and `_other`, and the
 *  values are phrased to read right for any count. Czech, Polish, Russian and
 *  Ukrainian also have `few` and `many`, and i18next asks for those: without
 *  them it fell back to English, so "3 reprints" showed in Polish. */
export function withPluralForms(resources: ResourceLanguage, language: string): ResourceLanguage {
  let categories: string[];
  try {
    categories = new Intl.PluralRules(language).resolvedOptions().pluralCategories;
  } catch {
    return resources;
  }
  const missing = categories.filter((category) => category !== 'one' && category !== 'other');
  if (missing.length === 0) return resources;
  const fill = (node: Record<string, unknown>): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node)) {
      out[key] = value && typeof value === 'object' ? fill(value as Record<string, unknown>) : value;
    }
    for (const [key, value] of Object.entries(node)) {
      if (typeof value !== 'string' || !key.endsWith('_other')) continue;
      const base = key.slice(0, -'_other'.length);
      for (const category of missing) {
        if (!(`${base}_${category}` in out)) out[`${base}_${category}`] = value;
      }
    }
    return out;
  };
  return fill(resources as Record<string, unknown>) as ResourceLanguage;
}

/** Hands i18next a language's file when it needs that language. i18next
 *  loads it before switching, so the interface never shows a half-loaded
 *  language. */
export const localeBackend: BackendModule = {
  type: 'backend',
  init() {},
  read(language, _namespace, callback) {
    const load = LOCALE_LOADERS[language];
    if (!load) {
      callback(null, {});
      return;
    }
    load().then(
      (module) => callback(null, withPluralForms(module.default, language)),
      (error) => {
        // A tab from before an update asks for a file the update deleted.
        void recoverFromMissingChunk().then((reloading) => {
          if (!reloading) callback(error, null);
        });
      },
    );
  },
};

const SUPPORTED_LNGS = ['en', 'cs', 'de', 'es', 'fr', 'ja', 'it', 'ko', 'nl', 'pl', 'pt-BR', 'ru', 'sv', 'tr', 'uk', 'vi', 'zh-CN', 'zh-TW'];
const APPLIANCE_CONSUMED_KEY = 'bambuddy_appliance_locale_consumed';

/** Keep `<html lang>` on the language in use. Left at "en", a page shown in
 *  Spanish was announced as English and the browser offered to translate it,
 *  which crashes the UI (#3647). */
export function syncHtmlLang(language: string | undefined) {
  if (typeof document === 'undefined' || !language) return;
  document.documentElement.lang = language;
}
i18n.on('languageChanged', syncHtmlLang);

/** Settles once the language in use has loaded (or failed to). */
export const i18nReady = i18n
  .use(localeBackend)
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources: { en: { translation: en } },
    // Load every other language through localeBackend.
    partialBundledLanguages: true,
    fallbackLng: 'en',
    supportedLngs: SUPPORTED_LNGS,

    detection: {
      // Order of detection methods
      order: ['localStorage', 'navigator', 'htmlTag'],
      // Key to use in localStorage
      lookupLocalStorage: 'bambutrack_language',
      // Cache user language
      caches: ['localStorage'],
    },

    interpolation: {
      escapeValue: false, // React already escapes
    },

    react: {
      useSuspense: false,
    },
  });

/**
 * Bambuddy Appliance hook: on the first SPA load after the firstboot wizard
 * runs, /api/v1/system/appliance returns the locale the user picked. We
 * apply it once (gated by a localStorage flag) and stop. On non-appliance
 * installs the endpoint either 404s or returns nulls — silent no-op.
 *
 * This runs AFTER i18n.init so the LanguageDetector has already populated a
 * default; we override that default exactly once for fresh appliances. The
 * appliance is then "consumed" and the language picker is the only way to
 * change locale going forward (the wizard ran once; future intent comes from
 * the running UI).
 */
function applyApplianceLocale() {
  if (typeof window === 'undefined' || !window.localStorage) return;
  const storage = window.localStorage;
  if (typeof storage.getItem !== 'function' || typeof storage.setItem !== 'function') return;
  if (storage.getItem(APPLIANCE_CONSUMED_KEY)) return;

  fetch('/api/v1/system/appliance')
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (!data || typeof data.locale !== 'string') return;
      if (!SUPPORTED_LNGS.includes(data.locale)) return;
      i18n.changeLanguage(data.locale);
      storage.setItem(APPLIANCE_CONSUMED_KEY, '1');
    })
    .catch(() => {
      // Endpoint absent or unreachable — non-appliance install or dev environment.
      // Leave the detector's choice in place.
    });
}

applyApplianceLocale();

export default i18n;
