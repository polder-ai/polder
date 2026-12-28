/**
 * SourceWatch: when a source that keeps timing out is paused, probed and searched again, and what
 * does not count as a timeout. The clock is a variable.
 */

import { type SearchOutcome, SourceWatch } from './source-watch';

const PAUSE_MS = 1000;

function setup(pauseAfterTimeouts = 3) {
  const clock = { now: 0 };
  const watch = new SourceWatch(
    { extraWaitMs: 10, pauseAfterTimeouts, pauseMs: PAUSE_MS },
    () => clock.now,
  );
  let asked = 0;
  /** One search of `jira` after the previous ones, `ms` long, for a new question by default. */
  const search = (outcome: SearchOutcome, ms = 10, question = `question ${++asked}`) => {
    const attempt = watch.begin('jira', question);
    clock.now += ms;
    return { ...attempt, change: watch.end(attempt, outcome) };
  };
  return { watch, clock, search };
}

describe('SourceWatch', () => {
  it('pauses a source after three timeouts in a row, that source only', () => {
    const { watch, search } = setup();
    search('timeout');
    expect(search('timeout').change).toBeNull();
    expect(watch.isPaused('jira')).toBe(false);
    expect(search('timeout').change).toBe('paused');
    expect(watch.isPaused('jira')).toBe(true);
    expect(watch.isPaused('confluence')).toBe(false);
  });

  it.each(['answered', 'failed', 'down'] as const)('%s starts the count again', (outcome) => {
    const { watch, search } = setup();
    for (const o of ['timeout', 'timeout', outcome, 'timeout', 'timeout'] as const) search(o);
    expect(watch.isPaused('jira')).toBe(false);
  });

  it('counts searches that hung at the same time once', () => {
    const { watch, clock } = setup();
    const attempts = [1, 2, 3, 4].map((n) => watch.begin('jira', `q${n}`));
    for (const attempt of attempts) {
      clock.now += 10;
      watch.end(attempt, 'timeout');
    }
    expect(watch.isPaused('jira')).toBe(false);
  });

  it('counts a question that is asked again and again once', () => {
    const { watch, search } = setup();
    for (let i = 0; i < 5; i++) search('timeout', 10, i % 2 ? 'How many?' : ' How many? ');
    expect(watch.isPaused('jira')).toBe(false);
    search('timeout');
    expect(search('timeout').change).toBe('paused');
  });

  it("one user's slow questions do not pause a source that answers others meanwhile", () => {
    const { watch, clock, search } = setup();
    for (let i = 0; i < 5; i++) {
      const slow = watch.begin('jira', `slow ${i}`);
      search('answered');
      clock.now += 10;
      watch.end(slow, 'timeout');
    }
    expect(watch.isPaused('jira')).toBe(false);
    // The last slow one began before an answer, so it does not count either: three more do.
    for (let i = 0; i < 2; i++) search('timeout');
    expect(watch.isPaused('jira')).toBe(false);
    search('timeout');
    expect(watch.isPaused('jira')).toBe(true);
  });

  it('keeps no text of a question', () => {
    const { watch } = setup();
    const attempt = watch.begin('jira', 'secret words');
    watch.end(attempt, 'timeout');
    expect(attempt.question).not.toContain('secret');
  });

  it('knows whether the last search was answered', () => {
    const { watch, search } = setup();
    expect(watch.hasAnsweredLast('jira')).toBe(false);
    search('answered');
    search('cancelled');
    expect(watch.hasAnsweredLast('jira')).toBe(true);
    for (const outcome of ['down', 'failed', 'timeout'] as const) {
      search('answered');
      search(outcome);
      expect(watch.hasAnsweredLast('jira')).toBe(false);
    }
  });

  it('a cancelled search is no timeout, and does not break the row either', () => {
    const { watch, search } = setup();
    for (let i = 0; i < 5; i++) search('cancelled');
    expect(watch.isPaused('jira')).toBe(false);
    expect(watch.hasBeenSeen('jira')).toBe(false);
    for (const o of ['timeout', 'cancelled', 'timeout', 'cancelled', 'timeout'] as const) search(o);
    expect(watch.isPaused('jira')).toBe(true);
  });

  it('after the pause one search tries again while the others still skip', () => {
    const { watch, clock, search } = setup(1);
    search('timeout');
    clock.now += PAUSE_MS - 1;
    expect(watch.isPaused('jira')).toBe(true);
    clock.now += 1;
    expect(watch.isPaused('jira')).toBe(false);

    const probe = watch.begin('jira', 'probe');
    expect(probe.probe).toBe(true);
    expect(watch.isPaused('jira')).toBe(true);
    expect(watch.begin('jira', 'other').probe).toBe(false);

    expect(watch.end(probe, 'answered')).toBe('resumed');
    expect(watch.isPaused('jira')).toBe(false);
  });

  it('a probe that times out starts the pause again', () => {
    const { watch, clock, search } = setup(3);
    for (let i = 0; i < 3; i++) search('timeout');
    clock.now += PAUSE_MS;
    expect(search('timeout')).toMatchObject({ probe: true, change: 'paused' });
    expect(watch.isPaused('jira')).toBe(true);
    clock.now += PAUSE_MS;
    expect(watch.isPaused('jira')).toBe(false);
  });

  it('a cancelled probe leaves the probe to the next search', () => {
    const { watch, clock, search } = setup(1);
    search('timeout');
    clock.now += PAUSE_MS;
    expect(search('cancelled').probe).toBe(true);
    expect(watch.isPaused('jira')).toBe(false);
    expect(search('answered').probe).toBe(true);
  });

  it('0 timeouts never pauses', () => {
    const { watch, search } = setup(0);
    for (let i = 0; i < 10; i++) search('timeout');
    expect(watch.isPaused('jira')).toBe(false);
  });

  it('knows the first search after a start of the gateway or of the source', () => {
    const { search } = setup();
    expect(search('cancelled').starting).toBe(true);
    expect(search('answered').starting).toBe(true);
    expect(search('failed').starting).toBe(false);
    expect(search('down').starting).toBe(false);
    // It was gone, so it starts again; the long wait is given once.
    expect(search('timeout').starting).toBe(true);
    expect(search('timeout').starting).toBe(false);
  });

  it('has seen a source once something answered or hung there, not when it was down', () => {
    const { watch, search } = setup();
    search('down');
    expect(watch.hasBeenSeen('jira')).toBe(false);
    search('failed');
    search('down');
    expect(watch.hasBeenSeen('jira')).toBe(true);
  });
});
