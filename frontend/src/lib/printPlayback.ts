import { parseGcodeToolpath, RECORD_STRIDE, ToolpathType, type ToolpathLayer } from './gcodeToolpath';
import { buildSegmentData, type ToolpathRenderData } from './vendor/toolpathRenderer.js';
import { applyMotionTiming } from './printMotionTiming';
import { DEFAULT_PLAYBACK_LIMIT } from './printPlaybackLimits';

export interface PrintPlayback {
  moves: Float32Array;
  seconds: Float64Array;
  motion: Uint32Array;
  dwells: Float32Array;
  extrusionEnd: Uint32Array;
  model: ToolpathRenderData & { bbox: NonNullable<ToolpathRenderData['bbox']> };
  layers: Uint32Array;
  progress: { percent: number; move: number }[];
}

export function preparePrintPlayback(gcode: string, maxMoves = DEFAULT_PLAYBACK_LIMIT.moves): PrintPlayback {
  const markers: number[] = [];
  const progress: PrintPlayback['progress'] = [];
  const feeds: number[] = [];
  const accelerations: number[] = [];
  const pauses = new Map<number, number>();
  const parsed = parseGcodeToolpath(gcode, {
    maxMoves: maxMoves || Infinity,
    onLayer: (layer, move) => {
      // Only a contiguous sequence of slicer-issued M73 L markers can sync live.
      if (layer === 1 && markers.length === 0) progress.length = 0;
      if (layer > 0 && layer === markers.length + 1) markers.push(move);
    },
    onMove: (_millimeters, feed, acceleration) => {
      feeds.push(feed / 60);
      accelerations.push(acceleration);
    },
    onProgress: (percent, move) => {
      if (Number.isInteger(percent) && percent > (progress.at(-1)?.percent ?? -1)) progress.push({ percent, move });
    },
    onDwell: (seconds, move) => pauses.set(move, (pauses.get(move) ?? 0) + seconds),
  });
  if (!parsed.bounds) throw new Error('empty');

  const count = parsed.segmentCount + parsed.travelCount;
  const skip = markers[0] ?? 0;
  const moves = new Float32Array((count - skip) * 6);
  const seconds = new Float64Array(count - skip + 1);
  const extrusions = new Float32Array(parsed.segmentCount * RECORD_STRIDE);
  const extrusionEnd = new Uint32Array(count - skip + 1);
  const geometryLayers: ToolpathLayer[] = [];
  let source = 0;
  let extrusion = 0;
  for (const { paths, widths, z } of parsed.layers) {
    const first = extrusion;
    const layerWidths: number[] = [];
    for (let i = 0; i < paths.length; i += RECORD_STRIDE, source += 1) {
      if (source < skip) continue;
      const move = source - skip;
      const offset = move * 6;
      moves[offset] = paths[i];
      moves[offset + 1] = paths[i + 1];
      moves[offset + 2] = paths[i + 2];
      moves[offset + 3] = paths[i + 4];
      moves[offset + 4] = paths[i + 5];
      moves[offset + 5] = paths[i + 6];
      if (paths[i + 3] !== ToolpathType.travel) {
        extrusions.set(paths.subarray(i, i + RECORD_STRIDE), extrusion * RECORD_STRIDE);
        layerWidths.push(widths[i / RECORD_STRIDE]);
        extrusion += 1;
      }
      extrusionEnd[move + 1] = extrusion;
    }
    if (extrusion > first) geometryLayers.push({ z, paths: extrusions.subarray(first * RECORD_STRIDE, extrusion * RECORD_STRIDE), widths: layerWidths });
  }
  const { position, hwa, segIndex, nV, nSeg, layerSegPrefix, travelPos, travelPrefix, layerCount, bbox, hasNaN } =
    buildSegmentData(geometryLayers, parsed.defaultWidth);
  if (!bbox || hasNaN) throw new Error('empty');

  const dwells = new Float32Array(count - skip);
  const stops = new Set<number>();
  for (const [source, duration] of pauses) {
    if (source < skip || source >= count) continue;
    const move = source - skip;
    dwells[move] = duration;
    stops.add(move);
  }
  const motion = applyMotionTiming(moves, Float32Array.from(feeds.slice(skip)), Float32Array.from(accelerations.slice(skip)), seconds, stops);
  let totalDwell = 0;
  for (let move = 0; move < dwells.length; move += 1) {
    totalDwell += dwells[move];
    seconds[move + 1] += totalDwell;
  }
  markers.push(count);
  return {
    moves, seconds, motion, dwells, extrusionEnd,
    model: { position, hwa, segIndex, nV, nSeg, layerSegPrefix, travelPos, travelPrefix, layerCount, bbox },
    layers: Uint32Array.from(markers, (move) => move - skip),
    progress: progress.map(({ percent, move }) => ({ percent, move: Math.max(0, move - skip) })),
  };
}

export function moveAtTime(seconds: Float64Array, position: number): number {
  let low = 0;
  let high = seconds.length - 1;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (seconds[mid] <= position) low = mid;
    else high = mid - 1;
  }
  return low;
}

export function liveLayerBounds(path: Pick<PrintPlayback, 'seconds' | 'layers'>, layer: number, total: number) {
  if (total < 1 || total !== path.layers.length - 1 || layer < 1 || layer > total) return null;
  return [path.seconds[path.layers[layer - 1]], path.seconds[path.layers[layer]]] as const;
}
