import { useEffect, useState } from 'react';

/**
 * FilamentSlotCircle renders a small color circle with the 1-based slot
 * number centered inside, matching the style used on AMS cards in PrintersPage.
 *
 * Drawn as an SVG so the ring and fill are exact at any size, and the number
 * is centred on its ink, not its text box: a digit sits on the baseline with
 * empty space above and below it, and a "1" carries more ink on one side, so
 * centring the line box leaves it visibly off centre at this size.
 *
 * Props:
 *   trayColor  - 6- or 8-char hex color string WITHOUT leading '#' (e.g.
 *                "FF0000", or "00000000" for a clear spool). An alpha byte is
 *                drawn as the disc's fill-opacity. Pass undefined / empty
 *                string when the slot is empty.
 *   trayType   - Filament material string (e.g. "PLA").  Used to decide the
 *                fallback background when there is no color but a type is known.
 *   isEmpty    - Whether the slot contains no filament.
 *   emptyKind  - Optional refinement of the empty state used to render the
 *                slot border (#1322 follow-up): "physical" for firmware-
 *                confirmed no spool (state 9/10), "reset" for slots where
 *                the user cleared the assignment but the firmware hasn't
 *                positively confirmed emptiness. Ignored when isEmpty is false.
 *   pendingColor - Colour of a spool assigned in Bambuddy to a slot the
 *                printer reports loaded but blank (#3434). Drawn with an amber
 *                dashed border: assigned, not configured on the printer yet.
 *   slotNumber - 1-based slot number to display inside the circle. Accepts
 *                a string for non-numeric labels (e.g. "L" / "R" for the
 *                dual-nozzle external trays, where carrying a separate
 *                Ext-L/Ext-R caption underneath made the row taller).
 *   size       - "sm" (default, the printer card's slot tiles) or "md" (a
 *                list row next to body text, e.g. the drying popover).
 *   className  - Layout classes for the wrapper; defaults to the card tile's
 *                centred placement.
 */

interface FilamentSlotCircleProps {
  trayColor?: string | null;
  trayType?: string | null;
  isEmpty: boolean;
  emptyKind?: 'physical' | 'reset' | null;
  pendingColor?: string | null;
  slotNumber: number | string;
  size?: 'sm' | 'md';
  className?: string;
}

