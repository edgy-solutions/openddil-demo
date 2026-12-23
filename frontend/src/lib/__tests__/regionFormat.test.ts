// regionFormat: the count of left-out rows that are on no region's entry.
import { describe, expect, it } from 'vitest';
import { figure, rowsNamingNoRegion } from '../regionFormat';

describe('rowsNamingNoRegion', () => {
  it('is the answer\'s count less the rows already on a region\'s entry', () => {
    expect(rowsNamingNoRegion(5, [{ rows_left_out: 2 }, { rows_left_out: 1 }])).toBe(2);
    expect(rowsNamingNoRegion(3, [{ rows_left_out: 3 }])).toBe(0);
    expect(rowsNamingNoRegion(4, [])).toBe(4);
    expect(rowsNamingNoRegion(0, [])).toBe(0);
  });

  it('never goes below 0 when the entries say more than the answer', () => {
    expect(rowsNamingNoRegion(1, [{ rows_left_out: 3 }])).toBe(0);
  });
});

describe('figure', () => {
  it('shows an unknown count as a dash and a zero as 0', () => {
    expect(figure(null)).toBe('—');
    expect(figure(0)).toBe('0');
  });
});
