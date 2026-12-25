/** The cow's movement as pure functions. */

import {
  type Fall,
  type Ground,
  type Leave,
  bubbleSide,
  fallStep,
  groundOf,
  isBedtime,
  leaveStep,
  walkStep,
} from './cow-physics.util';

const GROUND: Ground = { floor: 500, min: 100, max: 800, home: 776 };
const FRAME = 1 / 60;

function land(from: Partial<Fall>): { end: Fall; bounces: number; frames: number } {
  let fall: Fall = { x: 300, y: 0, vx: 0, vy: 0, landed: false, ...from };
  let bounces = 0;
  let frames = 0;
  while (!fall.landed && frames < 1000) {
    const next = fallStep(fall, FRAME, GROUND);
    if (next.vy < 0 && fall.vy > 0) bounces++;
    expect(next.y).toBeLessThanOrEqual(GROUND.floor);
    fall = next;
    frames++;
  }
  return { end: fall, bounces, frames };
}

describe('fallStep', () => {
  it('falls, bounces and comes to rest on the ground', () => {
    const { end, bounces, frames } = land({});
    expect(end).toMatchObject({ x: 300, y: 500, vx: 0, vy: 0, landed: true });
    expect(bounces).toBeGreaterThan(0);
    expect(frames).toBeLessThan(120);
  });

  it('lands without a bounce from just above the ground', () => {
    expect(land({ y: 495 }).bounces).toBe(0);
  });

  it.each([
    ['left of', { x: 0, vx: -700 }],
    ['right of', { x: 1100, vx: 700 }],
  ])('drifts back over the composer when dropped %s it, without a jump', (_side, from) => {
    let fall: Fall = { y: 300, vy: 0, landed: false, ...from };
    for (let i = 0; i < 300 && !fall.landed; i++) {
      const next = fallStep(fall, FRAME, GROUND);
      expect(Math.abs(next.x - fall.x)).toBeLessThan(40);
      fall = next;
    }
    expect(fall.landed).toBe(true);
    expect(fall.x).toBeGreaterThanOrEqual(GROUND.min);
    expect(fall.x).toBeLessThanOrEqual(GROUND.max);
  });
});

describe('leaveStep', () => {
  it.each([
    ['home', 776],
    ['the left end', 100],
    ['beside the composer', 900],
  ])('never walks on air: from %s she hops off the edge and fades', (_from, x) => {
    const edge = Math.max(x, GROUND.max + 30);
    let leave: Leave = { x, y: GROUND.floor, off: null, opacity: 1 };
    let highest = GROUND.floor;
    for (let i = 0; i < 600 && leave.opacity > 0; i++) {
      leave = leaveStep(leave, FRAME, GROUND);
      highest = Math.min(highest, leave.y);
      if (leave.off === null) {
        expect(leave).toMatchObject({ y: GROUND.floor, opacity: 1 });
        expect(leave.x).toBeLessThanOrEqual(edge);
      }
    }
    expect(leave.opacity).toBe(0);
    expect(highest).toBeLessThan(GROUND.floor - 15);
    expect(leave.y).toBeGreaterThan(GROUND.floor);
    expect(leave.x).toBeLessThan(edge + 60);
  });
});

describe('walkStep', () => {
  it('walks to the target from either side and stops on it', () => {
    expect(walkStep(100, 200, 0.1)).toBeCloseTo(109.5);
    expect(walkStep(300, 200, 0.1)).toBeCloseTo(290.5);
    expect(walkStep(199, 200, 0.1)).toBe(200);
  });
});

describe('groundOf', () => {
  const box = (top: number, left: number, right: number, height: number) => ({
    top,
    left,
    right,
    height,
  });

  it('stands on the composer, at the right', () => {
    expect(groundOf({ top: 50, left: 280 }, [box(650, 380, 1180, 90)])).toEqual({
      floor: 529,
      min: 100,
      max: 796,
      home: 772,
    });
  });

  it('stands on what is above the composer, and skips empty and hidden parts', () => {
    const ground = groundOf({ top: 0, left: 0 }, [
      box(400, 0, 800, 0),
      box(410, 0, 800, 1),
      box(600, 8, 200, 40),
      box(650, 8, 312, 90),
    ]);
    expect(ground).toEqual({ floor: 529, min: 8, max: 208, home: 184 });
  });

  it('has a spot before there is a layout', () => {
    expect(groundOf({ top: 0, left: 0 }, [])).toEqual({ floor: 0, min: 0, max: 0, home: 0 });
  });
});

describe('bubbleSide', () => {
  it.each([
    [872, 1200, 'center'],
    [184, 320, 'right'],
    [0, 320, 'left'],
    [100, 320, 'center'],
    [170, 320, 'right'],
    [1096, 1200, 'right'],
  ])('at %i in %i px: %s', (x, width, side) => {
    expect(bubbleSide(x, width)).toBe(side);
  });

  it('keeps the 200 px bubble inside a 320 px screen wherever she is', () => {
    for (let x = 0; x <= 320 - 104; x++) {
      const side = bubbleSide(x, 320);
      const left = side === 'left' ? x : side === 'right' ? x + 104 - 200 : x + 52 - 100;
      expect(left).toBeGreaterThanOrEqual(0);
      expect(left + 200).toBeLessThanOrEqual(320);
    }
  });
});

describe('isBedtime', () => {
  it.each([
    [22, false],
    [23, true],
    [0, true],
    [5, true],
    [6, false],
    [12, false],
  ])('%i:00: %s', (hour, asleep) => {
    expect(isBedtime(hour)).toBe(asleep);
  });
});
