/**
 * In-memory shape of one message on the chat surface.
 *
 * Persisted turns (`ThreadMessage` in shared-types) map onto it one to one;
 * the optional flags describe the live state of an answer that is still
 * streaming, or one that ended early.
 */

import type {
  AnswerCode,
  Citation,
  DocumentToolResult,
  DocumentToolResultField,
  Snippet,
} from '@polder-ai/shared-types';

export type ChatMessageRole = 'user' | 'assistant' | 'error';

export interface ChatMessage {
  id: string;
  role: ChatMessageRole;
  /** The question, the (partial) answer, or the error text. */
  content: string;
  /** Epoch millis. */
  createdAt: number;
  /** Arrive with the terminal `done` event. */
  citations?: Citation[];
  snippets?: Snippet[];
  /** True while tokens are still arriving. */
  streaming?: boolean;
  /** The user stopped the answer; `content` holds what arrived until then. */
  cancelled?: boolean;
  /** Generation stopped before the model finished; `content` is partial. */
  interrupted?: boolean;
  /** A model answer that could not be linked to a single source (fusion's `uncited`). */
  uncited?: boolean;
  /**
   * Set when `content` is a fixed gateway answer (for example `no_results`).
   * The message then shows the web app's own text for the code.
   */
  answerCode?: AnswerCode;
  /**
   * Error messages: translation key of the text to show (under `errors.*`).
   * `content` then holds the untranslated technical reason, if any.
   */
  errorKey?: string;
  /** Assistant messages that render a document-tool result card instead of an answer. */
  kind?: 'document-tool-result';
  documentToolResult?: DocumentToolResult;
  /** Display name of the tool, as the document-tools service reported it. */
  documentToolLabel?: string;
  /** The tool's result description from `GET /tools`, which drives the result card. */
  documentToolFields?: DocumentToolResultField[];
  documentFileName?: string;
}
