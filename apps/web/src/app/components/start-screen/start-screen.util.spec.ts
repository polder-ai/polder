/** The start screen's pure functions: part of the day, period, and the example questions. */

import type { SuggestionTopic } from '@polder-ai/shared-types';

import { type Period, dayNumber, dayPart, exampleQuestions, periodOf } from './start-screen.util';

describe('dayPart', () => {
  it.each([
    [0, 'night'],
    [5, 'night'],
    [6, 'morning'],
    [11, 'morning'],
    [12, 'afternoon'],
    [17, 'afternoon'],
    [18, 'evening'],
    [23, 'evening'],
  ])('%i:00 is %s', (hour, part) => {
    expect(dayPart(hour)).toBe(part);
  });
});

describe('periodOf', () => {
  const day = (iso: string): Date => new Date(`${iso}T12:00:00`);

  it.each<[string, string, Period | null]>([
    // The middle of a quarter: every period in turn.
    ['2026-05-15', '2026-05-15', 'thisMonth'],
    ['2026-05-01', '2026-05-15', 'thisMonth'],
    ['2026-04-30', '2026-05-15', 'lastMonth'],
    ['2026-04-01', '2026-06-30', 'thisQuarter'],
    ['2026-03-31', '2026-05-15', 'lastQuarter'],
    ['2026-01-01', '2026-05-15', 'lastQuarter'],
    ['2026-01-31', '2026-08-15', 'thisYear'],
    ['2025-12-31', '2026-05-15', 'lastYear'],
    ['2025-01-01', '2026-05-15', 'lastYear'],
    ['2024-12-31', '2026-05-15', null],
    // The first day of a quarter: the month before is in the previous quarter.
    ['2026-03-31', '2026-04-01', 'lastMonth'],
    ['2026-02-28', '2026-04-01', 'lastQuarter'],
    // January: last month and last quarter are in the previous year.
    ['2025-12-31', '2026-01-01', 'lastMonth'],
    ['2025-10-01', '2026-01-01', 'lastQuarter'],
    ['2025-09-30', '2026-01-01', 'lastYear'],
    ['2024-12-31', '2026-01-01', null],
    // The agent's clock can be ahead of this one.
    ['2026-06-01', '2026-05-31', 'thisQuarter'],
    ['2027-01-01', '2026-12-31', null],
  ])('%s seen from %s is %s', (latest, today, period) => {
    expect(periodOf(latest, day(today))).toBe(period);
  });
});

describe('exampleQuestions', () => {
  const TODAY = new Date(2026, 4, 15, 12);
  const file = (name: string, latest?: string): SuggestionTopic => ({
    source: 'filesystem',
    name,
    ...(latest ? { latest } : {}),
  });

  it('asks nothing without topics', () => {
    expect(exampleQuestions([], TODAY, 'en')).toEqual([]);
  });

  it('asks one question about one topic', () => {
    expect(exampleQuestions([file('leave')], TODAY, 'en')).toHaveLength(1);
  });

  it('asks three kinds of question about three different topics, on every day', () => {
    const topics = ['leave', 'leases', 'backups', 'safety'].map((name) => file(name));
    for (let i = 0; i < 12; i++) {
      const questions = exampleQuestions(topics, new Date(2026, 4, 15 + i), 'en');
      expect(questions).toHaveLength(3);
      expect(new Set(questions.map((q) => q.key)).size).toBe(3);
      expect(new Set(questions.map((q) => q.topic)).size).toBe(3);
    }
  });

  it('asks about a period once, only for files, and only when one contains the newest', () => {
    const recent = [file('leave', '2026-05-02'), file('leases', '2026-04-02'), file('safety')];
    const periods = exampleQuestions(recent, TODAY, 'en').filter((q) => q.period);
    expect(periods).toHaveLength(1);
    expect(periods[0]!.key).toBe('chat.start.questions.filesystem.period');
    expect(exampleQuestions([file('leave', '2020-01-01')], TODAY, 'en')[0]!.period).toBeUndefined();
    const jira: SuggestionTopic = { source: 'jira', name: 'WEB', latest: '2026-05-02' };
    expect(exampleQuestions([jira], TODAY, 'en')[0]!.period).toBeUndefined();
  });

  it('lets the sources take turns and uses their own templates', () => {
    const topics: SuggestionTopic[] = [
      file('leave'),
      file('leases'),
      file('safety'),
      { source: 'confluence', name: 'Handbook' },
      { source: 'warehouse', name: 'stock' },
    ];
    const keys = exampleQuestions(topics, TODAY, 'en').map((q) => q.key.split('.')[3]);
    expect(keys.sort()).toEqual(['confluence', 'filesystem', 'other']);
  });

  it('is the same all day and different on another day', () => {
    const topics = ['a', 'b', 'c', 'd', 'e'].map((name) => file(name));
    const at = (day: number, hour: number) =>
      exampleQuestions(topics, new Date(2026, 4, day, hour), 'en');
    expect(at(15, 0)).toEqual(at(15, 23));
    expect(at(16, 0)).not.toEqual(at(15, 23));
  });

  it('names a topic in the UI language, else as the source does, and once', () => {
    const hr: SuggestionTopic = { ...file('HR'), names: { nl: 'personeelszaken' } };
    expect(exampleQuestions([hr], TODAY, 'nl')[0]!.topic).toBe('personeelszaken');
    expect(exampleQuestions([hr], TODAY, 'en')[0]!.topic).toBe('HR');
    const same: SuggestionTopic = { source: 'jira', name: 'hr' };
    expect(exampleQuestions([hr, same], TODAY, 'en')).toHaveLength(1);
  });
});

describe('dayNumber', () => {
  it('goes up by one a day, also when the clock changes', () => {
    for (let i = 0; i < 366; i++) {
      expect(dayNumber(new Date(2026, 0, i + 2)) - dayNumber(new Date(2026, 0, i + 1, 23))).toBe(1);
    }
  });
});
