import { useTranslation } from 'react-i18next';

export function usePrintPlaybackText() {
  const { t } = useTranslation();
  return {
    unavailable: t('printPlayback.unavailable'),
    large: t('printPlayback.large'),
    webgl: t('printPlayback.webgl'),
    finished: t('printPlayback.finished'),
    ended: t('printPlayback.ended'),
    unsynced: t('printPlayback.unsynced'),
    waitingLayer: t('printPlayback.waitingLayer'),
    paused: t('printPlayback.paused'),
    waiting: t('printPlayback.waiting'),
    layer: (layer: number, total: number) => t('printPlayback.layer', { layer, total }),
    estimated: t('printPlayback.estimated'),
    play: t('printPlayback.play'),
    position: t('printPlayback.position'),
    speed: t('printPlayback.speed'),
    resetView: t('printPlayback.resetView'),
    title: t('printPlayback.live'),
    loading: t('gcodeViewer.loading'),
    pause: t('printers.pause'),
    minimize: t('embeddedCameraViewer.minimize'),
    expand: t('common.expand'),
  };
}
