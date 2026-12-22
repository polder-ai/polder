/**
 * The topics the example questions on the start screen can be about
 * (`GET /api/suggestions`), for the signed-in user.
 *
 * Nothing known means no topics: while they load, after a failed call and
 * from a gateway without the route the list is empty, and the start screen
 * then shows no example questions. A failure is never shown to the user.
 *
 * Loaded once, when the start screen first asks for them and it is known who
 * the user is and what they may search. Loaded again:
 *   - when the signed-in user or the effective access changes. The topics of
 *     the previous user go at once, before the new ones arrive;
 *   - when the gateway comes back after an outage (it may have other sources);
 *   - when an empty chat opens (`refreshIfStale`) and the last load failed or
 *     is older than SUGGESTIONS_STALE_MS. The known topics stay meanwhile.
 *
 * The labels come from the sources, so they are data: checked here again, and
 * only ever shown as text.
 */

import { Service, computed, inject } from '@angular/core';
import { rxResource } from '@angular/core/rxjs-interop';
import {
  AGENT_TOPIC_NAME_MAX,
  SUGGESTION_TOPICS_MAX,
  type SuggestionTopic,
} from '@polder-ai/shared-types';
import { catchError, map, of, tap } from 'rxjs';

import { AVAILABLE_LANGS } from '../i18n/i18n.config';
import { CURRENT_ACCESS } from './access.util';
import { ApiService } from './api.service';
import { AuthService } from './auth.service';
import { onGatewayReconnect } from './gateway-reconnect.util';

/** Topics older than this load again when an empty chat opens. */
export const SUGGESTIONS_STALE_MS = 5 * 60_000;

const NO_TOPICS: readonly SuggestionTopic[] = [];

@Service()
export class SuggestionsService {
  private readonly api = inject(ApiService);
  private readonly auth = inject(AuthService);
  private readonly access = inject(CURRENT_ACCESS);
  /** When the last load succeeded (epoch ms); null before that and after a failure. */
  private loadedAt: number | null = null;

  /**
   * Whose topics these are: the user and what they may search. Undefined while
   * that is not known yet, or while a sign-in is needed: nothing is asked then.
   */
  private readonly audience = computed<string | undefined>(() => {
    const access = this.access();
    const user = this.auth.user();
    if (access === undefined || this.auth.loading() || (this.auth.enabled() && !user)) {
      return undefined;
    }
    return JSON.stringify([
      user?.sub ?? null,
      access && [access.basis, access.roles.map((r) => r.id), access.sources, access.features],
    ]);
  });

  private readonly loaded = rxResource({
    params: () => this.audience(),
    stream: () =>
      this.api.getSuggestions().pipe(
        map(topicsOf),
        tap(() => (this.loadedAt = Date.now())),
        catchError(() => {
          this.loadedAt = null;
          console.warn('[suggestions] call failed, no example questions');
          return of(NO_TOPICS);
        }),
      ),
    defaultValue: NO_TOPICS,
  });

  readonly topics = computed<readonly SuggestionTopic[]>(() =>
    this.loaded.hasValue() ? this.loaded.value() : NO_TOPICS,
  );

  constructor() {
    onGatewayReconnect(() => this.loaded.reload());
  }

  /** An empty chat opened: loads the topics again when they are old or never arrived. */
  refreshIfStale(): void {
    if (this.loadedAt === null || Date.now() - this.loadedAt > SUGGESTIONS_STALE_MS) {
      // Does nothing while a load is in flight or before the user is known.
      this.loaded.reload();
    }
  }
}

/** The usable topics of an answer; anything malformed is left out. */
export function topicsOf(raw: unknown): readonly SuggestionTopic[] {
  const topics = isRecord(raw) ? raw['topics'] : null;
  return Array.isArray(topics)
    ? topics.flatMap((t) => topicOf(t) ?? []).slice(0, SUGGESTION_TOPICS_MAX)
    : NO_TOPICS;
}

function topicOf(raw: unknown): SuggestionTopic | null {
  if (!isRecord(raw)) return null;
  const { source, name, names, latest } = raw;
  if (typeof source !== 'string' || source === '' || !isLabel(name)) return null;
  const translated: SuggestionTopic['names'] = {};
  if (isRecord(names)) {
    for (const lang of AVAILABLE_LANGS) {
      const label = names[lang];
      if (isLabel(label)) translated[lang] = label;
    }
  }
  return {
    source,
    name,
    names: translated,
    ...(typeof latest === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(latest) ? { latest } : {}),
  };
}

function isLabel(value: unknown): value is string {
  return typeof value === 'string' && value.trim() !== '' && value.length <= AGENT_TOPIC_NAME_MAX;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
