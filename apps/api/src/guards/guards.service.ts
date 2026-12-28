/**
 * GuardsService: the rule-based checks every retrieved snippet passes (#284, ADR 0028), local and
 * configured by the `guards` section of polder.yaml.
 *
 * GatewayService runs them on the snippets of each retrieval (agents, project, the chat's own
 * files, incognito) before it hands them on, so before rerank, the model, the source panel and
 * the stored thread. From there on the snippets are only passed around: the coverage note and
 * rerank/repeats.ts look them up by object identity. A calculation makes its snippets itself, so
 * CalculationStreamService calls the guards for those.
 *
 * A guard is a SnippetGuard; they run in order, each on what the one before it returned:
 *
 *   1. `injection` logs text that addresses the model. It sees the text as retrieved.
 *   2. `hidden-text` removes invisible tag characters and variation selectors.
 *   3. `pii` replaces the kinds of personal data the configuration names; absent for none.
 *
 * A guard that fails is logged by the name of the error only. For the first two the snippet goes
 * on as it is. A failure of `pii` rejects, so text that could not be checked is never used.
 *
 * When a guard changed what names a document, its snippets get a `documentKey`: a number, counted
 * per call, that keeps two documents apart whose names became equal.
 *
 * Logs carry the request id, the snippet id, the source, an opaque document id and rule names:
 * never text, a title or a path.
 */

import { Injectable, Logger } from '@nestjs/common';
import { RESERVED_SOURCE_IDS, type Snippet } from '@polder-ai/shared-types';

import { DEFAULT_GUARDS, type GuardsConfig } from './guards.config';
import { loggedDocumentId } from './document-id';
import { stripHiddenText } from './hidden-text';
import { injectionRules } from './injection';
import { redactPii } from './pii';
import { mapSnippetTexts, snippetTexts } from './snippet-texts';

export interface GuardContext {
  requestId?: string;
  /** The exact decimal a calculation read from the snippet; it is never redacted. */
  figure?: string;
}

export interface SnippetGuard {
  readonly name: string;
  /** What an error means for the snippet: use it as it was, or use nothing of this retrieval. */
  readonly onError: 'pass' | 'reject';
  /** The snippet to go on with: `snippet` itself when nothing changes, never a changed one. */
  apply(snippet: Snippet, ctx: GuardContext): Snippet;
}

/** A guard with `onError: 'reject'` failed. The message is safe to show. */
export class GuardFailedError extends Error {
  constructor() {
    super('the results could not be checked for personal data');
    this.name = 'GuardFailedError';
  }
}

@Injectable()
export class GuardsService {
  private readonly logger = new Logger(GuardsService.name);
  private readonly guards: readonly SnippetGuard[];

  /** `guards` replaces the ones `cfg` asks for. */
  constructor(cfg: GuardsConfig = DEFAULT_GUARDS, guards?: readonly SnippetGuard[]) {
    this.guards = guards ?? this.configured(cfg);
  }

  /** The snippets to use instead of `snippets`; throws GuardFailedError. */
  apply(snippets: readonly Snippet[], ctx: GuardContext = {}): Snippet[] {
    const keys = new Map<string, string>();
    return snippets.map((snippet) => {
      const guarded = this.guards.reduce((s, g) => this.run(g, s, ctx), snippet);
      if (guarded === snippet || !nameChanged(snippet, guarded)) return guarded;
      const name = documentName(snippet);
      const documentKey = keys.get(name) ?? `document-${keys.size + 1}`;
      keys.set(name, documentKey);
      return { ...guarded, documentKey };
    });
  }

  /** A document name that is shown outside a snippet; throws GuardFailedError. */
  applyToName(name: string, ctx: GuardContext = {}): string {
    const named: Snippet = {
      id: 'document-name',
      source: 'project',
      title: name,
      url: '',
      score: 0,
      text: '',
      metadata: {},
    };
    return this.apply([named], ctx)[0].title;
  }

  private run(guard: SnippetGuard, snippet: Snippet, ctx: GuardContext): Snippet {
    try {
      return guard.apply(snippet, ctx);
    } catch (err) {
      this.logger.warn({
        msg: 'guard failed',
        guard: guard.name,
        requestId: ctx.requestId,
        snippetId: snippet.id,
        error: err instanceof Error ? err.name : 'unknown',
      });
      if (guard.onError === 'reject') throw new GuardFailedError();
      return snippet;
    }
  }

  private configured(cfg: GuardsConfig): SnippetGuard[] {
    const guards: SnippetGuard[] = [];
    if (cfg.injection.mode === 'log') {
      guards.push({
        name: 'injection',
        onError: 'pass',
        apply: (snippet, ctx) => {
          const rules = [...new Set(snippetTexts(snippet).flatMap(injectionRules))];
          if (rules.length > 0) {
            this.logger.warn({
              msg: 'a snippet looks like a prompt injection',
              requestId: ctx.requestId,
              snippetId: snippet.id,
              source: snippet.source,
              documentId: loggedDocumentId(snippet),
              rules,
            });
          }
          return snippet;
        },
      });
    }
    if (cfg.stripHiddenText) {
      guards.push({
        name: 'hidden-text',
        onError: 'pass',
        apply: (snippet) => mapSnippetTexts(snippet, stripHiddenText, stripHiddenText),
      });
    }
    if (cfg.pii.redact.length > 0) {
      const kinds = new Set(cfg.pii.redact);
      guards.push({
        name: 'pii',
        onError: 'reject',
        apply: (snippet, ctx) =>
          mapSnippetTexts(
            snippet,
            (text) => redactPii(text, kinds, { figure: ctx.figure }),
            // A link with a placeholder in it leads nowhere, so a link with a value goes.
            (url) => (redactPii(decoded(url), kinds) === decoded(url) ? url : ''),
          ),
      });
    }
    return guards;
  }
}

/** What tells the documents of one agent apart, as the source list of the web app groups them. */
function documentName(s: Snippet): string {
  return s.url || String(s.metadata['path'] ?? '') || s.title;
}

/** Whether a guard changed the name or the path; the user's own documents have an id instead. */
function nameChanged(before: Snippet, after: Snippet): boolean {
  if ((RESERVED_SOURCE_IDS as readonly string[]).includes(before.source)) return false;
  return (
    documentName(before) !== documentName(after) ||
    before.metadata['path'] !== after.metadata['path']
  );
}

/** `url` with its percent-encoding undone (`%40` hides an email address), else as it is. */
function decoded(url: string): string {
  try {
    return decodeURIComponent(url);
  } catch {
    return url;
  }
}
