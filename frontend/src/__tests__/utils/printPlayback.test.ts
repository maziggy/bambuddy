import { describe, expect, it, vi } from 'vitest';
import * as THREE from 'three';
import { liveLayerBounds, moveAtTime, preparePrintPlayback } from '../../lib/printPlayback';
import { getPrintPlaybackLimit, savePrintPlaybackLimit } from '../../lib/printPlaybackLimits';
import { makeToolpath, TYPE_COLOR } from '../../lib/vendor/toolpathRenderer.js';
import { ToolpathType } from '../../lib/gcodeToolpath';

const sliced = `M83
G1 X-3 Y0 Z0.2
G1 X-2 E1
; CHANGE_LAYER
M73 L1
G1 X0
; FEATURE: Outer wall
G1 X6 E1 F360
G1 Y2 F120
G1 X0 E1 ; F999
; CHANGE_LAYER
M73 L2
G1 Z0.4
G1 X6 E1 F360
`;

describe('print playback', () => {
  it('uses custom limits independently and falls back to the old profile for invalid settings', () => {
    expect(getPrintPlaybackLimit()).toEqual({ mib: 24, moves: 1_000_000 });
    savePrintPlaybackLimit({ mib: 0, moves: 4_123_456 });
    expect(localStorage.setItem).toHaveBeenCalledWith('print-playback-limit-mib', '0');
    expect(localStorage.setItem).toHaveBeenCalledWith('print-playback-limit-moves', '4123456');
    vi.mocked(localStorage.getItem).mockReturnValueOnce('extended').mockReturnValueOnce('0').mockReturnValueOnce('-1');
    expect(getPrintPlaybackLimit()).toEqual({ mib: 0, moves: 2_000_000 });
  });

  it('rejects a toolpath only when it exceeds the supplied move limit', () => {
    const gcode = 'M83\nG1 X0 Y0 Z0.2\nG1 X1 E1\nG1 X2 E1';
    const moveCount = preparePrintPlayback(gcode).moves.length / 6;
    expect(() => preparePrintPlayback(gcode, moveCount - 1)).toThrow('move-limit');
    expect(preparePrintPlayback(gcode, moveCount).moves.length).toBe(moveCount * 6);
    expect(preparePrintPlayback(gcode, 0).moves.length).toBe(moveCount * 6);
  });

  it('draws a suffix from the original instance buffer and resets the offset for static layer views', () => {
    const path = preparePrintPlayback(sliced);
    const toolpath = makeToolpath(THREE, path.model);
    const geometry: THREE.InstancedBufferGeometry = toolpath.mesh.geometry;
    const original = geometry.getAttribute('seg_id_a_u') as THREE.InterleavedBufferAttribute;
    toolpath.setSegmentRange(1, 3);
    const suffix = geometry.getAttribute('seg_id_a_u') as THREE.InterleavedBufferAttribute;
    expect(suffix.data).toBe(original.data);
    expect(suffix.getX(0)).toBe(original.getX(1));
    expect(geometry.instanceCount).toBe(2);
    toolpath.setVisibleLayers(1);
    const staticView = geometry.getAttribute('seg_id_a_u') as THREE.InterleavedBufferAttribute;
    expect(staticView.offset).toBe(0);
    expect(geometry.instanceCount).toBe(2);
    toolpath.dispose();
  });
  it('uses M73 layer offsets, omits the startup purge and keeps travels out of the model', () => {
    const path = preparePrintPlayback(sliced);
    expect(Array.from(path.layers)).toEqual([0, 4, 6]);
    expect(Array.from(path.extrusionEnd)).toEqual([0, 0, 1, 1, 2, 2, 3]);
    expect(path.model.nSeg).toBe(3);
    expect(path.model.bbox.min[0]).toBe(0);
    expect(path.model.hwa[3]).toBe(TYPE_COLOR[ToolpathType.wall].reduce((packed, value) => (packed << 8) | Math.round(value * 255), 0));
    expect(path.moves[0]).toBe(-2);
    expect(path.seconds[2] - path.seconds[1]).toBeCloseTo(1);
    expect(path.seconds[3] - path.seconds[2]).toBeCloseTo(1);
    expect(path.seconds[4] - path.seconds[3]).toBeCloseTo(3);
    expect(liveLayerBounds(path, 1, 2)).toEqual([0, path.seconds[4]]);
    expect(liveLayerBounds(path, 2, 2)).toEqual([path.seconds[4], path.seconds[6]]);
    expect(moveAtTime(path.seconds, path.seconds[4])).toBe(4);
    expect(moveAtTime(path.seconds, path.seconds[4] - 0.001)).toBe(3);
    expect(moveAtTime(path.seconds, path.seconds[6])).toBe(6);
  });

  it('permits replay while refusing live sync when layer markers are missing or disagree', () => {
    const path = preparePrintPlayback(sliced.replaceAll(/^M73 L\d+$/gm, ''));
    expect(path.model.nSeg).toBeGreaterThan(0);
    expect(liveLayerBounds(path, 1, 2)).toBeNull();
    expect(liveLayerBounds(preparePrintPlayback(sliced), 1, 3)).toBeNull();
    expect(liveLayerBounds(preparePrintPlayback(sliced), 0, 2)).toBeNull();
    expect(() => preparePrintPlayback('M83\nG1 X1 Y2')).toThrow('empty');
  });

  it('keeps sliced progress aligned to mapped moves and waits before starting the next move', () => {
    const path = preparePrintPlayback(`M73 P99 R0\n${sliced.replace('G1 Y2 F120', 'M73 P4 R10\nG4 P2000\nG1 Y2 F120')}`);
    expect(path.progress).toEqual([{ percent: 4, move: 2 }]);
    expect(path.dwells[2]).toBe(2);
    expect(path.seconds[3] - path.seconds[2]).toBeCloseTo(3);
  });
});
