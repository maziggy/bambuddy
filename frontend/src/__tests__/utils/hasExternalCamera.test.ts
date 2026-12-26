/**
 * One rule for "the live view is an external camera" (#3870): enabled and a URL.
 */
import { describe, it, expect } from 'vitest';
import { hasExternalCamera } from '../../utils/camera';

describe('hasExternalCamera', () => {
  it.each([
    [{ external_camera_enabled: true, external_camera_url: 'rtsp://cam/live' }, true],
    [{ external_camera_enabled: true, external_camera_url: '' }, false],
    [{ external_camera_enabled: true, external_camera_url: null }, false],
    [{ external_camera_enabled: false, external_camera_url: 'rtsp://cam/live' }, false],
    [{}, false],
    [undefined, false],
    [null, false],
  ])('%j -> %s', (printer, expected) => {
    expect(hasExternalCamera(printer)).toBe(expected);
  });
});
