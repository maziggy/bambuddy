import type { WLEDSpoolSearchConfig } from '../api/client';

export function emptyWledSpoolSearchConfig(): WLEDSpoolSearchConfig {
  return {
    enabled: false,
    brightness: 100,
    color: '#00E676',
    spool_color: false,
  };
}
