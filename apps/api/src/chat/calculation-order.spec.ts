/**
 * The order of a calculation's documents (#319, ADR 0023): by the period or date in their names
 * when every name gives one key of one kind and no two are equal; otherwise natural name order,
 * and `change` is not allowed.
 */

import { orderByPeriod, periodKey } from './calculation-order';

function order(names: string[]): { names: string[]; ordered: boolean } {
  const { targets, ordered } = orderByPeriod(names.map((name, i) => ({ id: `d${i}`, name })));
  return { names: targets.map((t) => t.name), ordered };
}

describe('orderByPeriod', () => {
  it('orders numbered periods by number, not as text', () => {
    expect(order(['Price list P10.xlsx', 'Price list P2.xlsx', 'Price list P1.xlsx'])).toEqual({
      names: ['Price list P1.xlsx', 'Price list P2.xlsx', 'Price list P10.xlsx'],
      ordered: true,
    });
    expect(order(['periode 03.pdf', 'periode 13.pdf', 'periode 1.pdf']).names).toEqual([
      'periode 1.pdf',
      'periode 03.pdf',
      'periode 13.pdf',
    ]);
  });

  it('orders periods within years, and dates in several notations', () => {
    expect(order(['2026 P1.xlsx', '2025 P13.xlsx', '2026 P2.xlsx'])).toEqual({
      names: ['2025 P13.xlsx', '2026 P1.xlsx', '2026 P2.xlsx'],
      ordered: true,
    });
    expect(order(['list 2026-03-01.pdf', 'list 15-01-2026.pdf', 'list 2026.02.10.pdf'])).toEqual({
      names: ['list 15-01-2026.pdf', 'list 2026.02.10.pdf', 'list 2026-03-01.pdf'],
      ordered: true,
    });
    expect(
      order(['prijzen maart 2026.docx', 'prijzen januari 2026.docx', 'prijzen feb 2026.docx']),
    ).toEqual({
      names: ['prijzen januari 2026.docx', 'prijzen feb 2026.docx', 'prijzen maart 2026.docx'],
      ordered: true,
    });
  });

  it('orders 13 period files', () => {
    const names = Array.from({ length: 13 }, (_, i) => `price-list-period-${13 - i}.xlsx`);
    const result = order(names);
    expect(result.ordered).toBe(true);
    expect(result.names[0]).toBe('price-list-period-1.xlsx');
    expect(result.names[12]).toBe('price-list-period-13.xlsx');
  });

  it.each([
    ['a name without a period', ['P1.xlsx', 'P2.xlsx', 'Summary.xlsx']],
    ['two equal periods', ['A P1.xlsx', 'B P1.xlsx']],
    ['periods of different kinds', ['week 3.xlsx', 'P4.xlsx']],
    ['some names with a year, some without', ['2026 P1.xlsx', 'P2.xlsx']],
    ['a date next to a period', ['2026-01-05.xlsx', 'P2.xlsx']],
    ['several numbers in a name', ['list 1 part 2.xlsx', 'list 3 part 1.xlsx']],
    [
      'numbers that count suppliers, not periods',
      ['Supplier 1.xlsx', 'Supplier 2.xlsx', 'Supplier 3.xlsx'],
    ],
    ['numbers without a period word', ['price-list-2.xlsx', 'price-list-10.xlsx']],
    ['a date whose day and month could be swapped', ['list 03-04-2026.pdf', 'list 15-04-2026.pdf']],
    ['no names at all', []],
  ])('is not ordered with %s, and keeps natural order', (_what, names) => {
    const result = order(names);
    expect(result.ordered).toBe(false);
    expect(result.names).toEqual(
      [...names].sort((a, b) => a.localeCompare(b, 'en', { numeric: true, sensitivity: 'base' })),
    );
  });

  it('reads no period from an invalid or ambiguous date, or a bare number', () => {
    expect(periodKey('list 2026-13-01.xlsx')).toBeNull();
    expect(periodKey('list 03-04-2026.xlsx')).toBeNull();
    expect(periodKey('list 04-04-2026.xlsx')).toEqual({ kind: 'date', parts: [2026, 4, 4] });
    expect(periodKey('Supplier 3.xlsx')).toBeNull();
    expect(periodKey('notes.txt')).toBeNull();
  });
});