/** WCAG relative luminance of a 6-char hex colour (0 black .. 1 white). */
function relativeLuminance(hex: string): number {
  const channel = (offset: number) => {
    const c = parseInt(hex.slice(offset, offset + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4);
}

/** Black or white, whichever has the higher WCAG contrast ratio on `hex`. */
function numberColorOn(hex: string): '#000' | '#fff' {
  const l = relativeLuminance(hex);
  return (l + 0.05) / 0.05 > 1.05 / (l + 0.05) ? '#000' : '#fff';
}

// Fills this dark disappear into the dark card (#1a1a1a) behind a faint border,
// so they get a brighter one; luminance of about #404040.
const DARK_FILL_LUMINANCE = 0.05;

// Outer diameter for each size. The card's tiles keep their size; a list row
// sits next to ~13px text and needs a larger number to be legible, so it
// follows the card scale (16px at S/M up to 22.4px at XL).
const DIAMETER: Record<'sm' | 'md', string> = {
  sm: 'w-3.5 h-3.5',
  md: 'w-[var(--pc-i4,1rem)] h-[var(--pc-i4,1rem)]',
};
// The smallest each box gets, in CSS px (0.875rem at the 14.4px root; --pc-i4
// at card size S/M). The ring's stroke is in CSS px whatever the box size
// (non-scaling), and its radius leaves room for it at this size, so the ring
// never pokes out of the box; on a larger box it sits a fraction of a pixel in.
const MIN_DIAMETER_PX: Record<'sm' | 'md', number> = { sm: 12.6, md: 16 };

// Everything below is in viewBox units: the circle spans 0..VB.
const VB = 20;
const FONT = "700 100px Inter, system-ui, sans-serif";

interface Ink { left: number; right: number; ascent: number; descent: number }
// Inter Bold digits without a canvas (tests, or before the font has loaded):
// cap-height ink from the baseline up, symmetric side bearings.
const FALLBACK_INK: Ink = { left: 0.04, right: 0.58, ascent: 0.727, descent: 0 };
const inkCache = new Map<string, Ink>();
let canvasCtx: CanvasRenderingContext2D | null | undefined;

/** Ink box of `label` in em, measured once per label with the app's font. */
function inkOf(label: string): Ink {
  const cached = inkCache.get(label);
  if (cached) return cached;
  if (typeof document === 'undefined' || !document.fonts?.check?.('700 10px Inter')) return FALLBACK_INK;
  if (canvasCtx === undefined) {
    try {
      canvasCtx = document.createElement('canvas').getContext('2d');
    } catch {
      canvasCtx = null;
    }
  }
  if (!canvasCtx) return FALLBACK_INK;
  canvasCtx.font = FONT;
  canvasCtx.textAlign = 'left';
  canvasCtx.textBaseline = 'alphabetic';
  const m = canvasCtx.measureText(label);
  if (!m.actualBoundingBoxAscent) return FALLBACK_INK;
  const ink = {
    left: -m.actualBoundingBoxLeft / 100,
    right: m.actualBoundingBoxRight / 100,
    ascent: m.actualBoundingBoxAscent / 100,
    descent: m.actualBoundingBoxDescent / 100,
  };
  inkCache.set(label, ink);
  return ink;
}

/** Re-render once the web font is in, so the ink is measured on Inter, not a fallback. */
function useFontsReady(): void {
  const [, setReady] = useState(false);
  useEffect(() => {
    let live = true;
    document.fonts?.ready?.then(() => live && setReady(true)).catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);
}

/**
 * `count` arcs on a circle of radius `r` round (c, c), each `fill` of its
 * share of the circumference, the first starting at 12 o'clock.
 */
function dashedRing(c: number, r: number, count: number, fill: number): string {
  const point = (angle: number) => `${(c + r * Math.cos(angle)).toFixed(3)} ${(c + r * Math.sin(angle)).toFixed(3)}`;
  const share = (2 * Math.PI) / count;
  return Array.from({ length: count }, (_, i) => {
    const start = -Math.PI / 2 + i * share;
    return `M${point(start)}A${r.toFixed(3)} ${r.toFixed(3)} 0 0 1 ${point(start + share * fill)}`;
  }).join('');
}

export function FilamentSlotCircle({
  trayColor,
  trayType,
  isEmpty,
  emptyKind,
  pendingColor,
  slotNumber,
  size = 'sm',
  className = 'mx-auto mb-0.5',
}: FilamentSlotCircleProps) {
  useFontsReady();
  // Reset slots get a quieter ring than physical-empty so they read as
  // "cleared but possibly still has a spool the firmware hasn't confirmed
  // gone" rather than "definitely no spool".
  const emptyBorderColor = emptyKind === 'reset' ? '#3d3d3d' : '#666';
  const pending = isEmpty && pendingColor ? pendingColor.slice(0, 6) : null;
  const fill = pending ?? trayColor;
  // Clear and translucent spools carry an alpha byte (RRGGBBAA, #1545): a clear
  // spool is 00000000, which must not draw as solid black. The disc is painted
  // with the RGB part at the alpha's opacity.
  const alpha = fill && fill.length === 8 ? parseInt(fill.slice(6, 8), 16) / 255 : 1;
  const fillOpacity = Number.isFinite(alpha) && alpha < 1 ? Math.round(alpha * 1000) / 1000 : undefined;
  // The colour the swatch shows, for its border and number: none for an empty
  // slot or a tray colour that is mostly see-through (the card shows through,
  // so it gets the number and border of an unpainted disc).
  const opaque = (hex: string | null | undefined) =>
    hex && hex.length >= 6 && !(hex.length === 8 && parseInt(hex.slice(6, 8), 16) < 0x80) ? hex.slice(0, 6) : null;
  const shown = pending ?? (isEmpty ? null : opaque(trayColor) ?? (trayColor ? null : trayType ? '333333' : null));
  const borderColor = pending
    ? '#f59e0b'
    : isEmpty
      ? emptyBorderColor
      : shown && relativeLuminance(shown) < DARK_FILL_LUMINANCE
        ? 'rgba(255,255,255,0.35)'
        : 'rgba(255,255,255,0.1)';
  const numberColor = shown ? numberColorOn(shown) : '#fff';
  const background = fill ? `#${fill.slice(0, 6)}` : trayType ? '#333' : 'transparent';

  // The ring is drawn inside the box so every state has the same outer size:
  // 1 CSS px around a filament colour, 2 px dashed around an empty slot. The
  // stroke does not scale with the box (vector-effect), so it stays 1 or 2 px
  // at every card size.
  const strokePx = isEmpty ? 2 : 1;
  const r = VB / 2 - (strokePx / 2) * (VB / MIN_DIAMETER_PX[size]);
  const c = VB / 2;
  // Empty and pending rings are three dashes, evenly spaced from 12 o'clock.
  // Drawn as arcs rather than a stroke-dasharray: with a non-scaling stroke
  // the browser measures dashes in screen pixels, so a dash pattern sized for
  // the viewBox would no longer divide the ring evenly at another size.
  const dashArcs = isEmpty ? dashedRing(c, r, 3, 0.55) : undefined;
  const label = String(slotNumber);
  // Number height about half the diameter; two characters a little smaller to fit.
  const fontSize = label.length > 1 ? 9 : 11;
  const ink = inkOf(label);
  // Place the baseline and start so the ink box's centre is the circle's centre.
  const x = VB / 2 - ((ink.left + ink.right) / 2) * fontSize;
  const y = VB / 2 + ((ink.ascent - ink.descent) / 2) * fontSize;

  return (
    <div
      className={`${DIAMETER[size]} shrink-0 ${className}`}
      data-pending-config={pending ? 'true' : undefined}
      data-testid="filament-slot-circle"
    >
      <svg viewBox={`0 0 ${VB} ${VB}`} width="100%" height="100%" aria-hidden className="block">
        {dashArcs ? (
          <>
            <circle cx={c} cy={c} r={r} fill={background} fillOpacity={fillOpacity} />
            <path
              d={dashArcs}
              fill="none"
              stroke={borderColor}
              strokeWidth={strokePx}
              vectorEffect="non-scaling-stroke"
              data-ring
              data-dashes={3}
            />
          </>
        ) : (
          <circle
            cx={c}
            cy={c}
            r={r}
            fill={background}
            fillOpacity={fillOpacity}
            stroke={borderColor}
            strokeWidth={strokePx}
            vectorEffect="non-scaling-stroke"
            data-ring
          />
        )}
        <text
          x={x}
          y={y}
          fontSize={fontSize}
          fontWeight={700}
          fontFamily="Inter, system-ui, sans-serif"
          fill={numberColor}
          className="select-none"
        >
          {label}
        </text>
      </svg>
    </div>
  );
}
