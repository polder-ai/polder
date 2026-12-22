/**
 * How the cow moves, as pure functions: one step of a fall or a walk, where
 * she may stand, and whether it is her bedtime. CowComponent keeps the state
 * and the clock. Lengths are CSS pixels from the top left corner of the page
 * area she moves in; times are seconds.
 */

/** Her size on screen. */
export const COW_WIDTH = 104;
export const COW_HEIGHT = 74;

/** How far her hooves stand over the edge below her, so she stands on it and not above it. */
const HOOF_OVERLAP = 3;
/** The space between her usual spot and the right edge of the composer. */
const HOME_MARGIN = 24;

const GRAVITY = 2200;
const BOUNCE = 0.32;
/** Slower than this at the edge, she lands instead of bouncing. */
const LANDING_SPEED = 260;
/** Dropped beside the composer, she drifts back over it at this speed while she falls. */
const DRIFT_SPEED = 1400;
const WALK_SPEED = 95;
export const LEAVE_SPEED = 260;
/** The fastest sideways throw. */
export const MAX_THROW = 700;

/** Where she can stand: `floor` is her `y`, and `min` to `max` are the values of her `x`. */
export interface Ground {
  floor: number;
  min: number;
  max: number;
  home: number;
}

type Box = Pick<DOMRect, 'top' | 'left' | 'right' | 'height'>;

/**
 * The ground on top of `boxes` (the parts of the composer area), seen from
 * `area`. She stands on the highest one, so on an upload chip or a notice when
 * there is one, and never in front of it. Parts without a visible height (empty
 * ones, and texts for screen readers of 1 px) do not count.
 */
export function groundOf(area: Pick<DOMRect, 'top' | 'left'>, boxes: readonly Box[]): Ground {
  const solid = boxes.filter((box) => box.height > 1);
  if (solid.length === 0) return { floor: 0, min: 0, max: 0, home: 0 };
  const min = Math.min(...solid.map((box) => box.left)) - area.left;
  const right = Math.max(...solid.map((box) => box.right)) - area.left;
  const max = Math.max(min, right - COW_WIDTH);
  return {
    floor: Math.min(...solid.map((box) => box.top)) - area.top - COW_HEIGHT + HOOF_OVERLAP,
    min,
    max,
    home: Math.max(min, max - HOME_MARGIN),
  };
}

export interface Fall {
  x: number;
  y: number;
  vx: number;
  vy: number;
  landed: boolean;
}

/** One step of a fall: gravity, one or more small bounces, and back over the composer. */
export function fallStep(from: Fall, dt: number, ground: Ground): Fall {
  let { vx } = from;
  let vy = from.vy + GRAVITY * dt;
  let x = from.x + vx * dt;
  let y = from.y + vy * dt;
  if (x < ground.min || x > ground.max) {
    vx = 0;
    x = approach(x, x < ground.min ? ground.min : ground.max, DRIFT_SPEED * dt);
  }
  if (y < ground.floor) return { x, y, vx, vy, landed: false };
  y = ground.floor;
  if (vy > LANDING_SPEED) return { x, y, vx: vx * 0.5, vy: -vy * BOUNCE, landed: false };
  vy = 0;
  return { x, y, vx: 0, vy, landed: x >= ground.min && x <= ground.max };
}

/** One step of the walk to `target`; it is reached when the result equals it. */
export function walkStep(x: number, target: number, dt: number): number {
  return approach(x, target, WALK_SPEED * dt);
}

function approach(x: number, target: number, step: number): number {
  return Math.abs(target - x) <= step ? target : x + Math.sign(target - x) * step;
}

export function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

/** The widest a speech bubble gets; keep in step with `.say` in CowComponent. */
const BUBBLE_WIDTH = 200;
const BUBBLE_MARGIN = 8;

/** Which side of her the bubble lines up with, so it stays inside an area of `width`. */
export function bubbleSide(x: number, width: number): 'center' | 'left' | 'right' {
  const start = x + COW_WIDTH / 2 - BUBBLE_WIDTH / 2;
  if (start >= BUBBLE_MARGIN && start + BUBBLE_WIDTH <= width - BUBBLE_MARGIN) return 'center';
  return x + BUBBLE_WIDTH <= width - BUBBLE_MARGIN ? 'left' : 'right';
}

/** She sleeps from 23:00 to 06:00 (local hour, 0 to 23). */
export function isBedtime(hour: number): boolean {
  return hour >= 23 || hour < 6;
}
