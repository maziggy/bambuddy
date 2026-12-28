import type { OverlayTemperatures } from '../api/client';

export const overlayFields = ['progress', 'layers', 'eta', 'filename', 'status', 'printer', 'model', 'temperatures'] as const;
export type OverlayField = typeof overlayFields[number];
export type OverlaySize = 'small' | 'medium' | 'large';
export interface OverlayConfig {
  size: OverlaySize;
  fps: number;
  showCamera: boolean;
  fields: OverlayField[];
}
const defaultFields: OverlayField[] = ['progress', 'layers', 'eta', 'filename', 'status'];

export function parseOverlayConfig(params: URLSearchParams): OverlayConfig {
  const show = params.get('show')?.split(',') ?? defaultFields;
  const fps = Number.parseInt(params.get('fps') || '15', 10);
  const size = params.get('size');
  return {
    size: size === 'small' || size === 'large' ? size : 'medium',
    fps: Math.min(30, Math.max(1, Number.isNaN(fps) ? 15 : fps)),
    showCamera: !['false', '0'].includes(params.get('camera') ?? ''),
    fields: overlayFields.filter(field => show.includes(field)),
  };
}

export function buildOverlayUrl(origin: string, printerId: number, config: OverlayConfig, token = ''): string {
  const url = new URL(`/overlay/${printerId}`, origin);
  const fields = overlayFields.filter(field => config.fields.includes(field));
  if (fields.join(',') !== defaultFields.join(',')) url.searchParams.set('show', fields.join(','));
  if (config.size !== 'medium') url.searchParams.set('size', config.size);
  if (config.fps !== 15) url.searchParams.set('fps', String(config.fps));
  if (!config.showCamera) url.searchParams.set('camera', 'false');
  // The camera token rides in the URL fragment (#token=…). Fragments are
  // never sent to servers, which keeps the bblt_ credential out of server,
  // reverse-proxy and CDN access logs for the overlay page load. The overlay
  // page reads it client-side via readOverlayToken.
  if (token.startsWith('bblt_')) url.hash = `token=${encodeURIComponent(token)}`;
  return url.toString();
}

/**
 * Read a shared overlay/camera token from the current URL: the #token=…
 * fragment first (never transmitted to a server), then the legacy ?token=
 * query form. Used by the overlay page and the media-src rewriter so both
 * delivery forms keep working during the transition.
 */
export function readOverlayToken(queryToken: string | null): string | null {
  const hashToken = new URLSearchParams(window.location.hash.replace(/^#/, '')).get('token');
  return hashToken ?? queryToken;
}

/** Session status may contain extra MQTT values; render only valid sensor readings. */
export function overlayReadings(temperatures: OverlayTemperatures | null | undefined, chamberSensor: boolean) {
  return (['bed', 'nozzle', 'nozzle_2', 'chamber'] as const).flatMap(sensor => {
    if (sensor === 'chamber' && !chamberSensor) return [];
    const actual = temperatures?.[sensor];
    if (actual == null || !Number.isFinite(actual)) return [];
    const target = temperatures?.[`${sensor}_target`];
    const heating = (temperatures as Record<string, unknown> | null)?.[`${sensor}_heating`];
    return [{ sensor, actual: Math.round(actual), target: target != null && Number.isFinite(target) && target > actual + 1 && heating !== false ? Math.round(target) : null }];
  });
}
