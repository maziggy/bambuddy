import { MAX_GCODE_BYTES, preparePrintPlayback, type PrintPlayback } from './printPlayback';

export type PlaybackResult = { path: PrintPlayback } | { error: string };

self.onmessage = ({ data }: MessageEvent<{ url: string; token: string | null }>) => {
  const { url, token } = data;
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
      if (size > MAX_GCODE_BYTES) {
        await reader.cancel();
        throw new Error('file-limit');
      }
      gcode += decoder.decode(value, { stream: true });
    }
    const path = preparePrintPlayback(gcode + decoder.decode());
    const { moves, seconds, motion, dwells, extrusionEnd, layers, model } = path;
    (self as unknown as Worker).postMessage(
      { path } satisfies PlaybackResult,
      [moves.buffer, seconds.buffer, motion.buffer, dwells.buffer, extrusionEnd.buffer, layers.buffer, model.position.buffer,
        model.hwa.buffer, model.segIndex.buffer, model.layerSegPrefix.buffer, model.travelPos.buffer, model.travelPrefix.buffer],
    );
  }
  void load().catch((error: Error) => self.postMessage({ error: error.message } satisfies PlaybackResult));
};
