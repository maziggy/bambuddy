import { useTranslation } from 'react-i18next';

export function usePrintPlaybackText() {
  const { t } = useTranslation();
  return {
    unavailable: t('printPlayback.unavailable'),
    fileLimit: (mib: number) => t('printPlayback.fileLimit', { mib }),
    moveLimit: (moves: number) => t('printPlayback.moveLimit', { moves }),
    webgl: t('printPlayback.webgl'),
    finished: t('printPlayback.finished'),
    ended: t('printPlayback.ended'),
    unsynced: t('printPlayback.unsynced'),
    waitingLayer: t('printPlayback.waitingLayer'),
    paused: t('printPlayback.paused'),
    waiting: t('printPlayback.waiting'),
    layer: (layer: number, total: number) => t('printPlayback.layer', { layer, total }),
    estimated: t('printPlayback.estimated'),
    layerDetail: {
      label: t('printPlayback.layerDetail.label'),
      layers: t('printPlayback.layerDetail.layers'),
      smooth: t('printPlayback.layerDetail.smooth'),
      auto: t('printPlayback.layerDetail.auto'),
    },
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
