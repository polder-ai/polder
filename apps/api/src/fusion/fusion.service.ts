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
 */

import { Inject, Injectable } from '@nestjs/common';
import type { Observable } from 'rxjs';
import type {
  FusionPersona,
  FusionResponse,
  FusionStreamChunk,
  Snippet,
} from '@polder-ai/shared-types';

import { type Language, SAVED_LANGUAGE } from '../common/answer-texts';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';
import { readSetting, type SettingSource } from '../common/setting-source';

import { FusionClient } from './fusion.client';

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
  constructor(
    private readonly client: FusionClient,
    /** The effective assistant, read per request; the default serves hand-built specs. */
    @Inject(GATEWAY_ASSISTANT)
    private readonly assistant: SettingSource<AssistantConfig> = DEFAULT_ASSISTANT,
    /** The saved language, read per request; undefined while polder.yaml applies. */
    @Inject(SAVED_LANGUAGE)
    private readonly savedLanguage: () => Language | undefined = () => undefined,
  ) {}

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
  ): Promise<FusionResult> {
    const start = Date.now();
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
  }

  /** Streaming counterpart used by the chat SSE flow. */
  synthesizeStream(
    question: string,
    snippets: Snippet[],
    requestId?: string,
    threadSummary?: string,
    upstreamSignal?: AbortSignal,
    inventory?: boolean,
  ): Observable<FusionStreamChunk> {
    return this.client.synthesizeStream(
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
  }
}
