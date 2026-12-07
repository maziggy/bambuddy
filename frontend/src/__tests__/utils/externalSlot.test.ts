import { describe, it, expect } from 'vitest';
import { externalSlotLink, externalSlotName, safeExternalLink } from '../../utils/externalSlot';

describe('safeExternalLink (#3874)', () => {
  it.each(['http://asr-1.local/app', 'https://10.0.0.5:8080/', 'HTTPS://Feeder.Example/x?y=1#z'])('keeps %s', (link) => {
    expect(safeExternalLink(link)).not.toBeNull();
  });

  it.each([
    'javascript:alert(1)',
    ' JavaScript:alert(1)',
    'data:text/html,<b>x</b>',
    'file:///etc/passwd',
    'ftp://feeder.local/',
    'feeder.local/app',
    '//feeder.local/app',
    'http://',
    'http:/feeder.local',
    'http:feeder.local',
    'http:\\\\feeder.local',
    'http://feeder.local/a b',
    'http://feeder.local:99999/',
    'http://feeder\u007f.local/',
    'http://feeder\u200b.local/',
    'http://feeder.local:0/',
    'http://[fe80::1%25eth0]/',
    'http://256.1.1.1/',
    'http://1.2.3/',
    'http://0x7f.0.0.1/',
    'http://a.1/',
    'http://ho%41st/',
    'http://host\\path',
    '',
    null,
    undefined,
  ])('drops %s', (link) => {
    expect(safeExternalLink(link)).toBeNull();
  });
});

describe('externalSlotName / externalSlotLink', () => {
  const settings = { 255: { name: '  Feeder ', link: 'javascript:alert(1)' }, 254: { name: '   ', link: 'http://x.local/' } };

  it('falls back (undefined) for a missing or blank name', () => {
    expect(externalSlotName(undefined, 255)).toBeUndefined();
    expect(externalSlotName(settings, 253)).toBeUndefined();
    expect(externalSlotName(settings, 254)).toBeUndefined();
    expect(externalSlotName(settings, 255)).toBe('Feeder');
  });

  it('only hands out safe links', () => {
    expect(externalSlotLink(settings, 255)).toBeNull();
    expect(externalSlotLink(settings, 254)).toBe('http://x.local/');
  });
});
