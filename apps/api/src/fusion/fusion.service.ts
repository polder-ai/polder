/**
 * FusionService — thin wrapper around FusionClient that adds latency
 * measurement. Kept separate from the client itself so unit tests can
 * stub the HTTP layer without going through the timing logic.
 *
 * Every request carries the effective assistant name (runtime setting ??
 * polder.yaml, read per request) as `persona`, so fusion's prompt introduces
 * the assistant by the name the gateway answers with. Only the name: the
 * gender never reaches fusion.
 *
 * While an admin has saved a language in the runtime settings (read per
 * request), every request carries it as `language`, so fusion's prompt,
 * abstain answer and uncited check follow the language the gateway answers
 * in. Without a saved language the field is left out (JSON.stringify drops
 * undefined) and fusion keeps its configured language, `fusion.language`
 * included.
 *
 * `inventory` asks fusion to skip its relevance gate for a question about a
 * project's documents as a whole (#455). It is sent only when true, so every
 * other request stays as it was.
 *
 * With sign-in, a user has at most `maxQuestionsPerUser` questions at fusion at once
 * (user-share.ts); the next one fails with FusionBusyError, as when fusion's queue is full.
 */

import { Inject, Injectable, Optional } from '@nestjs/common';
import { defer, finalize, type Observable } from 'rxjs';
import type {
  FusionPersona,
  FusionResponse,
  FusionStreamChunk,
  Snippet,
} from '@polder-ai/shared-types';

import { type Language, SAVED_LANGUAGE } from '../common/answer-texts';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';
import { readSetting, type SettingSource } from '../common/setting-source';
import type { FusionConfig } from '../config/configuration';

import { FusionClient } from './fusion.client';
import { FUSION_CONFIG } from './fusion.tokens';
import { UserShare } from './user-share';

/** `{ inventory: true }` when set, else nothing: the field is left out of the request. */
function inventoryFlag(inventory: boolean | undefined): { inventory?: true } {
  return inventory === true ? { inventory: true } : {};
}

export interface FusionResult {
  response: FusionResponse;
  fusionLatencyMs: number;
}

@Injectable()
export class FusionService {
  private readonly share: UserShare;

  constructor(
    private readonly client: FusionClient,
    /** The effective assistant, read per request; the default serves hand-built specs. */
    @Inject(GATEWAY_ASSISTANT)
    private readonly assistant: SettingSource<AssistantConfig> = DEFAULT_ASSISTANT,
    /** The saved language, read per request; undefined while polder.yaml applies. */
    @Inject(SAVED_LANGUAGE)
    private readonly savedLanguage: () => Language | undefined = () => undefined,
    /** Absent in hand-built specs, which then have no bound per user. */
    @Optional()
    @Inject(FUSION_CONFIG)
    config?: Pick<FusionConfig, 'maxQuestionsPerUser'>,
  ) {
    this.share = new UserShare(config?.maxQuestionsPerUser);
  }

  /** The persona of this request: the assistant's name as it is now. */
  private persona(): FusionPersona {
    return { name: readSetting(this.assistant).name };
  }

  async synthesize(
    question: string,
    snippets: Snippet[],
    requestId?: string,
    threadSummary?: string,
    inventory?: boolean,
    userId?: string,
  ): Promise<FusionResult> {
    const release = this.share.take(userId);
    const start = Date.now();
    try {
      const response = await this.client.synthesize(
        {
          question,
          snippets,
          threadSummary,
          persona: this.persona(),
          language: this.savedLanguage(),
          ...inventoryFlag(inventory),
        },
        requestId,
      );
      return { response, fusionLatencyMs: Date.now() - start };
    } finally {
      release();
    }
  }

  /** Streaming counterpart used by the chat SSE flow. */
  synthesizeStream(
    question: string,
    snippets: Snippet[],
    requestId?: string,
    threadSummary?: string,
    upstreamSignal?: AbortSignal,
    inventory?: boolean,
    userId?: string,
  ): Observable<FusionStreamChunk> {
    const answer = this.client.synthesizeStream(
      {
        question,
        snippets,
        threadSummary,
        persona: this.persona(),
        language: this.savedLanguage(),
        ...inventoryFlag(inventory),
      },
      requestId,
      upstreamSignal,
    );
    // The client sends nothing before the subscription, so a refused question never leaves. The
    // place is free again when the stream ends, fails, or the reader goes away.
    return defer(() => {
      const release = this.share.take(userId);
      return answer.pipe(finalize(release));
    });
  }
}
