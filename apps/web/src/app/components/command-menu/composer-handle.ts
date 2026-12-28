/**
 * What the command bar needs from the chat box. Types only: the bar is a chunk of its own that
 * loads with the first `@` or `/`, so neither side imports the other's code.
 */

import type { Signal, WritableSignal } from '@angular/core';
import type { SourcePick } from '@polder-ai/shared-types';

import type { I18nText } from '../../i18n/i18n-text';

/** A line in the chat box: why nothing was sent (`error`), or what an action did. */
export interface ComposerNotice {
  kind: 'error' | 'info';
  text: I18nText;
}

export interface ComposerHandle {
  readonly text: Signal<string>;
  /** Where the caret is in the text. */
  readonly caret: Signal<number>;
  /** Nothing can be sent now: an answer streams, or the box is disabled. */
  readonly locked: Signal<boolean>;
  /** The sources picked for the next question, in the order picked. */
  readonly picks: WritableSignal<readonly SourcePick[]>;
  /** A calculation can be asked now: it is offered and a project is chosen. */
  readonly calculateReady: Signal<boolean>;
  readonly notice: WritableSignal<ComposerNotice | null>;
  /** Replaces the text and puts the caret at `caret`. */
  setText(text: string, caret: number): void;
  /** Focuses the text field, after the next render. */
  focus(): void;
  /** Puts the "Calculate" chip in the box for the next question. */
  startCalculation(): void;
  /** Sends `question` with the picks, or as a calculation while that chip is on. */
  send(question: string): void;
}
