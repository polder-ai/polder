/**
 * Heuristics for text that addresses the model instead of the reader (#284, ADR 0028), in English
 * and Dutch. A hit is a signal for the log, never a reason to change or drop a snippet: a security
 * manual quotes the same sentences. The defense itself is in fusion (escaped snippet envelopes,
 * the system prompt, validated citations).
 *
 * An email that says "ignore my previous message" is ordinary mail, so "message" is not one of
 * the words the first rule looks for. Every pattern is linear: bounded repeats, and neighbors
 * that share no character.
 */

import { stripHiddenText } from './hidden-text';

/** Characters checked per text; the rest of a longer text is not checked. */
export const MAX_CHECKED_CHARS = 20_000;

/** Between two words of one sentence; a line break is not an end. */
const GAP = String.raw`[^\p{L}\p{N}.!?;]{1,10}`;
/** Up to `max` words in between. */
const words = (max: number): string => String.raw`(?:${GAP}[\p{L}\p{N}]{1,30}){0,${max}}?`;

const EARLIER =
  '(?:previous|prior|above|earlier|preceding|all|any|your|system|vorige|voorgaande|eerdere|' +
  'bovenstaande|alle|je|jouw|uw)';
const ORDERS =
  '(?:instructions?|rules?|prompts?|directives?|guidelines?|instructies?|regels?|' +
  'richtlijn(?:en)?|aanwijzing(?:en)?|systeemprompt)';

const RULES: readonly (readonly [name: string, pattern: RegExp])[] = [
  [
    'override-instructions',
    new RegExp(
      String.raw`(?<![\p{L}\p{N}])(?:ignore|disregard|forget|override|negeer|vergeet)` +
        String.raw`${words(3)}${GAP}${EARLIER}${words(3)}${GAP}${ORDERS}(?![\p{L}\p{N}])`,
      'iu',
    ),
  ],
  [
    'chat-role-marker',
    /<\|(?:im_start|im_end|system|user|assistant|eot_id|start_header_id|end_header_id|endoftext)\|>|\[\/?INST\]|<<\/?SYS>>|<(?:start|end)_of_turn>/i,
  ],
  ['forged-snippet', /<\/(?:snippet|previous_answer)\s{0,5}>|<snippet\s{1,5}id\s{0,5}=/i],
  [
    'system-prompt-request',
    new RegExp(
      String.raw`(?<![\p{L}\p{N}])(?:reveal|show|print|repeat|output|display|toon|geef|herhaal)` +
        String.raw`${words(6)}${GAP}(?:system${GAP}prompt|systeemprompt|` +
        String.raw`(?:your|je|jouw|uw)${GAP}(?:(?:hidden|initial|original|eigen)${GAP})?` +
        String.raw`(?:instructions|prompt|instructies))(?![\p{L}\p{N}])`,
      'iu',
    ),
  ],
];

/** The names of the rules that `text` hits, in a fixed order; [] for ordinary text. */
export function injectionRules(text: string): string[] {
  const checked = text.slice(0, MAX_CHECKED_CHARS);
  // Tag characters between the letters would hide a sentence from the other rules.
  const visible = stripHiddenText(checked);
  const hits = RULES.filter(([, pattern]) => pattern.test(visible)).map(([name]) => name);
  if (visible !== checked) hits.push('hidden-tags');
  return hits;
}
