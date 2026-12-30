/** Printer fault texts in the page's language (#4176). */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, it, expect, vi } from 'vitest';
import { HMS_TEXT_LANGUAGES, loadHmsTexts, translateHmsText } from '../../utils/hmsTexts';

type Tables = Record<string, string>;

const catalog = JSON.parse(
  readFileSync(resolve(__dirname, '../../../../backend/app/data/hms_catalog.json'), 'utf8'),
) as { hms: Tables; error: Tables; hms_by_model: Record<string, Tables>; error_by_model: Record<string, Tables> };

/** Every text the API can send for a fault. */
const SENTENCES = [
  ...new Set(
    [
      catalog.hms,
      catalog.error,
      ...Object.values(catalog.hms_by_model),
      ...Object.values(catalog.error_by_model),
    ].flatMap((table) => Object.values(table).filter(Boolean)),
  ),
];

const placeholders = (text: string) => [...new Set(text.match(/\{\w+\}/g) ?? [])].sort();

describe('translateHmsText', () => {
  const texts = {
    'The task was canceled.': 'Der Auftrag wurde abgebrochen.',
    'AMS {unit} slot {n1} is stuck.': 'Steckplatz {n1} in AMS {unit} klemmt.',
    'AMS {unit} slot {n1} feeds hotend {n2}, not hotend {n1}.': 'AMS {unit}: {n1} statt {n2}, {n1}.',
    'AMS C slot 4 is stuck.': 'Nur dieser eine.',
    'Slot {n1} is above 45.5 °C or 60 °C.': 'Slot {n1}: über 45,5 °C oder 60 °C.',
  };

  it('translates a plain sentence and keeps one it does not know in English', () => {
    expect(translateHmsText(texts, 'The task was canceled.')).toBe('Der Auftrag wurde abgebrochen.');
    expect(translateHmsText(texts, 'AMS A is on fire.')).toBe('AMS A is on fire.');
    expect(translateHmsText(texts, 'constructor')).toBe('constructor');
    expect(translateHmsText(null, 'The task was canceled.')).toBe('The task was canceled.');
  });

  it('fills in the AMS unit and the numbers, each where the translation has it', () => {
    expect(translateHmsText(texts, 'AMS B slot 3 is stuck.')).toBe('Steckplatz 3 in AMS B klemmt.');
    expect(translateHmsText(texts, 'AMS H slot 4 feeds hotend 1, not hotend 4.')).toBe('AMS H: 4 statt 1, 4.');
  });

  it('prefers the entry of the exact sentence', () => {
    expect(translateHmsText(texts, 'AMS C slot 4 is stuck.')).toBe('Nur dieser eine.');
  });

  it('leaves two different AMS units in the sentence', () => {
    const feeds = { 'AMS A feeds AMS B slot {n1}.': 'AMS A versorgt AMS B, Fach {n1}.' };
    expect(translateHmsText(feeds, 'AMS A feeds AMS B slot 2.')).toBe('AMS A versorgt AMS B, Fach 2.');
    expect(translateHmsText(feeds, 'AMS C feeds AMS D slot 2.')).toBe('AMS C feeds AMS D slot 2.');
  });

  it('leaves temperatures and decimals in the sentence', () => {
    expect(translateHmsText(texts, 'Slot 2 is above 45.5 °C or 60 °C.')).toBe('Slot 2: über 45,5 °C oder 60 °C.');
  });
});

describe('a language file that fails to load', () => {
  afterEach(() => {
    vi.doUnmock('../../data/hms/de.json');
    vi.doUnmock('../../utils/lazyPage');
    vi.resetModules();
  });

  it('keeps the page in English and recovers as for a missing page', async () => {
    const recoverFromMissingChunk = vi.fn().mockResolvedValue(false);
    vi.resetModules();
    vi.doMock('../../utils/lazyPage', () => ({ recoverFromMissingChunk }));
    vi.doMock('../../data/hms/de.json', () => {
      throw new Error('Failed to fetch dynamically imported module');
    });
    const fresh = await import('../../utils/hmsTexts');

    expect(await fresh.loadHmsTexts('de')).toBeNull();
    expect(recoverFromMissingChunk).toHaveBeenCalledTimes(1);
  });
});

describe('the generated files', () => {
  it('has none for English and for a language Bambu Studio lacks', async () => {
    expect(await loadHmsTexts('en')).toBeNull();
    expect(await loadHmsTexts('uk')).toBeNull();
  });

  it.each(HMS_TEXT_LANGUAGES)('%s: every entry is used, and no placeholder is left over', async (language) => {
    const texts = (await loadHmsTexts(language))!;
    for (const [key, text] of Object.entries(texts)) {
      expect(placeholders(text), key).toEqual(placeholders(key));
    }

    const translated = SENTENCES.map((sentence) => [sentence, translateHmsText(texts, sentence)]);
    const leftOver = translated.filter(([sentence, text]) => !sentence.includes('{') && text.includes('{'));
    expect(leftOver).toEqual([]);
    // One entry can serve many sentences, so there are at least as many of these as entries.
    const count = translated.filter(([sentence, text]) => text !== sentence).length;
    expect(count).toBeGreaterThanOrEqual(Object.keys(texts).length);
  });

  it('has every fault in German, with the corrections before the text of Bambu Studio', async () => {
    const texts = (await loadHmsTexts('de'))!;
    expect(SENTENCES.filter((sentence) => translateHmsText(texts, sentence) === sentence)).toEqual([]);

    const corrections = JSON.parse(
      readFileSync(resolve(__dirname, '../../data/hms/corrections/de.json'), 'utf8'),
    ) as Tables;
    for (const [key, text] of Object.entries(corrections)) expect(texts[key], key).toBe(text);
  });
});
