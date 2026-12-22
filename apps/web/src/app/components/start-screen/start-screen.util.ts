/**
 * What the start screen of an empty chat says, as pure functions of the time
 * and the topics: the part of the day for the greeting, and the example
 * questions.
 *
 * A question is a translated template around a topic label the gateway gave
 * (SuggestionTopic). No topic, no question: nothing here invents one. The
 * choice is deterministic; it rotates by calendar day, so the same three
 * questions are not there every day.
 *
 * Periods: a topic with a `latest` day can get a question about a period. The
 * six periods are the relative ones the filesystem agent recognizes in an
 * English or Dutch question (agents/filesystem/.../rag/question_filter.py), so
 * the search really narrows to them. Keep the wording of
 * `chat.start.period.*` in step with that module.
 */

import type { SuggestionTopic } from '@polder-ai/shared-types';

import type { AppLang } from '../../i18n/i18n.config';

export type DayPart = 'morning' | 'afternoon' | 'evening' | 'night';

/** The part of the day for a local hour (0 to 23): it changes at 6, 12, 18 and 0. */
export function dayPart(hour: number): DayPart {
  if (hour < 6) return 'night';
  if (hour < 12) return 'morning';
  return hour < 18 ? 'afternoon' : 'evening';
}

export type Period =
  'thisMonth' | 'lastMonth' | 'thisQuarter' | 'lastQuarter' | 'thisYear' | 'lastYear';

/**
 * The narrowest period, seen from the local day `today`, that contains the day
 * `latest` (`YYYY-MM-DD`); null when it is before last year or in a later year.
 */
export function periodOf(latest: string, today: Date): Period | null {
  const year = Number(latest.slice(0, 4));
  const month = Number(latest.slice(5, 7)) - 1;
  const months = today.getFullYear() * 12 + today.getMonth() - (year * 12 + month);
  if (months === 0) return 'thisMonth';
  if (months === 1) return 'lastMonth';
  const quarters =
    today.getFullYear() * 4 + Math.floor(today.getMonth() / 3) - (year * 4 + Math.floor(month / 3));
  if (quarters === 0) return 'thisQuarter';
  if (quarters === 1) return 'lastQuarter';
  const years = today.getFullYear() - year;
  if (years === 0) return 'thisYear';
  return years === 1 ? 'lastYear' : null;
}

/** The number of a local calendar day, one higher every day (also when the clock changes). */
export function dayNumber(day: Date): number {
  return Math.round(Date.UTC(day.getFullYear(), day.getMonth(), day.getDate()) / 86_400_000);
}

/** The most example questions on the start screen. */
export const MAX_QUESTIONS = 3;

/** The kinds of question every source has a template for, next to the one about a period. */
const KINDS = ['which', 'summary', 'about'] as const;

/** The sources with templates of their own; any other agent gets the `other` ones. */
const TEMPLATE_SOURCES: readonly string[] = ['filesystem', 'confluence', 'jira'];

/** An example question, to translate: `key` with the `topic`, and the `period` when it has one. */
export interface ExampleQuestion {
  key: string;
  /** The topic's label in the UI language, exactly as the source gave it. */
  topic: string;
  period?: Period;
}

/**
 * At most three questions about different topics, each of another kind, the
 * sources taking turns. At most one is about a period.
 */
export function exampleQuestions(
  topics: readonly SuggestionTopic[],
  today: Date,
  lang: AppLang,
): ExampleQuestion[] {
  const day = dayNumber(today);
  const questions: ExampleQuestion[] = [];
  const kinds = rotate(KINDS, day);
  const asked = new Set<string>();
  for (const topic of takeTurns(topics, day)) {
    if (questions.length === MAX_QUESTIONS) break;
    const label = topic.names?.[lang] ?? topic.name;
    if (asked.has(label.toLowerCase())) continue;
    asked.add(label.toLowerCase());
    const period = topic.latest === undefined ? null : periodOf(topic.latest, today);
    if (
      topic.source === 'filesystem' &&
      period !== null &&
      !questions.some((q) => q.period !== undefined)
    ) {
      questions.push({ key: 'chat.start.questions.filesystem.period', topic: label, period });
      continue;
    }
    const source = TEMPLATE_SOURCES.includes(topic.source) ? topic.source : 'other';
    questions.push({ key: `chat.start.questions.${source}.${kinds.shift()}`, topic: label });
  }
  return questions;
}

/** The topics with their sources alternating; which source and topic come first rotates by day. */
function takeTurns(topics: readonly SuggestionTopic[], day: number): SuggestionTopic[] {
  const bySource = new Map<string, SuggestionTopic[]>();
  for (const topic of topics) {
    const list = bySource.get(topic.source);
    if (list) list.push(topic);
    else bySource.set(topic.source, [topic]);
  }
  const lists = rotate([...bySource.values()], day).map((list) => rotate(list, day));
  const longest = Math.max(0, ...lists.map((list) => list.length));
  return Array.from({ length: longest }, (_, i) => lists.flatMap((list) => list[i] ?? [])).flat();
}

function rotate<T>(items: readonly T[], by: number): T[] {
  const start = items.length === 0 ? 0 : by % items.length;
  return [...items.slice(start), ...items.slice(0, start)];
}
