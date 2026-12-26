import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const root = path.resolve(process.cwd(), '..');

/**
 * The iOS splash screens are apple-touch-startup-image links with exact
 * device-class media queries; iOS shows a blank flash when no entry matches
 * the device. This pins: every referenced file exists, the 2024+ device
 * classes (402x874, 420x912, 440x956 points) are covered, and every size
 * exists in both orientations.
 */
describe('iOS splash screen references', () => {
  const html = fs.readFileSync(path.join(root, 'frontend/index.html'), 'utf8');
  const links = [...html.matchAll(/<link rel="apple-touch-startup-image" href="([^"]+)" media="([^"]+)" \/>/g)]
    .map(([, href, media]) => ({ href, media }));

  it('references only splash files that exist', () => {
    expect(links.length).toBeGreaterThan(0);
    for (const { href } of links) {
      const file = path.join(root, 'frontend/public', href.replace(/^\//, ''));
      expect(fs.existsSync(file), `${href} missing`).toBe(true);
    }
  });

  it('covers the newer iPhone point sizes in portrait and landscape', () => {
    const has = (w: string, h: string, orientation: string) =>
      links.some((l) => l.media.includes(`device-width: ${w}`) && l.media.includes(`device-height: ${h}`)
        && l.media.includes(`orientation: ${orientation}`));
    for (const [w, h] of [['402px', '874px'], ['420px', '912px'], ['440px', '956px']]) {
      expect(has(w, h, 'portrait'), `${w}x${h} portrait`).toBe(true);
      expect(has(h, w, 'landscape'), `${w}x${h} landscape`).toBe(true);
    }
  });

  it('pairs every portrait entry with a landscape entry of swapped dimensions', () => {
    const portrait = links.filter((l) => l.media.includes('orientation: portrait'));
    const landscape = links.filter((l) => l.media.includes('orientation: landscape'));
    expect(portrait.length).toBe(landscape.length);
    for (const p of portrait) {
      const w = /device-width: (\d+)px/.exec(p.media)![1];
      const h = /device-height: (\d+)px/.exec(p.media)![1];
      const match = landscape.some((l) =>
        l.media.includes(`device-width: ${h}px`) && l.media.includes(`device-height: ${w}px`)
        && /-webkit-device-pixel-ratio: (\d)/.exec(l.media)![1] === /-webkit-device-pixel-ratio: (\d)/.exec(p.media)![1]);
      expect(match, `${w}x${h} has a landscape twin`).toBe(true);
    }
  });
});

describe('iOS zoom prevention in shared form controls', () => {
  it('gives controls a literal 16px font size on phones', () => {
    const source = fs.readFileSync(path.join(root, 'frontend/src/components/ui/TextField.tsx'), 'utf8');
    // iOS Safari auto-zooms focused inputs below a computed 16px — the root
    // font-size (14.4px) makes rem-based sizes ineligible.
    expect(source).toContain('max-[768px]:text-[16px]');
  });

  it('no longer disables pinch zoom in the viewport meta', () => {
    const html = fs.readFileSync(path.join(root, 'frontend/index.html'), 'utf8');
    const viewport = /<meta name="viewport" content="([^"]*)"/.exec(html)![1];
    expect(viewport).not.toContain('user-scalable');
    expect(viewport).not.toContain('maximum-scale');
    expect(viewport).toContain('viewport-fit=cover');
  });
});
