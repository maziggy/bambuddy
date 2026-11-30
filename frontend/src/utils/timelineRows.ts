/** Row layout for the queue Timeline's bars (#3796). */

/** A bar's horizontal extent in the window, in percent of the track. */
export interface BarSpan {
  leftPct: number;
  widthPct: number;
}

/** Give each bar a row so no two drawn bars overlap.
 *
 *  A bar is drawn at least `minBarPx` wide, so a job of a few minutes covers
 *  the bars of the jobs after it although their times do not overlap at all
 *  (#3796). Each bar goes on the first row whose last bar ends, as drawn, at or
 *  before its left edge. Without a measured track (0px) every bar keeps row 0.
 */
export function assignBarRows(spans: BarSpan[], trackWidthPx: number, minBarPx: number): number[] {
  const rows = new Array<number>(spans.length).fill(0);
  if (trackWidthPx <= 0) return rows;
  const order = spans.map((_, i) => i).sort((a, b) => spans[a].leftPct - spans[b].leftPct);
  const rowEnds: number[] = [];
  for (const i of order) {
    const leftPx = (spans[i].leftPct / 100) * trackWidthPx;
    const widthPx = Math.max(minBarPx, (spans[i].widthPct / 100) * trackWidthPx);
    // Half a pixel of slack: back-to-back bars share an edge.
    let row = rowEnds.findIndex((end) => end <= leftPx + 0.5);
    if (row === -1) {
      row = rowEnds.length;
      rowEnds.push(0);
    }
    rowEnds[row] = leftPx + widthPx;
    rows[i] = row;
  }
  return rows;
}
