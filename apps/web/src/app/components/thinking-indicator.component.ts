/**
 * Animated "thinking" indicator shown while an assistant message is streaming.
 *
 * Visual: a small inline-SVG sparkle that gently scale-pulses, paired with a
 * status label (translated) that rotates as the gateway emits new `phase` events.
 *
 * Accessibility:
 *   - The visible animated label is `aria-hidden="true"` (it flickers).
 *   - A stable, non-flickering label ("Composing the answer") is rendered
 *     inside an `aria-live="polite"` region so screen readers announce one
 *     stable phrase instead of every rotating token.
 *
 * A calculation (#319) has its own phases; while documents are read, the label
 * counts them from `progress` ("7 of 13 read"). While a question waits for the
 * chat's files (`waiting`, #413) both labels say "Reading the file…".
 *
 * An agent without a label of its own (any agent beyond the built-in ones,
 * ADR 0025) gets the generic "Searching {source}..." labels, with the
 * source named by its display name from the registry (AGENT_REGISTRY).
 *
 * If `phase` doesn't change for 5s while `active`, a subtle dot-rotation
 * variant of the current label is cycled (".", "..", "...") to convey
 * liveness without hard flicker.
 */

import { Component, computed, effect, inject, input, linkedSignal } from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { AgentPhaseStep, StreamPhase } from '@polder-ai/shared-types';

import { LanguageService } from '../i18n/language.service';
import { AGENT_REGISTRY, sourceNameText } from '../services/access.util';

/** Translation key of the label of each phase that has one of its own. */
const PHASE_LABEL: Readonly<Record<string, string>> = {
  'gateway.start': 'chat.thinking.phase.gatewayStart',
  'agent.confluence.fetching': 'chat.thinking.phase.confluenceFetching',
  'agent.confluence.done': 'chat.thinking.phase.confluenceDone',
  'agent.confluence.skipped': 'chat.thinking.phase.confluenceSkipped',
  'agent.jira.fetching': 'chat.thinking.phase.jiraFetching',
  'agent.jira.done': 'chat.thinking.phase.jiraDone',
  'agent.jira.skipped': 'chat.thinking.phase.jiraSkipped',
  'agent.filesystem.fetching': 'chat.thinking.phase.filesystemFetching',
  'agent.filesystem.done': 'chat.thinking.phase.filesystemDone',
  'agent.filesystem.skipped': 'chat.thinking.phase.filesystemSkipped',
  'agent.project.fetching': 'chat.thinking.phase.projectFetching',
  'agent.project.done': 'chat.thinking.phase.projectDone',
  'agent.project.skipped': 'chat.thinking.phase.projectSkipped',
  'agent.incognito.fetching': 'chat.thinking.phase.incognitoFetching',
  'agent.incognito.done': 'chat.thinking.phase.incognitoDone',
  'agent.incognito.skipped': 'chat.thinking.phase.incognitoSkipped',
  'agent.conversation.fetching': 'chat.thinking.phase.conversationFetching',
  'agent.conversation.done': 'chat.thinking.phase.conversationDone',
  'agent.conversation.skipped': 'chat.thinking.phase.conversationSkipped',
  'fusion.start': 'chat.thinking.phase.fusionStart',
  'fusion.streaming': 'chat.thinking.phase.fusionStreaming',
  'calculation.start': 'chat.thinking.phase.calculationStart',
  'calculation.reading': 'chat.thinking.phase.calculationReading',
  'calculation.explaining': 'chat.thinking.phase.calculationExplaining',
};

/** The generic label of an agent phase without its own label, per step; `{{ source }}` names it. */
const AGENT_PHASE_LABEL: Readonly<Record<AgentPhaseStep, string>> = {
  fetching: 'chat.thinking.phase.agentFetching',
  done: 'chat.thinking.phase.agentDone',
  skipped: 'chat.thinking.phase.agentSkipped',
};

