import { describe, it, expect } from 'vitest';
import { alternativeTimes, comparePrintTime, knownSeconds } from '../../utils/queuePrintTime';

const v = (model: string, seconds: number | null) => ({ target_model: model, print_time_seconds: seconds });

describe('alternativeTimes (#3823)', () => {
  it('lists each version of a job no printer has picked yet', () => {
    expect(alternativeTimes({ variants: [v('H2D', 32700), v('X1C', 10800)] })).toEqual({
      times: [
        { model: 'H2D', seconds: 32700 },
        { model: 'X1C', seconds: 10800 },
      ],
      differs: true,
    });
  });

  it('does not differ when every version takes as long', () => {
    expect(alternativeTimes({ variants: [v('H2D', 3600), v('X1C', 3600)] })?.differs).toBe(false);
  });

  it('differs when a version has no time', () => {
    expect(alternativeTimes({ variants: [v('H2D', null), v('X1C', 3600)] })?.differs).toBe(true);
  });

  it('still lists them while a checked version\'s file is on a job no printer has taken', () => {
    // The scheduler writes each version it checks onto the row, and a job that
    // does not start keeps it: that is no pick.
    expect(alternativeTimes({ library_file_id: 7, printer_id: null, variants: [v('H2D', 32700), v('X1C', 10800)] })?.differs).toBe(
      true,
    );
  });

  it('is null once a printer took a version, for an ordinary job, and with no time at all', () => {
    expect(alternativeTimes({ library_file_id: 7, printer_id: 2, variants: [v('H2D', 1), v('X1C', 2)] })).toBeNull();
    expect(alternativeTimes({ printer_id: 2, variants: [v('H2D', 1), v('X1C', 2)] })).toBeNull();
    expect(alternativeTimes({ variants: [] })).toBeNull();
    expect(alternativeTimes({})).toBeNull();
    expect(alternativeTimes({ variants: [v('H2D', null), v('X1C', null)] })).toBeNull();
  });
});

describe('comparePrintTime (#3823)', () => {
  const jobs = [{ print_time_seconds: 36000 }, { print_time_seconds: null }, { print_time_seconds: 3600 }, { print_time_seconds: 0 }];

  it('sorts shortest first, jobs without a time last', () => {
    expect([...jobs].sort((a, b) => comparePrintTime(a, b, true)).map((j) => j.print_time_seconds)).toEqual([3600, 36000, null, 0]);
  });

  it('sorts longest first when flipped, jobs without a time still last', () => {
    expect([...jobs].sort((a, b) => comparePrintTime(a, b, false)).map((j) => j.print_time_seconds)).toEqual([36000, 3600, null, 0]);
  });
});

describe('versions that cannot print, and times of 0 or less (#3823)', () => {
  it('leaves out a version whose file is in the trash, as the scheduler never runs it', () => {
    const trashed = { ...v('H2D', 32700), file_available: false };
    expect(alternativeTimes({ variants: [trashed, v('X1C', 10800), v('P1S', 10800)] })).toEqual({
      times: [
        { model: 'X1C', seconds: 10800 },
        { model: 'P1S', seconds: 10800 },
      ],
      differs: false,
    });
  });

  it('is null when every version is in the trash', () => {
    expect(
      alternativeTimes({ variants: [{ ...v('H2D', 1), file_available: false }, { ...v('X1C', 2), file_available: false }] }),
    ).toBeNull();
  });

  it('treats 0 or less as no time', () => {
    expect(knownSeconds(0)).toBeNull();
    expect(knownSeconds(-1)).toBeNull();
    expect(knownSeconds(null)).toBeNull();
    expect(knownSeconds(5)).toBe(5);
    expect(alternativeTimes({ variants: [v('H2D', -1), v('X1C', 3600)] })?.times).toEqual([
      { model: 'H2D', seconds: null },
      { model: 'X1C', seconds: 3600 },
    ]);
  });
});
