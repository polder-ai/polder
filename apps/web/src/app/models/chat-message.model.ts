/**
 * In-memory shape of one message on the chat surface.
 *
 * Persisted turns (`ThreadMessage` in shared-types) map onto it one to one;
 * the optional flags describe the live state of an answer that is still
 * streaming, or one that ended early.
 */

import type {
  AgentSource,
  AnswerCode,
  Citation,
  DocumentToolResult,
  DocumentToolResultField,
  MessageFeedback,
  QuestionFilter,
  Snippet,
  StoredAsk,
} from '@polder-ai/shared-types';

export type ChatMessageRole = 'user' | 'assistant';

/** Where an answer is stored: what a rating (#299) is about. */
export interface StoredAnswer {
  threadId: string;
  messageId: string;
}

export interface ChatMessage {
  id: string;
  role: ChatMessageRole;
  /** The question, or the (partial) answer. */
  content: string;
  /** Epoch millis. */
  createdAt: number;
  /**
   * On a question: the options it was asked with (a calculation, its project, picked sources),
   * so that a retry asks the same thing (#458). Absent for an ordinary question.
   */
  ask?: StoredAsk;
  /** Arrive with the terminal `done` event. */
  citations?: Citation[];
  snippets?: Snippet[];
  /** The periods and file types the sources read from the question (#479), one per source. */
  questionFilters?: QuestionFilter[];
  /**
   * The agents whose hits the answer lacks (#537), and `conversation` or `incognito` for the
   * files of the chat. Shown only with a fixed answer (`answerCode`):
   * any other answer names them in its own text.
   */
  missingSources?: AgentSource[];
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
  /** On an answer that is stored in a chat. Absent while it streams, and always in incognito. */
  stored?: StoredAnswer;
  /** The user's own rating of the answer, as the gateway last said it. */
  feedback?: MessageFeedback;
  /** Assistant messages that render a document-tool result card instead of an answer. */
  kind?: 'document-tool-result';
  documentToolResult?: DocumentToolResult;
  /** Display name of the tool, as the document-tools service reported it. */
  documentToolLabel?: string;
  /** The tool's result description from `GET /tools`, which drives the result card. */
  documentToolFields?: DocumentToolResultField[];
  documentFileName?: string;
}
