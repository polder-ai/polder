/**
 * The cow on the composer of a new, empty chat: our mascot, the Holstein of
 * the logo. Decoration only.
 *
 * What she does:
 *   - at rest: now and then a short burst (blink, tail, ear, graze) with
 *     stillness in between. She looks down while the user types (`look()`);
 *   - click: a hop and a speech bubble. Drag: she is lifted, falls with a small
 *     bounce, and walks back to her spot on the right;
 *   - she sleeps after two quiet minutes, and from 23:00 to 06:00 at once. A
 *     click or typing wakes her;
 *   - `presence` `leaving` (the first question was sent): she walks to the right
 *     edge of the composer, hops off it and fades. `away` (another chat was opened): she is gone at once.
 *
 * Colors: the one exception to "components only use tokens" (tokens.css). Her
 * white, ink, pink, sand and yellow are fixed on purpose: she looks the same in
 * both themes and for every brand (docs/brand/README.md). The ink outline makes
 * her visible on light, her white coat on dark. Only her bubble uses tokens.
 *
 * Placement: the host covers the page area it is placed in, clips there (so
 * walking off never causes a horizontal scroll), and lets every pointer event
 * through; only her body takes them. She stands on the highest visible part of
 * `ground`, the composer area, so on top of an upload chip and never in front
 * of it. The start screen keeps the room above it free. The position is written
 * straight to the element: a signal per frame would run change detection for
 * nothing.
 *
 * Dragging uses pointer events with capture, not HTML drag and drop, so files
 * dropped on the composer still arrive there.
 *
 * Accessibility: hidden from assistive technology and without a tab stop, as
 * she offers nothing one could miss; the start screen has the button that hides
 * her. With `prefers-reduced-motion` she stands still: a click only gives the
 * bubble, a drop puts her straight home, and sending a question hides her.
 *
 * Frames are requested only while she falls or walks. A hidden tab and the end
 * of the component stop every timer, frame and listener.
 */

