import { describe, it, expect } from 'vitest';
import { alternativeTimes, comparePrintTime } from '../../utils/queuePrintTime';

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

  it('is null once a printer picked a version, for an ordinary job, and with no time at all', () => {
    expect(alternativeTimes({ library_file_id: 7, variants: [v('H2D', 1), v('X1C', 2)] })).toBeNull();
    expect(alternativeTimes({ archive_id: 7, variants: [v('H2D', 1), v('X1C', 2)] })).toBeNull();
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
