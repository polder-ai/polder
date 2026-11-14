/**
 * FusionService — thin wrapper around FusionClient that adds latency
 * measurement. Kept separate from the client itself so unit tests can
 * stub the HTTP layer without going through the timing logic.
 *
 * Every request carries the configured assistant name as `persona`, so
 * fusion's prompt introduces the assistant by the name the gateway answers
 * with. Only the name: the gender never reaches fusion.
 */

import { Inject, Injectable } from '@nestjs/common';
import type { Observable } from 'rxjs';
import type {
  FusionPersona,
  FusionResponse,
  FusionStreamChunk,
  Snippet,
} from '@polder-ai/shared-types';

import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';

import { FusionClient } from './fusion.client';

export interface FusionResult {
  response: FusionResponse;
  fusionLatencyMs: number;
}

@Injectable()
export class FusionService {
  private readonly persona: FusionPersona;

  constructor(
    private readonly client: FusionClient,
    /** The validated `assistant` section; the default serves specs that build the service by hand. */
    @Inject(GATEWAY_ASSISTANT) assistant: AssistantConfig = DEFAULT_ASSISTANT,
  ) {
    this.persona = { name: assistant.name };
  }

  async synthesize(
    question: string,
    snippets: Snippet[],
    requestId?: string,
    threadSummary?: string,
  ): Promise<FusionResult> {
    const start = Date.now();
    const response = await this.client.synthesize(
      { question, snippets, threadSummary, persona: this.persona },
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
  ): Observable<FusionStreamChunk> {
    return this.client.synthesizeStream(
      { question, snippets, threadSummary, persona: this.persona },
      requestId,
      upstreamSignal,
    );
  }
}
