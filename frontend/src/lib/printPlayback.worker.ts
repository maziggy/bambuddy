import { preparePrintPlayback, type PrintPlayback } from './printPlayback';
import { MIB, type PrintPlaybackLimit } from './printPlaybackLimits';

export type PlaybackResult = { path: PrintPlayback } | { error: string };
export type PlaybackRequest = {
  url: string;
  token: string | null;
  limit: PrintPlaybackLimit;
};

self.onmessage = ({ data }: MessageEvent<PlaybackRequest>) => {
  const { url, token, limit } = data;
  const maxBytes = limit.mib ? limit.mib * MIB : Infinity;
  async function load() {
    const response = await fetch(url, { headers: token ? { Authorization: `Bearer ${token}` } : undefined });
    if (!response.ok || !response.body) throw new Error(`http-${response.status}`);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let gcode = '';
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxBytes) {
        await reader.cancel();
        throw new Error('file-limit');
      }
      gcode += decoder.decode(value, { stream: true });
    }
    const path = preparePrintPlayback(gcode + decoder.decode(), limit.moves);
    const { moves, seconds, motion, dwells, extrusionEnd, layers, model } = path;
    (self as unknown as Worker).postMessage(
      { path } satisfies PlaybackResult,
      [moves.buffer, seconds.buffer, motion.buffer, dwells.buffer, extrusionEnd.buffer, layers.buffer, model.position.buffer,
        model.hwa.buffer, model.segIndex.buffer, model.layerSegPrefix.buffer, model.travelPos.buffer, model.travelPrefix.buffer],
    );
  }
  void load().catch((error: Error) => self.postMessage({ error: error.message } satisfies PlaybackResult));
};
