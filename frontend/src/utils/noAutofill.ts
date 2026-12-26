/**
 * Props for a settings field that is not a Bambuddy login: an API token, a
 * service password, a URL or user name beside one (#3991).
 *
 * Password managers took such a field for a login and filled in the Bambuddy
 * user name and password; the settings save themselves, so opening the page
 * overwrote the token. `autocomplete="off"` alone does not stop them, so
 * each manager's own ignore marker is set too: 1Password, Bitwarden,
 * LastPass and Dashlane. For a password box use `NO_AUTOFILL_SECRET`.
 */
export const NO_AUTOFILL = {
  autoComplete: 'off',
  'data-1p-ignore': 'true',
  'data-bwignore': 'true',
  'data-lpignore': 'true',
  'data-form-type': 'other',
} as const;

/** `NO_AUTOFILL` for a password box: Chrome ignores `autocomplete="off"` on
 *  one and fills the saved login, but leaves a "new-password" box empty. */
export const NO_AUTOFILL_SECRET = { ...NO_AUTOFILL, autoComplete: 'new-password' } as const;