/** `agent.<source>.<step>`. */
const AGENT_PHASE = /^agent\.(.+)\.(fetching|done|skipped)$/;

/** The label while a question waits for the chat's files (#413). */
const WAITING_LABEL = 'chat.thinking.readingFile';

/** The label of `calculation.reading` when the count is known. */
const READING_PROGRESS_LABEL = 'chat.thinking.phase.calculationReadingProgress';

const FALLBACK_INITIAL_LABEL_KEY = 'chat.thinking.phase.gatewayStart';
const STALL_TIMEOUT_MS = 5000;
const DOT_VARIANT_INTERVAL_MS = 600;
/**
 * Interval for rotating through a custom `words` list when the
 * caller supplies one (e.g. the document-tools flow). Independent of the
 * stall-timer above so the rotation starts immediately, not after 5 s.
 */
const WORDS_ROTATION_INTERVAL_MS = 1400;

@Component({
  selector: 'pl-thinking-indicator',
  imports: [TranslocoPipe],
  template: `
    @if (active()) {
      <div class="thinking" data-testid="thinking">
        <span class="icon" aria-hidden="true">
          <!-- Inline lucide-style sparkle. No external icon dep. -->
          <svg
            xmlns="http://www.w3.org/2000/svg"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M12 3v3" />
            <path d="M12 18v3" />
            <path d="M5.6 5.6l2.1 2.1" />
            <path d="M16.3 16.3l2.1 2.1" />
            <path d="M3 12h3" />
            <path d="M18 12h3" />
            <path d="M5.6 18.4l2.1-2.1" />
            <path d="M16.3 7.7l2.1-2.1" />
          </svg>
        </span>
        <span class="label-rotating" aria-hidden="true">{{ visibleLabel() }}</span>
        <span class="visually-hidden" aria-live="polite" data-testid="thinking-aria">
          {{ (waiting() ? 'chat.thinking.readingFile' : 'chat.thinking.aria') | transloco }}
        </span>
      </div>
    }
  `,
  styles: [
    `
      .thinking {
        display: inline-flex;
        align-items: center;
        gap: 10px;
        padding: 10px 14px;
        color: var(--pl-fg-muted);
        font-size: 0.92rem;
      }
      .icon {
        width: 16px;
        height: 16px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        color: var(--pl-accent-green);
        animation: pl-pulse 1200ms ease-in-out infinite;
      }
      .icon svg {
        width: 100%;
        height: 100%;
      }
      .label-rotating {
        opacity: 1;
        animation: pl-fade 240ms ease-out;
      }
      @keyframes pl-pulse {
        0%,
        100% {
          transform: scale(1);
          opacity: 0.85;
        }
        50% {
          transform: scale(1.18);
          opacity: 1;
        }
      }
      @keyframes pl-fade {
        from {
          opacity: 0;
        }
        to {
          opacity: 1;
        }
      }
      @media (prefers-reduced-motion: reduce) {
        .icon {
          animation-duration: 2400ms;
        }
        .label-rotating {
          animation: none;
        }
      }
      .visually-hidden {
        position: absolute;
        width: 1px;
        height: 1px;
        padding: 0;
        margin: -1px;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
        border: 0;
      }
    `,
  ],
})
export class ThinkingIndicatorComponent {
  /** Current StreamPhase from the gateway. `null` -> use fallback initial label. */
  readonly phase = input<StreamPhase | null>(null);
  /**
   * Documents a calculation has read so far (ChatService.progress), shown with
   * the `calculation.reading` phase; null shows the phase's plain label.
   */
  readonly progress = input<{ done: number; total: number } | null>(null);
  /** Whether this indicator should render at all (typically chat.streaming()). */
  readonly active = input<boolean>(false);
  /**
   * The question waits for the chat's files before it is sent (#413): "Reading the file…"
   * instead of the phase's label.
   */
  readonly waiting = input<boolean>(false);
  /**
   * Optional list of words to rotate through, replacing the
   * phase-driven label entirely. Used by the document-tools flow which has
   * its own non-StreamPhase progression ("Reading document…", "Analyzing
   * tables…", "Detecting countries…"), already translated. When `null` or empty, the existing
   * phase-driven label is used.
   */
  readonly words = input<string[] | null>(null);

