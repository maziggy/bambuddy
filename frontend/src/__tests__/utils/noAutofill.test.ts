/**
 * Password managers must not fill settings fields (#3991).
 *
 * Bitwarden took the Obico token box for a login and filled in the Bambuddy
 * user name and password on page load; the settings save themselves, so
 * the token was overwritten each time the page opened. Every password box
 * now says what it is: a login field (an `autoComplete` a password manager
 * should fill) or a secret that is not a login (`{...NO_AUTOFILL_SECRET}`).
 */
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { describe, expect, it } from 'vitest';
import { NO_AUTOFILL, NO_AUTOFILL_SECRET } from '../../utils/noAutofill';

const SRC = join(__dirname, '..', '..');
// `loginAutoComplete` is LoginPage's PasswordField prop (#4003), typed to the
// two login values, so TypeScript holds every caller to them.
const LOGIN_AUTOCOMPLETE = /autoComplete="(current-password|new-password|one-time-code)"|autoComplete=\{loginAutoComplete\}/;
const PASSWORD_TYPE = /type=("password"|\{[^}]*'password'\})/;

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === '__tests__' ? [] : sourceFiles(path);
    return path.endsWith('.tsx') ? [path] : [];
  });
}

function passwordInputs(text: string): string[] {
  const found: string[] = [];
  for (let start = text.indexOf('<input'); start !== -1; start = text.indexOf('<input', start + 1)) {
    const element = text.slice(start, text.indexOf('/>', start) + 2);
    if (PASSWORD_TYPE.test(element)) found.push(element);
  }
  return found;
}

describe('password boxes and password managers', () => {
  it('every password box is either a login field or ignored by password managers', () => {
    const undeclared: string[] = [];
    let checked = 0;
    for (const file of sourceFiles(SRC)) {
      for (const element of passwordInputs(readFileSync(file, 'utf8'))) {
        checked += 1;
        if (element.includes('{...NO_AUTOFILL_SECRET}') || LOGIN_AUTOCOMPLETE.test(element)) continue;
        undeclared.push(`${relative(SRC, file)}: ${element.replace(/\s+/g, ' ').slice(0, 90)}`);
      }
    }
    expect(checked).toBeGreaterThan(20);
    expect(undeclared).toEqual([]);
  });

  it('a settings secret is not filled in on page load', () => {
    const marker = (name: string) => new RegExp(`\\{\\.\\.\\.${name}\\}`);
    const obico = readFileSync(join(SRC, 'components', 'ObicoSettings.tsx'), 'utf8');
    // The ML URL and the token of the report.
    const fields = ['value={mlUrl}', 'value={mlToken}'].map((value) => {
      const at = obico.indexOf(value);
      return obico.slice(obico.lastIndexOf('<input', at), at);
    });
    expect(marker('NO_AUTOFILL').test(fields[0])).toBe(true);
    expect(marker('NO_AUTOFILL_SECRET').test(fields[1])).toBe(true);
    expect(NO_AUTOFILL).toMatchObject({
      autoComplete: 'off',
      'data-1p-ignore': 'true',
      'data-bwignore': 'true',
      'data-lpignore': 'true',
      'data-form-type': 'other',
    });
    // Chrome fills a saved login into a password box unless it is a new one.
    expect(NO_AUTOFILL_SECRET).toEqual({ ...NO_AUTOFILL, autoComplete: 'new-password' });
  });
});
