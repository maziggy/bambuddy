/** Query parameters a shared link arrives in (#3517): ``url`` from a deep link
 *  or a share target, ``text`` and ``title`` from a share sheet that sends the
 *  link inside a sentence ("Check out this model ... https://..."). */
export const SHARED_LINK_PARAMS = ['url', 'text', 'title'] as const;

const LINK = /https?:\/\/[^\s<>"']+/i;

/** The first http(s) link in what was shared, or null when there is none.
 *  Punctuation a sentence puts after a link is not part of it. */
export function sharedLinkFrom(params: URLSearchParams): string | null {
  for (const name of SHARED_LINK_PARAMS) {
    const match = params.get(name)?.match(LINK);
    if (match) return match[0].replace(/[).,;:!?\]]+$/, '');
  }
  return null;
}