  /**
   * Internal: dot-variant suffix while a phase is stalled — 0 (none), then
   * cycling 1..3. Linked to the phase and the active flag, so every new
   * phase, and every fresh activation, starts again without dots.
   */
  private readonly dotVariant = linkedSignal({
    source: () => [this.phase(), this.active(), this.progress(), this.waiting()],
    computation: () => 0,
  });
  /**
   * Internal: index into the `words` rotation when supplied. Starts over
   * whenever the list or the active flag changes.
   */
  private readonly wordsIndex = linkedSignal({
    source: () => [this.words(), this.active()],
    computation: () => 0,
  });

  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly agents = inject(AGENT_REGISTRY);

  readonly baseLabel = computed<string>(() => {
    // Read the language so the label follows a language switch.
    this.language.lang();
    const fallback = this.i18n.translate(FALLBACK_INITIAL_LABEL_KEY);
    // When an explicit `words` list is supplied, rotate through it
    // and ignore the phase-driven mapping entirely.
    const w = this.words();
    if (w && w.length > 0) {
      const i = this.wordsIndex() % w.length;
      return w[i] ?? fallback;
    }
    if (this.waiting()) {
      return this.i18n.translate(WAITING_LABEL);
    }
    const p = this.phase();
    const progress = this.progress();
    if (p === 'calculation.reading' && progress) {
      return this.i18n.translate(READING_PROGRESS_LABEL, {
        done: progress.done,
        total: progress.total,
      });
    }
    const own = p ? PHASE_LABEL[p] : undefined;
    if (own) {
      return this.i18n.translate(own);
    }
    const agent = p ? AGENT_PHASE.exec(p) : null;
    if (agent) {
      const [, source = '', step = 'fetching'] = agent;
      const name = sourceNameText((k) => this.i18n.translate(k), source, this.agents());
      return this.i18n.translate(AGENT_PHASE_LABEL[step as AgentPhaseStep], { source: name });
    }
    return fallback;
  });

  /**
   * Visible label = base label, with the trailing ellipsis substituted by
   * a 1/2/3-dot variant if the phase has stalled. If the base label has no
   * trailing dots, we don't append any.
   */
  readonly visibleLabel = computed<string>(() => {
    const base = this.baseLabel();
    const variant = this.dotVariant();
    if (variant === 0) {
      return base;
    }
    if (!base.endsWith('...')) {
      return base;
    }
    const stripped = base.slice(0, -3);
    const dots = '.'.repeat(variant);
    return `${stripped}${dots}`;
  });

  constructor() {
    // Stall detection: once a phase has lasted STALL_TIMEOUT_MS, cycle the
    // dots. Re-armed for every phase; the cleanup (next phase, deactivation
    // or destroy) stops both timers.
    effect((onCleanup) => {
      this.phase();
      if (!this.active()) {
        return;
      }
      let dotInterval: ReturnType<typeof setInterval> | undefined;
      const stallTimer = setTimeout(() => {
        dotInterval = setInterval(() => {
          this.dotVariant.update((v) => (v >= 3 ? 1 : v + 1));
        }, DOT_VARIANT_INTERVAL_MS);
      }, STALL_TIMEOUT_MS);
      onCleanup(() => {
        clearTimeout(stallTimer);
        clearInterval(dotInterval);
      });
    });

    // Rotate the explicit `words` list while active.
    effect((onCleanup) => {
      const w = this.words();
      if (!this.active() || !w || w.length < 2) {
        return;
      }
      const rotation = setInterval(() => {
        this.wordsIndex.update((n) => n + 1);
      }, WORDS_ROTATION_INTERVAL_MS);
      onCleanup(() => clearInterval(rotation));
    });
  }
}
