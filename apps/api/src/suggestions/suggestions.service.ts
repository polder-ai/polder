/**
 * The topics behind the example questions on the start screen (GET /api/suggestions): what the
 * enabled agents with the `topics` capability (ADR 0025, "Topics") say their shards are about.
 *
 *   - Per agent, the first TOPICS_READ_MAX entries (the agent sends the largest shard first) are
 *     checked with isAgentTopic. A bad one is dropped, and so is one with `{{` or `}}` in a label:
 *     the web app passes a label into a translated question, where Transloco would interpolate it
 *     again (#268, as for the product name in common/branding.ts). The log gets a count only.
 *   - What is left loses its shard key and document count, keeps `names` for APP_LANGUAGES only,
 *     and `latest` only when there is a day. A label that would show twice within a source, in
 *     any language and ignoring case, is kept once.
 *   - The result is cached per agent, never per user: SUCCESS_TTL_MS after an answer,
 *     FAILURE_TTL_MS after a failure, with one request in flight that every caller shares. The
 *     caller's `sources` pick from it on every call, so a cached answer never widens what a user
 *     sees; an agent nobody asking may search is not called at all.
 *   - The sources take turns, in registry order, up to SUGGESTION_TOPICS_MAX.
 *
 * An agent that fails, is slow, or predates the route (404) contributes nothing; nothing here
 * throws on an agent problem. A warning when an agent starts to fail, an info line when it is
 * back. Text from an agent is data and is never logged.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import {
  type AgentSource,
  type AgentTopic,
  APP_LANGUAGES,
  type AppLanguage,
  isAgentTopic,
  SUGGESTION_TOPICS_MAX,
  type SuggestionsResponse,
  type SuggestionTopic,
} from '@polder-ai/shared-types';

import { hasTemplateDelimiter } from '../common/branding';
import type { AgentConfig } from '../config/configuration';

import { SuggestionsClient, TopicsAgentError } from './suggestions.client';

/** DI token: the enabled agents with the `topics` capability (AgentConfig[]), registry order. */
export const TOPICS_AGENTS = Symbol('TOPICS_AGENTS');

/** Most entries of one agent's answer that are looked at. */
export const TOPICS_READ_MAX = 200;

/** How long an agent's topics are reused, in milliseconds. */
export const SUCCESS_TTL_MS = 60_000;

/** How long a failure is remembered, so a start screen does not wait for a dead agent each time. */
export const FAILURE_TTL_MS = 5_000;

interface CachedTopics {
  topics: readonly SuggestionTopic[];
  expiresAt: number;
}

/** A contract topic whose labels are safe to put into a translated question. */
function isUsable(value: unknown): value is AgentTopic {
  return (
    isAgentTopic(value) &&
    ![value.name, ...Object.values(value.names ?? {})].some(hasTemplateDelimiter)
  );
}

function toSuggestion(source: AgentSource, topic: AgentTopic): SuggestionTopic {
  const names: Partial<Record<AppLanguage, string>> = {};
  for (const language of APP_LANGUAGES) {
    const name = topic.names?.[language];
    if (name !== undefined) names[language] = name.trim();
  }
  return {
    source,
    name: topic.name.trim(),
    ...(Object.keys(names).length > 0 ? { names } : {}),
    ...(topic.latest === null ? {} : { latest: topic.latest }),
  };
}

/** The topics without one whose label, in some language, an earlier topic already shows. */
function withoutRepeats(topics: SuggestionTopic[]): SuggestionTopic[] {
  const seen = new Set<string>();
  return topics.filter((topic) => {
    const labels = APP_LANGUAGES.map(
      (language) =>
        `${language}:${(topic.names?.[language] ?? topic.name).normalize('NFC').toLowerCase()}`,
    );
    if (labels.some((label) => seen.has(label))) return false;
    for (const label of labels) seen.add(label);
    return true;
  });
}

/** One topic of each source, then the next of each, up to `max`. */
function takeTurns(
  perSource: readonly (readonly SuggestionTopic[])[],
  max: number,
): SuggestionTopic[] {
  const out: SuggestionTopic[] = [];
  const rounds = Math.max(0, ...perSource.map((topics) => topics.length));
  for (let round = 0; round < rounds; round += 1) {
    for (const topics of perSource) {
      const topic = topics[round];
      if (topic === undefined) continue;
      if (out.length >= max) return out;
      out.push(topic);
    }
  }
  return out;
}

@Injectable()
export class SuggestionsService {
  private readonly logger = new Logger(SuggestionsService.name);
  private readonly cache = new Map<AgentSource, CachedTopics>();
  private readonly inFlight = new Map<AgentSource, Promise<readonly SuggestionTopic[]>>();
  /** The agents whose last request failed: a change is logged once. */
  private readonly failing = new Set<AgentSource>();

  constructor(
    @Inject(TOPICS_AGENTS) private readonly agents: readonly AgentConfig[],
    private readonly client: SuggestionsClient,
  ) {}

  /** The topics of `sources`, the ones this user may search. Never throws on an agent problem. */
  async suggestions(
    sources: readonly AgentSource[],
    options: { requestId?: string } = {},
  ): Promise<SuggestionsResponse> {
    const granted = this.agents.filter((agent) => sources.includes(agent.id));
    const perSource = await Promise.all(granted.map((agent) => this.topicsOf(agent, options)));
    return { topics: takeTurns(perSource, SUGGESTION_TOPICS_MAX) };
  }

  private topicsOf(
    agent: AgentConfig,
    options: { requestId?: string },
  ): Promise<readonly SuggestionTopic[]> {
    const cached = this.cache.get(agent.id);
    if (cached && Date.now() < cached.expiresAt) return Promise.resolve(cached.topics);
    const running = this.inFlight.get(agent.id);
    if (running) return running;
    const request = this.load(agent, options).finally(() => this.inFlight.delete(agent.id));
    this.inFlight.set(agent.id, request);
    return request;
  }

  private async load(
    agent: AgentConfig,
    options: { requestId?: string },
  ): Promise<readonly SuggestionTopic[]> {
    let topics: readonly SuggestionTopic[] = [];
    let ttl = FAILURE_TTL_MS;
    try {
      topics = this.usable(agent.id, await this.client.topics(agent, options));
      ttl = SUCCESS_TTL_MS;
      if (this.failing.delete(agent.id)) this.logger.log(`topics: ${agent.id} answers again`);
    } catch (err) {
      const reason = err instanceof TopicsAgentError ? err.message : 'unexpected failure';
      if (!this.failing.has(agent.id)) this.logger.warn(`topics: ${agent.id}: ${reason}`);
      this.failing.add(agent.id);
    }
    this.cache.set(agent.id, { topics, expiresAt: Date.now() + ttl });
    return topics;
  }

  private usable(source: AgentSource, raw: unknown[]): SuggestionTopic[] {
    const read = raw.slice(0, TOPICS_READ_MAX);
    const kept = read.filter(isUsable);
    const dropped = read.length - kept.length;
    if (dropped > 0) {
      this.logger.warn(`topics: ${source}: dropped ${dropped}/${read.length} unusable topic(s)`);
    }
    return withoutRepeats(kept.map((topic) => toSuggestion(source, topic))).slice(
      0,
      SUGGESTION_TOPICS_MAX,
    );
  }
}
