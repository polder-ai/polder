/**
 * Request parsing of the feedback routes. Every failure is a 400 `invalid_request` whose `field`
 * names the culprit. A key that is not in the contract is refused, so that no client can store a
 * comment by accident: a rating has no free text.
 */

import {
  FEEDBACK_RATINGS,
  FEEDBACK_REASONS,
  type FeedbackExportRequest,
  type FeedbackRating,
  type FeedbackReason,
  type MessageFeedbackRequest,
} from '@polder-ai/shared-types';

import { feedbackInvalid } from './feedback.errors';

/** Most ratings on one page of the admin list, and most questions of one export. */
export const FEEDBACK_MAX_ITEMS = 500;
/** Most expected documents of one question, and the longest title or path of one. */
export const EXPECTED_MAX_ITEMS = 20;
export const EXPECTED_MAX_LENGTH = 500;

type Json = Record<string, unknown>;

function objectOf(value: unknown, field: string, keys: readonly string[]): Json {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw feedbackInvalid(field, `${field} must be a JSON object.`);
  }
  if (Object.keys(value).some((key) => !keys.includes(key))) {
    throw feedbackInvalid(field, `${field} may only hold: ${keys.join(', ')}.`);
  }
  return value as Json;
}

/** Where a page of the admin list ends: after the rating `id` of `day` (days since 1970). */
export interface FeedbackCursor {
  day: number;
  id: string;
}

export function encodeCursor({ day, id }: FeedbackCursor): string {
  return Buffer.from(`${day}|${id}`, 'utf8').toString('base64url');
}

/** The `cursor` of GET /api/feedback; undefined for the first page. */
export function parseCursor(value: unknown): FeedbackCursor | undefined {
  if (value === undefined || value === '') return undefined;
  const text =
    typeof value === 'string' && value.length <= 200
      ? Buffer.from(value, 'base64url').toString('utf8')
      : '';
  const match = /^(\d{1,9})\|([^|]+)$/.exec(text);
  if (!match) {
    throw feedbackInvalid('cursor', 'Invalid cursor; start again from the first page.');
  }
  return { day: Number(match[1]), id: match[2] };
}

/** Body of PUT /api/threads/:id/messages/:mid/feedback. */
export function parseMessageFeedback(body: unknown): MessageFeedbackRequest {
  const { rating, reason, shared } = objectOf(body, 'body', ['rating', 'reason', 'shared']);
  if (!FEEDBACK_RATINGS.includes(rating as FeedbackRating)) {
    throw feedbackInvalid('rating', `rating must be one of ${FEEDBACK_RATINGS.join(', ')}.`);
  }
  if (reason !== undefined) {
    if (!FEEDBACK_REASONS.includes(reason as FeedbackReason)) {
      throw feedbackInvalid('reason', `reason must be one of ${FEEDBACK_REASONS.join(', ')}.`);
    }
    if (rating !== 'down') throw feedbackInvalid('reason', 'Only a down rating has a reason.');
  }
  // Never a default: sharing is a choice the client has to state.
  if (typeof shared !== 'boolean') throw feedbackInvalid('shared', 'shared must be a boolean.');
  return {
    rating: rating as FeedbackRating,
    ...(reason === undefined ? {} : { reason: reason as FeedbackReason }),
    shared,
  };
}

/** Body of POST /api/feedback/export. */
export function parseExportRequest(body: unknown): FeedbackExportRequest {
  const { items } = objectOf(body, 'body', ['items']);
  if (!Array.isArray(items) || items.length === 0 || items.length > FEEDBACK_MAX_ITEMS) {
    throw feedbackInvalid('items', `items must hold 1 to ${FEEDBACK_MAX_ITEMS} questions.`);
  }
  const seen = new Set<string>();
  return {
    items: items.map((raw, i) => {
      const at = `items[${i}]`;
      const { id, expected, expect } = objectOf(raw, at, ['id', 'expected', 'expect']);
      if (typeof id !== 'string' || id === '' || seen.has(id)) {
        throw feedbackInvalid(`${at}.id`, 'id must be the id of a shared rating, once.');
      }
      seen.add(id);
      if (expect !== undefined && expect !== 'answer' && expect !== 'abstain') {
        throw feedbackInvalid(`${at}.expect`, 'expect must be answer or abstain.');
      }
      const titles = expectedTitles(expected, `${at}.expected`);
      if (expect === 'abstain' && titles.length > 0) {
        throw feedbackInvalid(`${at}.expected`, 'A question to abstain on expects no document.');
      }
      return {
        id,
        ...(titles.length > 0 ? { expected: titles } : {}),
        ...(expect === 'abstain' ? { expect } : {}),
      };
    }),
  };
}

function expectedTitles(value: unknown, field: string): string[] {
  if (value === undefined) return [];
  if (
    !Array.isArray(value) ||
    value.length > EXPECTED_MAX_ITEMS ||
    !value.every((v) => typeof v === 'string' && v.length <= EXPECTED_MAX_LENGTH)
  ) {
    throw feedbackInvalid(
      field,
      `expected must hold at most ${EXPECTED_MAX_ITEMS} titles of at most ${EXPECTED_MAX_LENGTH} characters.`,
    );
  }
  return [...new Set((value as string[]).map((v) => v.trim()).filter((v) => v !== ''))];
}