import {
  Component,
  DOCUMENT,
  DestroyRef,
  ElementRef,
  afterRenderEffect,
  effect,
  inject,
  input,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import {
  COW_WIDTH,
  type Fall,
  type Ground,
  type Leave,
  MAX_THROW,
  bubbleSide,
  clamp,
  fallStep,
  groundOf,
  isBedtime,
  leaveStep,
  walkStep,
} from './cow-physics.util';

/** `here` in an empty chat, `leaving` when its first question was sent, else `away`. */
export type CowPresence = 'here' | 'leaving' | 'away';

type Mode = 'gone' | 'rest' | 'sleep' | 'drag' | 'fall' | 'walk' | 'leave';
type Burst = 'blink' | 'wag' | 'flick' | 'graze';
type Pose = Burst | 'still' | 'look' | 'hop' | 'drag' | 'walk' | 'sleep';
type TimerName = 'idle' | 'pose' | 'home' | 'nap' | 'say';

/** The bursts at rest and how long each takes (ms); a blink is the most common. */
const BURSTS: readonly (readonly [Burst, number])[] = [
  ['blink', 150],
  ['blink', 150],
  ['wag', 2100],
  ['flick', 800],
  ['graze', 2200],
];
/** Stillness between two bursts: this long, plus up to IDLE_EXTRA_MS. */
const IDLE_MS = 2600;
const IDLE_EXTRA_MS = 3500;
export const NAP_MS = 120_000;
const LOOK_MS = 1200;
const HOP_MS = 480;
/** The wait before she walks home, after a hop and after a landing. */
const HOME_AFTER_HOP_MS = 900;
const HOME_AFTER_FALL_MS = 500;
/** Moving the pointer less than this (px) is a click, not a drag. */
export const DRAG_THRESHOLD = 5;
/** Held still for this long (ms) before letting go, she drops straight down. */
const THROW_WINDOW_MS = 100;
/** The longest step of the simulation (s), e.g. after a slow frame. */
const MAX_STEP = 0.032;

interface Line {
  key: string;
  /** How long the bubble stays, long enough to read it. */
  ms: number;
}

/** What she says, one line per click, in turn. The tips are about ChatInputComponent. */
export const COW_LINES: readonly Line[] = [
  { key: 'chat.start.mascot.says.moo', ms: 1600 },
  { key: 'chat.start.mascot.says.tipNewLine', ms: 4500 },
  { key: 'chat.start.mascot.says.mooing', ms: 2200 },
  { key: 'chat.start.mascot.says.tipStop', ms: 6000 },
  { key: 'chat.start.mascot.says.grazing', ms: 2600 },
];
const AWAKE: Line = { key: 'chat.start.mascot.says.awake', ms: 2000 };

/** A pointer that is down on her: a click until it has moved DRAG_THRESHOLD. */
interface Grip {
  pointer: number;
  body: Element;
  moved: boolean;
  /** Where the pointer went down, and where she was then. */
  startX: number;
  startY: number;
  cowX: number;
  cowY: number;
  /** The last move, for the speed of the throw. */
  lastX: number;
  lastTime: number;
  speed: number;
}

@Component({
  selector: 'pl-cow',
  imports: [TranslocoPipe],
  host: { 'aria-hidden': 'true', '(document:visibilitychange)': 'onVisibilityChange()' },
  template: `
    @if (visible()) {
      <div #cow class="cow" data-testid="cow" [attr.data-pose]="pose()" [class.flip]="facingLeft()">
        @if (line(); as key) {
          <div class="say" data-testid="cow-says" [attr.data-side]="side()">
            {{ key | transloco }}
          </div>
        }
        <svg viewBox="0 0 120 84" focusable="false">
          <defs>
            <clipPath id="pl-cow-coat">
              <rect x="16" y="20" width="66" height="37" rx="15" />
            </clipPath>
            <clipPath id="pl-cow-face">
              <rect x="74" y="7" width="29" height="33" rx="12" />
            </clipPath>
          </defs>
          <!-- mousedown: petting her must not take the focus from the text field. -->
          <g
            class="body"
            data-testid="cow-body"
            stroke-linecap="round"
            (pointerdown)="onPointerDown($event)"
            (mousedown)="$event.preventDefault()"
          >
            <g class="tail">
              <path d="M20 28q-12 7-9 25" fill="none" stroke="#1e3d31" stroke-width="5.5" />
              <path d="M20 28q-12 7-9 25" fill="none" stroke="#fff" stroke-width="2.6" />
              <ellipse
                cx="11"
                cy="55"
                rx="3.8"
                ry="5.8"
                fill="#4d6158"
                stroke="#1e3d31"
                stroke-width="1.5"
              />
            </g>
            @for (leg of legs; track leg.x) {
              <g class="leg" [class.odd]="leg.odd" [style.transform-origin]="leg.x + 4 + 'px 52px'">
                <rect
                  [attr.x]="leg.x"
                  y="48"
                  width="9"
                  height="33"
                  rx="4"
                  [attr.fill]="leg.fill"
                  stroke="#1e3d31"
                  stroke-width="2"
                />
                <path [attr.d]="leg.hoof" fill="#4d6158" />
              </g>
            }
            <ellipse
              cx="50"
              cy="57"
              rx="8"
              ry="6"
              fill="#f3c6c6"
              stroke="#1e3d31"
              stroke-width="2"
            />
            <rect x="16" y="20" width="66" height="37" rx="15" fill="#fff" />
            <g clip-path="url(#pl-cow-coat)" fill="#1e3d31">
              <path d="M24 16h22q6 12-3 20t-17 1-8-13z" />
              <path d="M52 44q10-9 18-2t3 20H54q-8-9-2-18z" />
              <path d="M14 48q9-3 11 5t-6 8z" />
            </g>
            <rect
              x="16"
              y="20"
              width="66"
              height="37"
              rx="15"
              fill="none"
              stroke="#1e3d31"
              stroke-width="2.2"
            />
            <g class="head">
              <path
                d="M81 9q-5-3-3-8M96 9q5-3 3-8"
                fill="none"
                stroke="#1e3d31"
                stroke-width="5.6"
              />
              <path d="M81 9q-5-3-3-8M96 9q5-3 3-8" fill="none" stroke="#f3e3b5" stroke-width="3" />
              <g class="ear" stroke="#1e3d31">
                <ellipse
                  cx="71"
                  cy="15"
                  rx="8"
                  ry="4.5"
                  transform="rotate(14 71 15)"
                  fill="#fff"
                  stroke-width="2"
                />
                <rect x="65" y="17" width="6" height="7" rx="1.5" fill="#f3d36b" />
              </g>
              <ellipse
                cx="106"
                cy="14"
                rx="7"
                ry="4"
                transform="rotate(-14 106 14)"
                fill="#fff"
                stroke="#1e3d31"
                stroke-width="2"
              />
              <rect x="74" y="7" width="29" height="33" rx="12" fill="#fff" />
              <path clip-path="url(#pl-cow-face)" d="M72 4h14q4 12-1 22l-13 2z" fill="#1e3d31" />
              <rect
                x="74"
                y="7"
                width="29"
                height="33"
                rx="12"
                fill="none"
                stroke="#1e3d31"
                stroke-width="2.2"
              />
              <g class="eyes" fill="#1e3d31">
                <circle cx="82" cy="20" r="3.6" fill="#fff" />
                <circle cx="83" cy="20" r="2" />
                <circle cx="96" cy="20" r="2.6" />
              </g>
              <rect
                x="75"
                y="27"
                width="31"
                height="16"
                rx="8"
                fill="#f3c6c6"
                stroke="#1e3d31"
                stroke-width="2.2"
              />
              <ellipse cx="85" cy="34" rx="1.8" ry="2.4" fill="#1e3d31" />
              <ellipse cx="97" cy="34" rx="1.8" ry="2.4" fill="#1e3d31" />
            </g>
          </g>
        </svg>
      </div>
    }
  `,
  styles: [
    `
      /* Above the page, below every menu (20), the drawer and the dialogs. */
      :host {
        position: absolute;
        inset: 0;
        z-index: 1;
        overflow: hidden;
        pointer-events: none;
      }
      /* COW_WIDTH and COW_HEIGHT in cow-physics.util.ts. */
      .cow {
        position: absolute;
        top: 0;
        left: 0;
        width: 104px;
        height: 74px;
      }
      svg {
        display: block;
        width: 100%;
        height: 100%;
        overflow: visible;
      }
      .flip svg {
        transform: scaleX(-1);
      }
      .body {
        pointer-events: auto;
        cursor: grab;
        touch-action: none;
        user-select: none;
        -webkit-user-select: none;
        transition: transform 0.35s;
      }
      svg g {
        transform-box: view-box;
      }
      .tail {
        transform-origin: 20px 28px;
      }
      .leg {
        transition: transform 0.25s;
      }
      .head {
        transform-origin: 80px 34px;
        transition: transform 0.35s;
      }
      .ear {
        transform-origin: 78px 14px;
      }
      .eyes {
        transform-origin: 0 20px;
        transition: transform 0.12s;
      }

      [data-pose='blink'] .eyes,
      [data-pose='sleep'] .eyes {
        transform: scaleY(0.12);
      }
      [data-pose='wag'] .tail {
        animation: pl-cow-wag 0.5s 4 alternate ease-in-out;
      }
      [data-pose='flick'] .ear {
        animation: pl-cow-wag 0.18s 4 alternate;
      }
      [data-pose='graze'] .head {
        transform: translate(2px, 12px) rotate(22deg);
      }
      [data-pose='look'] .head {
        transform: translate(0, 5px) rotate(12deg);
      }
      [data-pose='hop'] .body {
        animation: pl-cow-hop 0.45s ease-out;
      }
      [data-pose='walk'] .leg {
        animation: pl-cow-step 0.4s infinite alternate-reverse ease-in-out;
      }
      [data-pose='walk'] .leg.odd {
        animation-direction: alternate;
      }
      [data-pose='drag'] .body {
        cursor: grabbing;
      }
      [data-pose='drag'] .leg {
        animation: pl-cow-step 0.7s infinite alternate-reverse ease-in-out;
      }
      [data-pose='drag'] .leg.odd {
        animation-duration: 0.55s;
        animation-direction: alternate;
      }
      [data-pose='drag'] .tail {
        transform: rotate(-18deg);
      }
      [data-pose='drag'] .head {
        transform: rotate(-8deg);
      }
      [data-pose='sleep'] .body {
        transform: translateY(17px);
      }
      [data-pose='sleep'] .leg {
        transform: scaleY(0.12);
      }
      [data-pose='sleep'] .head {
        transform: translate(1px, 9px) rotate(10deg);
      }
      @keyframes pl-cow-wag {
        from {
          transform: rotate(-7deg);
        }
        to {
          transform: rotate(20deg);
        }
      }
      @keyframes pl-cow-step {
        from {
          transform: rotate(-20deg);
        }
        to {
          transform: rotate(20deg);
        }
      }
      @keyframes pl-cow-hop {
        40% {
          transform: translateY(-18px);
        }
      }

      /* 200px: BUBBLE_WIDTH in cow-physics.util.ts, which picks the side. */
      .say {
        position: absolute;
        bottom: 80px;
        width: max-content;
        max-width: 200px;
        padding: 5px 11px;
        border-radius: 12px;
        background: var(--pl-fg);
        color: var(--pl-bg);
        font-size: 0.875rem;
        font-weight: 500;
        line-height: 1.35;
        text-align: center;
      }
      .say[data-side='center'] {
        left: 50%;
        transform: translateX(-50%);
      }
      .say[data-side='left'] {
        left: 0;
      }
      .say[data-side='right'] {
        right: 0;
      }

      @media (prefers-reduced-motion: reduce) {
        .cow * {
          animation: none !important;
          transition: none !important;
        }
      }
    `,
  ],
})
export class CowComponent {
  readonly presence = input<CowPresence>('here');
  /** The composer area she stands on. It must be inside the page area the host covers. */
  readonly ground = input.required<HTMLElement>();

  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  private readonly document = inject(DOCUMENT);
  private readonly element = viewChild<ElementRef<HTMLElement>>('cow');

  protected readonly visible = signal<boolean>(false);
  protected readonly pose = signal<Pose>('still');
  protected readonly facingLeft = signal<boolean>(false);
  /** Translation key of what she says now; the pipe follows a language switch. */
  protected readonly line = signal<string | null>(null);
  protected readonly side = signal<'center' | 'left' | 'right'>('center');

  /** Far legs first (grayer), so the near ones are drawn over them. */
  protected readonly legs = [
    { x: 36, odd: false, fill: '#dbe5de' },
    { x: 70, odd: false, fill: '#dbe5de' },
    { x: 24, odd: true, fill: '#fff' },
    { x: 58, odd: true, fill: '#fff' },
  ].map((leg) => ({
    ...leg,
    hoof: `M${leg.x + 1} 75h7v3a2.5 2.5 0 0 1-2.5 2.5h-2a2.5 2.5 0 0 1-2.5-2.5z`,
  }));

  private mode: Mode = 'gone';
  private x = 0;
  private y = 0;
  private fall: Fall = { x: 0, y: 0, vx: 0, vy: 0, landed: false };
  private off: Leave = { x: 0, y: 0, off: null, opacity: 1 };
  private at: Ground = { floor: 0, min: 0, max: 0, home: 0 };
  private grip: Grip | null = null;
  private clicks = 0;
  private frame: number | null = null;
  private lastFrame: number | null = null;
  private readonly timers = new Map<TimerName, ReturnType<typeof setTimeout>>();
  private resizes: ResizeObserver | null = null;

  constructor() {
    effect(() => {
      const presence = this.presence();
      untracked(() => {
        if (presence === 'here') {
          this.appear();
        } else if (presence === 'leaving') {
          this.leave();
        } else if (this.mode !== 'leave') {
          // Already walking off (a short answer was ready first): she finishes that.
          this.disappear();
        }
      });
    });
    // Her element is there (again): put her in place before the first paint, and keep her there
    // when the window, the composer or what is above it changes size.
    afterRenderEffect(() => {
      const element = this.element();
      const ground = this.ground();
      untracked(() => {
        this.resizes?.disconnect();
        this.resizes = null;
        if (!element) return;
        this.stand();
        if (typeof ResizeObserver === 'function') {
          this.resizes = new ResizeObserver(() => this.stand());
          this.resizes.observe(ground);
          this.resizes.observe(this.host.nativeElement);
        }
      });
    });
    inject(DestroyRef).onDestroy(() => {
      this.halt();
      this.resizes?.disconnect();
    });
  }

  /** The user is typing: she looks at the text field, and wakes up for it. */
  look(): void {
    if (this.mode === 'sleep') this.rest();
    if (this.mode !== 'rest') return;
    if (this.reducedMotion()) {
      this.later('nap', NAP_MS, () => this.sleep());
      return;
    }
    this.cancel('idle');
    this.pose.set('look');
    this.later('pose', LOOK_MS, () => this.rest());
  }

  /* ------------------------------------------------------- coming and going */

  private appear(): void {
    this.halt();
    this.mode = 'rest';
    this.fade(''); // A new chat can open while she is still hopping off.
    this.visible.set(true);
    this.stand();
    // In a hidden tab nothing runs; onVisibilityChange settles her when it shows.
    if (!this.document.hidden) this.settle();
  }

  private leave(): void {
    if (this.mode === 'gone' || this.mode === 'leave') return;
    this.halt();
    if (this.reducedMotion() || this.document.hidden) {
      this.disappear();
      return;
    }
    this.mode = 'leave';
    this.off = { x: this.x, y: this.y, off: null, opacity: 1 };
    this.facingLeft.set(false);
    this.pose.set('walk');
    this.run();
  }

  private disappear(): void {
    this.halt();
    this.mode = 'gone';
    this.visible.set(false);
  }

  protected onVisibilityChange(): void {
    if (this.mode === 'gone') return;
    if (!this.document.hidden) {
      this.settle();
    } else if (this.mode === 'leave') {
      this.disappear();
    } else {
      this.halt();
      this.mode = 'rest';
      this.stand();
    }
  }

  /** Stops everything that is going on: timers, frames, a drag and the bubble. */
  private halt(): void {
    this.letGo();
    this.stopFrames();
    this.cancel('idle', 'pose', 'home', 'nap', 'say');
    this.line.set(null);
    this.facingLeft.set(false);
    this.pose.set('still');
  }

  /* --------------------------------------------------------------- at rest */

  /** At rest, or asleep when it is night. */
  private settle(): void {
    this.rest();
    if (isBedtime(new Date().getHours())) this.sleep();
  }

  private rest(): void {
    this.mode = 'rest';
    this.pose.set('still');
    this.later('nap', NAP_MS, () => this.sleep());
    this.idle(0);
  }

  /** Plans the next burst: after `busy` ms (the one going on) and a stretch of stillness. */
  private idle(busy: number): void {
    if (this.reducedMotion()) return;
    this.later('idle', busy + IDLE_MS + Math.random() * IDLE_EXTRA_MS, () => {
      if (this.mode !== 'rest') return;
      const [burst, ms] = BURSTS[Math.floor(Math.random() * BURSTS.length)]!;
      this.pose.set(burst);
      this.later('pose', ms, () => this.pose.set('still'));
      this.idle(ms);
    });
  }

  private sleep(): void {
    if (this.mode !== 'rest') return;
    this.cancel('idle', 'pose', 'home', 'nap');
    this.stand();
    this.mode = 'sleep';
    this.pose.set('sleep');
  }

  private click(): void {
    if (this.mode === 'sleep') {
      this.rest();
      this.say(AWAKE);
      return;
    }
    if (this.mode !== 'rest') return;
    this.rest();
    this.say(COW_LINES[this.clicks++ % COW_LINES.length]!);
    if (this.reducedMotion()) return;
    this.cancel('idle');
    this.pose.set('hop');
    this.later('pose', HOP_MS, () => this.rest());
    this.later('home', HOME_AFTER_HOP_MS, () => this.walkHome());
  }

  private say(line: Line): void {
    this.side.set(bubbleSide(this.x, this.areaWidth()));
    this.line.set(line.key);
    this.later('say', line.ms, () => this.line.set(null));
  }

  /* -------------------------------------------------------------- dragging */

  protected onPointerDown(event: PointerEvent): void {
    if (event.button !== 0 || !event.isPrimary || this.grip || this.mode === 'leave') return;
    event.preventDefault();
    const body = event.currentTarget as Element;
    this.grip = {
      pointer: event.pointerId,
      body,
      moved: false,
      startX: event.clientX,
      startY: event.clientY,
      cowX: this.x,
      cowY: this.y,
      lastX: event.clientX,
      lastTime: event.timeStamp,
      speed: 0,
    };
    body.setPointerCapture(event.pointerId);
    // Only while a pointer is down, and outside the template: moves need no change detection.
    body.addEventListener('pointermove', this.onPointerMove);
    body.addEventListener('pointerup', this.onPointerUp);
    body.addEventListener('pointercancel', this.onPointerLost);
    body.addEventListener('lostpointercapture', this.onPointerLost);
  }

  private readonly onPointerMove = (e: Event): void => {
    const event = e as PointerEvent;
    const grip = this.grip;
    if (!grip || event.pointerId !== grip.pointer) return;
    const dx = event.clientX - grip.startX;
    const dy = event.clientY - grip.startY;
    if (!grip.moved) {
      if (Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
      grip.moved = true;
      // From here on she follows the pointer, whatever she was doing.
      grip.cowX = this.x;
      grip.cowY = this.y;
      this.stopFrames();
      this.cancel('idle', 'pose', 'home', 'nap', 'say');
      this.line.set(null);
      this.facingLeft.set(false);
      this.mode = 'drag';
      this.pose.set('drag');
      this.measure();
    }
    const seconds = Math.max(8, event.timeStamp - grip.lastTime) / 1000;
    grip.speed = 0.6 * grip.speed + (0.4 * (event.clientX - grip.lastX)) / seconds;
    grip.lastX = event.clientX;
    grip.lastTime = event.timeStamp;
    this.place(
      clamp(grip.cowX + dx, 0, Math.max(0, this.areaWidth() - COW_WIDTH)),
      clamp(grip.cowY + dy, 0, Math.max(0, this.at.floor)),
    );
  };

  private readonly onPointerUp = (e: Event): void => {
    const event = e as PointerEvent;
    const grip = this.grip;
    if (!grip || event.pointerId !== grip.pointer) return;
    this.letGo();
    if (!grip.moved) {
      this.click();
      return;
    }
    const thrown = event.timeStamp - grip.lastTime <= THROW_WINDOW_MS;
    this.drop(thrown ? clamp(grip.speed, -MAX_THROW, MAX_THROW) : 0);
  };

  /** The browser took the pointer away (a system gesture, a lost capture): not a click. */
  private readonly onPointerLost = (e: Event): void => {
    const grip = this.grip;
    if (!grip || (e as PointerEvent).pointerId !== grip.pointer) return;
    this.letGo();
    if (grip.moved) this.drop(0);
  };

  private letGo(): void {
    const body = this.grip?.body;
    this.grip = null;
    body?.removeEventListener('pointermove', this.onPointerMove);
    body?.removeEventListener('pointerup', this.onPointerUp);
    body?.removeEventListener('pointercancel', this.onPointerLost);
    body?.removeEventListener('lostpointercapture', this.onPointerLost);
  }

  private drop(speed: number): void {
    this.pose.set('still');
    if (this.reducedMotion()) {
      this.mode = 'rest';
      this.stand();
      this.rest();
      return;
    }
    this.mode = 'fall';
    this.fall = { x: this.x, y: this.y, vx: speed, vy: 0, landed: false };
    this.run();
  }

  /* --------------------------------------------------------------- walking */

  private walkHome(): void {
    if (this.mode !== 'rest') return;
    this.measure();
    if (this.x === this.at.home) return;
    this.cancel('idle', 'pose', 'nap');
    this.mode = 'walk';
    this.facingLeft.set(this.at.home < this.x);
    this.pose.set('walk');
    this.run();
  }

  private run(): void {
    this.measure();
    this.stopFrames();
    this.frame = requestAnimationFrame(this.onFrame);
  }

  private readonly onFrame = (time: number): void => {
    const dt = Math.min(MAX_STEP, this.lastFrame === null ? 0 : (time - this.lastFrame) / 1000);
    this.frame = null;
    this.lastFrame = time;
    if (this.mode === 'fall') {
      this.fall = fallStep(this.fall, dt, this.at);
      this.place(this.fall.x, this.fall.y);
      if (this.fall.landed) {
        this.rest();
        this.later('home', HOME_AFTER_FALL_MS, () => this.walkHome());
        return;
      }
    } else if (this.mode === 'walk') {
      this.place(walkStep(this.x, this.at.home, dt), this.at.floor);
      if (this.x === this.at.home) {
        this.facingLeft.set(false);
        this.rest();
        return;
      }
    } else if (this.mode === 'leave') {
      this.off = leaveStep(this.off, dt, this.at);
      this.place(this.off.x, this.off.y);
      this.fade(String(this.off.opacity));
      if (this.off.off !== null) this.pose.set('drag');
      if (this.off.opacity === 0) {
        this.disappear();
        return;
      }
    } else {
      return;
    }
    this.frame = requestAnimationFrame(this.onFrame);
  };

  private stopFrames(): void {
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    this.lastFrame = null;
  }

  /* ------------------------------------------------------------- placement */

  /**
   * Measures the ground again and, when she is not on the move, stands her on
   * it: at home, or where she landed while she still has to walk back.
   */
  private stand(): void {
    this.measure();
    if (this.mode !== 'rest' && this.mode !== 'sleep') return;
    const { home, min, max, floor } = this.at;
    this.place(this.timers.has('home') ? clamp(this.x, min, max) : home, floor);
  }

  private measure(): void {
    this.at = groundOf(
      this.host.nativeElement.getBoundingClientRect(),
      Array.from(this.ground().children, (part) => part.getBoundingClientRect()),
    );
  }

  private place(x: number, y: number): void {
    this.x = x;
    this.y = y;
    const element = this.element()?.nativeElement;
    if (element) element.style.transform = `translate(${x}px, ${y}px)`;
  }

  private fade(opacity: string): void {
    const element = this.element()?.nativeElement;
    if (element) element.style.opacity = opacity;
  }

  private areaWidth(): number {
    return this.host.nativeElement.clientWidth;
  }

  /* ---------------------------------------------------------------- timing */

  private later(name: TimerName, ms: number, run: () => void): void {
    this.cancel(name);
    this.timers.set(
      name,
      setTimeout(() => {
        this.timers.delete(name);
        run();
      }, ms),
    );
  }

  private cancel(...names: TimerName[]): void {
    for (const name of names) {
      clearTimeout(this.timers.get(name));
      this.timers.delete(name);
    }
  }

  private reducedMotion(): boolean {
    const view = this.document.defaultView;
    return (
      typeof view?.matchMedia === 'function' &&
      view.matchMedia('(prefers-reduced-motion: reduce)').matches
    );
  }
}
