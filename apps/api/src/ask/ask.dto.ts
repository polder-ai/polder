/**
 * Request validation for POST /api/ask.
 *
 * We avoid pulling in class-validator/Joi for this minimal schema and
 * validate manually in the controller; the global throttler already
 * protects the endpoint from abuse.
 *
 * `sources` accepts the enabled agents (`ParseAskOptions.knownSources`, the
 * registry of ADR 0025, filesystem included); any other name, a disabled agent
 * included, is a 400 here. Whether the user may query a known source is the
 * controller's check against their access (roles and permissions), a 403.
 *
 * `projectId` (ADR 0017) must have the shape of a project id
 * (PROJECT_ID_PATTERN), else a 400 `invalid_request`. Together with `sources`
 * it is a 400 `project_sources_conflict`: a project question queries no agent.
 * Whether the project exists and is the caller's is the controller's check, a
 * 404.
 *
 * `picks` (#480, ADR 0030) are the sources the user picked: enabled agents and, on a route that
 * says so (`ParseAskOptions.conversationPick`), `conversation`. Anything else is a 400
 * `invalid_request` with `field` `picks`: an empty list, an unknown name, `picks` next to
 * `sources`. Together with `projectId` it is a 400 `project_sources_conflict`. A pick is never
 * dropped, because the question would then search more than the user asked for. Repeats count
 * once.
 *
 * `mode` (#319, ADR 0023) is `answer` or `calculate`, else a 400 `invalid_request`. A route
 * accepts `calculate` only when it says so (`ParseAskOptions.calculate`); on a route that does
 * not, it is a 400 `invalid_request` with `field` `mode`, so a client never gets an ordinary
 * answer where it asked for a calculation. `calculate` without `projectId` is a 400
 * `calculation_requires_project`. `answer` is the default and is not copied into the result.
 *
 * `language` (#319) is the language of the page that asks, one of APP_LANGUAGES, else a 400
 * `invalid_request`. Only a calculation uses it (CalculationStreamService); it is accepted with
 * every mode, so a client may always send it.
 *
 * A validation failure is a 400 ApiErrorBody with code `invalid_request`
 * (or `project_sources_conflict`, `calculation_requires_project`) and `field` set (see
 * invalidRequestBody).
 */

import { APP_LANGUAGES, PROJECT_ID_PATTERN, isAskMode } from '@polder-ai/shared-types';
import type {
  AgentSource,
  ApiErrorBody,
  ApiErrorCode,
  AppLanguage,
  AskRequest,
  SourcePick,
} from '@polder-ai/shared-types';

import { CONVERSATION_PICK } from '../commands/source-picks';

/** What a route accepts beyond the ordinary question. */
export interface ParseAskOptions {
  /** The route answers `mode: 'calculate'`; without it that mode is a 400 `invalid_request`. */
  calculate?: boolean;
  /**
   * The enabled agent ids (AccessPolicyService.agentIds), the only names `sources` and `picks`
   * may hold. Absent: none, so any of them is a 400 (fail closed).
   */
  knownSources?: readonly AgentSource[];
  /** The route can search the files of a chat or session: `picks` may hold `conversation`. */
  conversationPick?: boolean;
}

export class AskRequestValidationError extends Error {
  constructor(
    public readonly field: string,
    message: string,
    public readonly code: Extract<
      ApiErrorCode,
      'invalid_request' | 'project_sources_conflict' | 'calculation_requires_project'
    > = 'invalid_request',
  ) {
    super(message);
    this.name = 'AskRequestValidationError';
  }
}

/** The 400 body for a request that failed validation (shared with the threads routes). */
export function invalidRequestBody(err: {
  field: string;
  message: string;
  code?: ApiErrorCode;
}): ApiErrorBody {
  return {
    statusCode: 400,
    code: err.code ?? 'invalid_request',
    field: err.field,
    message: err.message,
  };
}

export function parseAskRequest(body: unknown, options: ParseAskOptions = {}): AskRequest {
  if (!body || typeof body !== 'object') {
    throw new AskRequestValidationError('body', 'request body must be a JSON object');
  }
  const b = body as Record<string, unknown>;
  const question = b['question'];
  if (typeof question !== 'string' || question.trim().length === 0) {
    throw new AskRequestValidationError(
      'question',
      'question is required and must be a non-empty string',
    );
  }
  if (question.length > 4000) {
    throw new AskRequestValidationError('question', 'question must not exceed 4000 characters');
  }

  const out: AskRequest = { question };

  if (b['topK'] !== undefined) {
    const topK = b['topK'];
    if (typeof topK !== 'number' || !Number.isInteger(topK) || topK < 1 || topK > 50) {
      throw new AskRequestValidationError('topK', 'topK must be an integer between 1 and 50');
    }
    out.topK = topK;
  }

  if (b['threadId'] !== undefined) {
    if (typeof b['threadId'] !== 'string' || (b['threadId'] as string).length === 0) {
      throw new AskRequestValidationError(
        'threadId',
        'threadId must be a non-empty string when provided',
      );
    }
    if ((b['threadId'] as string).length > 64) {
      throw new AskRequestValidationError('threadId', 'threadId must not exceed 64 characters');
    }
    out.threadId = b['threadId'] as string;
  }

  if (b['sources'] !== undefined) {
    if (!Array.isArray(b['sources']) || b['sources'].length === 0) {
      throw new AskRequestValidationError(
        'sources',
        'sources must be a non-empty array when provided',
      );
    }
    const sources = b['sources'] as unknown[];
    const known = new Set<string>(options.knownSources ?? []);
    for (const s of sources) {
      if (typeof s !== 'string' || !known.has(s)) {
        throw new AskRequestValidationError('sources', `unknown source: ${String(s)}`);
      }
    }
    out.sources = sources as AgentSource[];
  }

  if (b['picks'] !== undefined) {
    out.picks = parsePicks(b['picks'], options);
    if (out.sources !== undefined) {
      throw new AskRequestValidationError('picks', 'picks and sources cannot be combined');
    }
  }

  if (b['projectId'] !== undefined) {
    const projectId = b['projectId'];
    if (typeof projectId !== 'string' || !PROJECT_ID_PATTERN.test(projectId)) {
      throw new AskRequestValidationError('projectId', 'projectId must be a project id (UUIDv4)');
    }
    if (out.sources !== undefined) {
      throw new AskRequestValidationError(
        'projectId',
        'projectId and sources cannot be combined: a project question queries no agent',
        'project_sources_conflict',
      );
    }
    if (out.picks !== undefined) {
      throw new AskRequestValidationError(
        'picks',
        'projectId and picks cannot be combined: a project question queries no agent',
        'project_sources_conflict',
      );
    }
    out.projectId = projectId;
  }

  if (b['mode'] !== undefined) {
    const mode = b['mode'];
    if (!isAskMode(mode)) {
      throw new AskRequestValidationError('mode', 'mode must be answer or calculate');
    }
    if (mode === 'calculate') {
      if (options.calculate !== true) {
        throw new AskRequestValidationError(
          'mode',
          'mode calculate is not available on this route; use POST /api/chat/stream',
        );
      }
      if (out.projectId === undefined) {
        throw new AskRequestValidationError(
          'mode',
          'mode calculate needs a projectId: a calculation reads the documents of one project',
          'calculation_requires_project',
        );
      }
      out.mode = mode;
    }
  }

  if (b['language'] !== undefined) {
    const language = b['language'];
    if (typeof language !== 'string' || !(APP_LANGUAGES as readonly string[]).includes(language)) {
      throw new AskRequestValidationError(
        'language',
        `language must be one of ${APP_LANGUAGES.join(', ')}`,
      );
    }
    out.language = language as AppLanguage;
  }

  return out;
}

/** The checked `picks`, each once, in the order given. Messages never repeat the value. */
function parsePicks(value: unknown, options: ParseAskOptions): SourcePick[] {
  if (!Array.isArray(value) || value.length === 0) {
    throw new AskRequestValidationError('picks', 'picks must be a non-empty array when provided');
  }
  const known = new Set<unknown>(options.knownSources ?? []);
  if (options.conversationPick === true) known.add(CONVERSATION_PICK);
  if (!value.every((pick) => known.has(pick))) {
    throw new AskRequestValidationError(
      'picks',
      'picks holds a source that does not exist or cannot be picked on this route',
    );
  }
  return [...new Set(value as SourcePick[])];
}
